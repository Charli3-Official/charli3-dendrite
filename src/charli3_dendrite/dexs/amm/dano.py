"""Dano Concentrated Liquidity (CLMM) DEX module.

Port of the Dano CLMM SDK (TypeScript) to Dendrite. Dano executes swaps
directly against the pool with a custom packed-bytes redeemer rather than
via a batcher/order-datum flow, so the `swap_utxo` implementation here
follows the direct-spend pattern established by `splash.py`:

  * `swap_utxo` mutates the caller's `TransactionBuilder` to add the pool
    spend input, the protocol-config reference input, and the withdraw-
    zero-trick withdrawal. It returns the new pool output + its datum;
    the caller is responsible for user-side funding inputs, receive
    outputs, collateral, fees, and submission.
  * The caller must add the protocol-config UTxO to
    `tx_builder.reference_inputs` before calling `swap_utxo`. The method
    reads `platform_fee_rate` and `swap_fee` from its datum.
"""

import logging
import os
import threading
import time
from dataclasses import dataclass
from dataclasses import replace
from decimal import Decimal
from math import isqrt
from typing import Any
from typing import ClassVar

from pycardano import Address
from pycardano import AssetName
from pycardano import IndefiniteList
from pycardano import PlutusData
from pycardano import PlutusV3Script
from pycardano import RawPlutusData
from pycardano import Redeemer
from pycardano import ScriptHash
from pycardano import TransactionBuilder
from pycardano import TransactionId
from pycardano import TransactionInput
from pycardano import TransactionOutput
from pycardano import UTxO
from pycardano import Value
from pycardano import Withdrawals
from pycardano import plutus_script_hash
from pycardano.serialization import ByteString
from pycardano.serialization import CBORSerializable

from charli3_dendrite.backend import get_backend
from charli3_dendrite.backend.backend_base import AbstractBackend
from charli3_dendrite.dataclasses.datums import OrderDatum
from charli3_dendrite.dataclasses.datums import OrderType
from charli3_dendrite.dataclasses.datums import PoolDatum
from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dataclasses.models import PoolSelector
from charli3_dendrite.dexs.amm.amm_types import AbstractConstantLiquidityPoolState
from charli3_dendrite.dexs.core.errors import InvalidPoolError
from charli3_dendrite.utility import asset_to_value

_logger = logging.getLogger(__name__)

# Mainnet — see clmm-sdk-init-sdk/src/constants.ts
DANO_POOL_SCRIPT_HASH_MAINNET = (
    "d8b69fc53637bcfadbc4469083f706bc293f4d9d2296646c5ca167bb"
)
DANO_POOL_SCRIPT_HASH_PREPROD = (
    "04041c3c6ba87b33f2c9eb7f7dbeae3b26003c3e199d438bb99932a2"
)

FEE_BASIS = 10_000
# ADA carve-out subtracted from active reserve when tokenX is ADA
# (utils.ts:28: `3_000_000n + totalSwapFee`)
ADA_MIN_UTXO = 3_000_000

SWAP_ACTION = 3  # see 01-validator.md section Redeemers

# Pool addresses on mainnet. ADA pools have a staking part (addr1x…);
# non-ADA pools do not (addr1w…). Both share the same payment script hash.
DANO_POOL_ADDRESS_ADA_MAINNET = (
    "addr1x8vtd879xcmme7kmc3rfpqlhq67zj06dn53fvervtjsk0w"
    "7dwgsd23ac468cjj8rcnyuc3s72rtupu6j9dw0xpw83exsufvrg4"
)
DANO_POOL_ADDRESS_NONADA_MAINNET = (
    "addr1w8vtd879xcmme7kmc3rfpqlhq67zj06dn53fvervtjsk0wc7a283u"
)
# Reward address used for the withdraw-zero trick. Its script hash equals
# the pool payment-script hash, so the same reference script serves both
# the spend and reward redeemer.
DANO_POOL_REWARD_ADDRESS_MAINNET = (
    "stake178vtd879xcmme7kmc3rfpqlhq67zj06dn53fvervtjsk0wczh2pdw"
)
# Reference UTxO out-refs — mainnet (see CLMM/clmm-sdk-init-sdk/src/constants.ts)
POOL_SCRIPT_OUT_REF_MAINNET = (
    "64d111b957e7d7848ffdde5149aa77fa4090a7fa1ad0ac108067900614848501",
    0,
)
# The protocol config UTxO is identified by the NFT it holds, which moves with
# it; its datum is ``[platform_fee_rate, swap_fee]``.
PROTOCOL_CONFIG_NFT_POLICY_MAINNET = (
    "bc2d3b7cf1009c788b1daf2208a38026ab20d7f8209d896ad1a09c14"
)
PROTOCOL_CONFIG_NFT_NAME_MAINNET = (
    "72f9dae79bb2dfa39bd8fadf089ea0c8377b5eaa3caef0549396668aef1f9187"
)
PROTOCOL_CONFIG_NFT_UNIT_MAINNET = (
    PROTOCOL_CONFIG_NFT_POLICY_MAINNET + PROTOCOL_CONFIG_NFT_NAME_MAINNET
)
PROTOCOL_CONFIG_ADDRESS_MAINNET = (
    "addr1z8afjx7zl8zzqmnj6ufmcdy85uh8jqg90j4m35myh6lwlrectd0zw3ydwgtk9hpse3mgyez"
    "edms0y054fa47vfkt08qsdxsvyq"
)
# Last known location and datum of the protocol config. Used until a backend
# lookup answers; the swap builder locates the config by its NFT instead.
PROTOCOL_CONFIG_OUT_REF_MAINNET = (
    "67380365f2c95ebeb2feaef321c29462550e54b9bd888ae453170e679a8914a0",
    0,
)
PROTOCOL_CONFIG_PLATFORM_FEE_RATE_MAINNET = 1000
PROTOCOL_CONFIG_SWAP_FEE_MAINNET = 500_000
# How long a protocol config read from the backend is reused.
PROTOCOL_CONFIG_CACHE_TTL_SECONDS = 300.0
# How long after a protocol-config read starts other callers wait for it before
# falling back to the last known config. Long enough to cover a normal backend
# round-trip, so concurrent callers usually get the fresh config; short enough
# that a hung read stalls other callers only briefly, not for as long as the
# read itself. The bound runs from the start of the read, so once it has
# passed, callers stop waiting on that read altogether.
PROTOCOL_CONFIG_READ_WAIT_SECONDS = 5.0


@dataclass(frozen=True)
class DanoProtocolConfig:
    """The protocol config UTxO's out-ref and its parsed datum."""

    out_ref: tuple[str, int]
    platform_fee_rate: int
    swap_fee: int


PINNED_PROTOCOL_CONFIG = DanoProtocolConfig(
    out_ref=PROTOCOL_CONFIG_OUT_REF_MAINNET,
    platform_fee_rate=PROTOCOL_CONFIG_PLATFORM_FEE_RATE_MAINNET,
    swap_fee=PROTOCOL_CONFIG_SWAP_FEE_MAINNET,
)

# Monotonic clock for the protocol-config cache.
_clock = time.monotonic

# Cardano epoch derivation (spec § Common Temporary Variables > curEpoch)
EPOCH_BOUNDARY_MS_MAINNET = 1_647_899_091_000
EPOCH_LENGTH_MS_MAINNET = 432_000_000
EPOCH_BOUNDARY_AS_EPOCH_MAINNET = 328
# Slot at the same epoch-328 boundary (post-Shelley: 1 slot = 1 second).
# Lets us derive the current slot from wall clock, consistent with the epoch
# above, so the swap tx's validity range encodes the same epoch we write into
# the pool datum (the withdraw validator cross-checks them).
SLOT_AT_EPOCH_BOUNDARY_MAINNET = 56_332_800


def _parse_protocol_config_datum(datum_cbor: str) -> tuple[int, int]:
    """Return ``(platform_fee_rate, swap_fee)`` from a protocol-config datum."""
    raw = RawPlutusData.from_cbor(datum_cbor)
    fields = raw.data.value
    return int(fields[0]), int(fields[1])


def _current_epoch_mainnet(now_ms: int | None = None) -> int:
    t_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    return (
        t_ms - EPOCH_BOUNDARY_MS_MAINNET
    ) // EPOCH_LENGTH_MS_MAINNET + EPOCH_BOUNDARY_AS_EPOCH_MAINNET


def _current_slot_mainnet(now_ms: int | None = None) -> int:
    """Current mainnet slot from wall clock (post-Shelley: 1 slot/second)."""
    t_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    return SLOT_AT_EPOCH_BOUNDARY_MAINNET + (t_ms - EPOCH_BOUNDARY_MS_MAINNET) // 1000


def _find_protocol_config(tx_builder: TransactionBuilder) -> UTxO | None:
    """Return the reference input holding the protocol-config NFT, if any."""
    policy = ScriptHash(bytes.fromhex(PROTOCOL_CONFIG_NFT_POLICY_MAINNET))
    name = AssetName(bytes.fromhex(PROTOCOL_CONFIG_NFT_NAME_MAINNET))
    for utxo in tx_builder.reference_inputs:
        if not isinstance(utxo, UTxO):
            continue
        if utxo.output.amount.multi_asset.get(policy, {}).get(name, 0) > 0:
            return utxo
    return None


def _bigint_to_bytes_padded(n: int, length: int) -> bytes:
    """Pad a signed integer to `length` bytes big-endian.

    Matches the two's-complement encoding in redeemer.ts:bigintToBytesPadded:
    negative numbers are represented as `n + 2^(length*8)`.
    """
    unsigned = n if n >= 0 else n + (1 << (length * 8))
    return unsigned.to_bytes(length, "big")


def build_swap_redeemer_bytes(
    delta_amount: int,
    pool_in_idx: int,
    pool_out_idx: int,
    first_byte: int,
) -> bytes:
    """Pack the single-pool swap redeemer bytestring (36 bytes)."""
    return build_batch_swap_redeemer_bytes(
        first_byte=first_byte,
        entries=[(pool_in_idx, pool_out_idx, delta_amount)],
    )


def build_batch_swap_redeemer_bytes(
    first_byte: int,
    entries: list[tuple[int, int, int]],
) -> bytes:
    """Pack a multi-pool swap redeemer.

    Layout (see 01-validator.md § Swap):
        [0]    first byte — `pool_in_idx` for Spend, `protocol_config_idx`
               for Withdraw (the two purposes use different semantics for
               this byte but the same format otherwise).
        [1]    action type = SWAP (3)
        [2..]  repeated per-pool entry of 34 bytes each:
                  (pool_in_idx: u8, pool_out_idx: u8, delta_amount: i256)
    """
    out = first_byte.to_bytes(1, "big") + SWAP_ACTION.to_bytes(1, "big")
    for pool_in_idx, pool_out_idx, delta_amount in entries:
        out += (
            pool_in_idx.to_bytes(1, "big")
            + pool_out_idx.to_bytes(1, "big")
            + _bigint_to_bytes_padded(delta_amount, 32)
        )
    return out


def parse_swap_redeemer_bytes(
    payload: bytes,
) -> tuple[int, int, list[tuple[int, int, int]]]:
    """Inverse of build_batch_swap_redeemer_bytes.

    Returns ``(first_byte, action, entries)`` where each entry is
    ``(pool_in_idx, pool_out_idx, delta_amount)`` with delta as a signed int.
    """
    first_byte = payload[0]
    action = payload[1]
    entries: list[tuple[int, int, int]] = []
    pos = 2
    while pos < len(payload):
        pool_in_idx = payload[pos]
        pool_out_idx = payload[pos + 1]
        amount_bytes = payload[pos + 2 : pos + 34]
        amount = int.from_bytes(amount_bytes, "big", signed=False)
        if amount >= (1 << 255):
            amount -= 1 << 256
        entries.append((pool_in_idx, pool_out_idx, amount))
        pos += 34
    return first_byte, action, entries


def _value_to_assets(value: Value) -> Assets:
    """Convert a pycardano ``Value`` (a raw on-chain UTxO amount) to ``Assets``.

    Used to seed the new pool output from the spent pool UTxO's exact value bag
    so the swap only mutates the traded reserves + swap-fee lovelace, leaving the
    pool's min-ADA, dex NFT, and any other assets untouched (the withdraw
    validator requires the continuation to preserve them).
    """
    assets = Assets(root={"lovelace": int(value.coin)})
    multi = getattr(value, "multi_asset", None)
    if multi:
        for policy, names in multi.data.items():
            for asset_name, quantity in names.data.items():
                unit = policy.payload.hex() + asset_name.payload.hex()
                assets.root[unit] = int(quantity)
    return assets


@dataclass
class DanoSwapRedeemer(CBORSerializable):
    """Dano swap redeemer (Spend or Withdraw) for a batch of >= 1 pool spends.

    A Dano swap tx spends N >= 1 pool UTxOs governed by a single withdraw-zero:
    the tx carries N Spend redeemers + one Withdraw redeemer, and EVERY redeemer
    carries the same batch vector of per-pool ``(pool_in_idx, pool_out_idx,
    delta)`` entries. Only the leading ``first_byte`` differs — a Spend's is its
    own pool input index; the Withdraw's is the protocol-config reference index.
    ``pool_in_idx`` is the pool's transaction input index; ``pool_out_idx`` is the
    pool's position in the batch vector (its append index ``0..N-1``), NOT a tx
    output index. The input index depends on the FINAL sorted inputs, so the
    batch is resolved post-build by :meth:`set_idx`, which the tx builder calls
    after sorting and indexing inputs (mirrors ``SSPoolRedeemer.set_idx`` and the
    clmm-sdk's ``RedeemerArg`` callback).

    ``swap_utxo`` accumulates the batch on ``tx_builder._dano_swap_batch`` as each
    pool is folded in, so a single-pool call and a composed multi-pool tx share
    one code path. The on-chain redeemer Plutus Data is the raw swap payload
    serialized as a CBOR byte string; :meth:`to_primitive` returns the payload.
    """

    pool_input: TransactionInput
    delta_amount: int
    is_withdraw: bool
    protocol_config_input: TransactionInput | None = None
    pool_out_idx: int = 0
    pool_in_idx: int = 0
    first_byte: int = 0

    @staticmethod
    def _sorted_index(utxos: list, target: TransactionInput) -> int:
        # Canonical order: matches the input ordering the builder applies
        # before assigning redeemer indices (str(tx_id), index).
        ordered = sorted(
            utxos,
            key=lambda u: (str(u.input.transaction_id), u.input.index),
        )
        for i, utxo in enumerate(ordered):
            if utxo.input == target:
                return i
        raise InvalidPoolError("redeemer UTxO not found in transaction during set_idx")

    def _resolve_entries(
        self,
        tx_builder: TransactionBuilder,
    ) -> list[tuple[int, int, int]]:
        """Resolve the shared batch entry vector in pool-batch order.

        Every Spend and the single Withdraw redeemer of a Dano tx carry the same
        vector of ``(pool_in_idx, pool_out_idx, delta)`` entries — one per pool
        folded into ``tx_builder._dano_swap_batch`` (append order). Mirrors the
        clmm-sdk ``swapTokensRedeemer``: ``pool_in_idx`` is the pool's transaction
        input index; ``pool_out_idx`` is the pool's position in the batch vector
        (its append index ``0..N-1``), NOT a tx output index; ``delta`` is that
        pool's signed swap amount. Order is the batch append order (no sort).
        """
        batch = getattr(tx_builder, "_dano_swap_batch", None)
        if not batch:
            batch = [(self.pool_input, self.delta_amount)]
        inputs = list(tx_builder.inputs)
        return [
            (self._sorted_index(inputs, pool_input), pool_out_idx, delta)
            for pool_out_idx, (pool_input, delta) in enumerate(batch)
        ]

    def set_idx(self, tx_builder: TransactionBuilder) -> None:
        """Resolve the shared batch + this redeemer's first byte post-build."""
        self._entries = self._resolve_entries(tx_builder)
        self.pool_in_idx = self._sorted_index(list(tx_builder.inputs), self.pool_input)
        if self.is_withdraw:
            if self.protocol_config_input is None:
                raise InvalidPoolError(
                    "withdraw redeemer missing protocol-config input",
                )
            self.first_byte = self._sorted_index(
                list(tx_builder.reference_inputs),
                self.protocol_config_input,
            )
        else:
            self.first_byte = self.pool_in_idx

    def to_primitive(self) -> ByteString:
        """Serialize the redeemer as the packed batch swap payload bytestring.

        Wrapped in :class:`ByteString` so a payload longer than 64 bytes (any
        batch of >= 2 pools: 2 + 34*N bytes) serializes as a CBOR
        indefinite-length chunked bytestring, as the on-chain validator requires;
        a single-pool payload (36 bytes) stays a definite bytestring.
        """
        entries = getattr(self, "_entries", None)
        if entries is None:
            entries = [(self.pool_in_idx, self.pool_out_idx, self.delta_amount)]
        return ByteString(
            build_batch_swap_redeemer_bytes(
                first_byte=self.first_byte,
                entries=entries,
            ),
        )

    @classmethod
    def from_primitive(
        cls,
        value: object,  # noqa: ARG003
        type_args: object = None,  # noqa: ARG003
    ) -> "DanoSwapRedeemer":
        """Raise: the redeemer is build-only and cannot be deserialized."""
        msg = "DanoSwapRedeemer is build-only and cannot be deserialized"
        raise NotImplementedError(msg)


@dataclass
class Ratio(PlutusData):
    """A rational number stored on-chain as (num, den)."""

    CONSTR_ID = 0
    numerator: int
    denominator: int


def _bytes_pair_to_unit(pair: IndefiniteList) -> str:
    """Convert on-chain `[policy, asset_name]` to a Dendrite asset unit."""
    items = list(pair) if isinstance(pair, IndefiniteList) else list(pair)
    policy_hex = items[0].hex()
    name_hex = items[1].hex()
    return "lovelace" if policy_hex == "" and name_hex == "" else policy_hex + name_hex


@dataclass
class DanoPoolDatum(PoolDatum):
    """Dano CLMM pool datum.

    Field order MUST match the on-chain Constr layout from
    clmm-sdk-init-sdk/src/datum.ts: transformPoolDatum().

    Note: token_x / token_y are bare 2-element arrays of `[policy, name]`,
    NOT Constr-wrapped AssetClass values. They are typed as IndefiniteList
    so pycardano emits CBOR with the `9f...ff` indefinite-length encoding
    used by the on-chain validator.
    """

    CONSTR_ID = 0

    token_x: IndefiniteList
    token_y: IndefiniteList
    lp_fee_rate: int
    platform_fee_x: int
    platform_fee_y: int
    total_swap_fee: int
    sqrt_lower_price: Ratio
    sqrt_upper_price: Ratio
    min_x_change: int
    min_y_change: int
    circulating_lp_token: int
    last_withdraw_epoch: int

    @property
    def unit_x(self) -> str:
        """Return tokenX as a Dendrite asset unit."""
        return _bytes_pair_to_unit(self.token_x)

    @property
    def unit_y(self) -> str:
        """Return tokenY as a Dendrite asset unit."""
        return _bytes_pair_to_unit(self.token_y)

    def pool_pair(self) -> Assets | None:
        """Return the pool's (tokenX, tokenY) asset pair."""
        return Assets(root={self.unit_x: 0, self.unit_y: 0})


@dataclass
class DanoOrderDatum(OrderDatum):
    """Stub OrderDatum for Dano CLMM.

    Dano uses direct-spend swaps, not a batcher/order-datum flow.
    This class exists only to satisfy the Dendrite test suite's
    `test_order_type` check (issubclass(order_datum_class(), OrderDatum)).
    It intentionally has no `create_datum` so `test_address_from_datum`
    auto-skips via the hasattr guard.
    """

    CONSTR_ID = 255  # unused on-chain

    def address_source(self) -> Address:
        """Raise: Dano uses direct-spend swaps, not order datums."""
        raise NotImplementedError("Dano does not use order datums")

    def requested_amount(self) -> Assets:
        """Raise: Dano uses direct-spend swaps, not order datums."""
        raise NotImplementedError("Dano does not use order datums")

    def order_type(self) -> OrderType:
        """Raise: Dano uses direct-spend swaps, not order datums."""
        raise NotImplementedError("Dano does not use order datums")


class DanoCLMMState(AbstractConstantLiquidityPoolState):
    """State of a single Dano concentrated-liquidity pool.

    The single-band CLMM math (``virtual_reserves`` + ``get_amount_out``/
    ``get_amount_in`` + the capacity cap) is inherited from
    :class:`AbstractConstantLiquidityPoolState`; this class supplies only the
    Dano-specific datum parsing, active-reserve carve-outs, and direct-spend
    tx-building. The LP fee is surfaced as ``fee`` in :meth:`post_init` so the
    base reads it via ``volume_fee``/``_lp_fee_rate``.
    """

    fee: int = 0  # populated from datum.lp_fee_rate in post_init

    # Dano pools have no batcher and no user-paid deposit: the swap redeemer
    # mutates the pool UTxO directly. Every swap still pays the protocol
    # config's ``swap_fee`` into the pool, which ``batcher_fee`` reports;
    # ``_batcher`` holds the last known value of that fee.
    _batcher: ClassVar[Assets] = Assets(lovelace=PROTOCOL_CONFIG_SWAP_FEE_MAINNET)
    _deposit: ClassVar[Assets] = Assets(lovelace=0)

    # Protocol config read through the backend, and the ``_clock`` time at
    # which the last read completed (``None``: never read). The lock lets one
    # caller read at a time; the check time is stamped only once that read is
    # done, so a fresh stamp always pairs with the config the read produced.
    # ``_protocol_config_read_started_at`` is the ``_clock`` time at which the
    # read in flight started (``None``: no read in flight); it is set and
    # cleared under the lock. The lock is not re-entrant: a backend must not
    # call ``protocol_config`` from inside its read (such a call would wait out
    # the bound and get the last known config).
    _protocol_config: ClassVar[DanoProtocolConfig] = PINNED_PROTOCOL_CONFIG
    _protocol_config_checked_at: ClassVar[float | None] = None
    _protocol_config_read_started_at: ClassVar[float | None] = None
    _protocol_config_lock: ClassVar[threading.Lock] = threading.Lock()

    # Platform fee rate lives in a SEPARATE protocol-config UTxO
    # (constants.ts: PROTOCOL_CONFIG_OUT_REF_*). It is required for
    # accurate swap math but is NOT in the pool datum. Inject it before
    # calling get_amount_*; otherwise the LP fee is applied without the
    # platform-fee skim.
    platform_fee_rate: int = 0

    _stake_address: ClassVar[Address] = Address(
        payment_part=ScriptHash(bytes.fromhex(DANO_POOL_SCRIPT_HASH_MAINNET)),
    )
    _reference_utxo: ClassVar[UTxO | None] = None

    @classmethod
    def dex(cls) -> str:
        """Return the name of the DEX."""
        return "Dano"

    @classmethod
    def _protocol_config_is_fresh(cls) -> bool:
        """Whether the last read completed less than the cache TTL ago."""
        checked_at = cls._protocol_config_checked_at
        return (
            checked_at is not None
            and _clock() - checked_at < PROTOCOL_CONFIG_CACHE_TTL_SECONDS
        )

    @classmethod
    def protocol_config(cls) -> DanoProtocolConfig:
        """The current protocol config, located through the backend by its NFT.

        A read, successful or not, is not repeated for
        ``PROTOCOL_CONFIG_CACHE_TTL_SECONDS``. Without a backend, or when the
        backend has no answer, the last known config is kept (initially
        :data:`PINNED_PROTOCOL_CONFIG`).

        One caller reads at a time. A caller arriving while a read is in flight
        waits for it until ``PROTOCOL_CONFIG_READ_WAIT_SECONDS`` after that
        read started, and returns the config it produced. A caller whose wait
        runs out, or that arrives once the bound has already passed, returns
        the last known config without reading (in the latter case without
        waiting at all), and leaves the check time as it was, so the config
        still counts as due for a read. A hung read therefore stalls the
        callers that follow it for one bound in total, not one bound each.
        """
        if cls._protocol_config_is_fresh():
            return cls._protocol_config
        try:
            backend = get_backend()
        except ValueError:
            return cls._protocol_config
        wait = PROTOCOL_CONFIG_READ_WAIT_SECONDS
        started_at = cls._protocol_config_read_started_at
        if started_at is not None:
            # A read is in flight: wait only for what is left of its bound.
            wait -= _clock() - started_at
            if wait <= 0:
                return cls._protocol_config
        lock = cls._protocol_config_lock
        if not lock.acquire(timeout=wait):
            # The read in flight outlasted the wait: answer from the cache
            # rather than stall behind it.
            return cls._protocol_config
        try:
            # A read may have completed while this caller waited for the lock.
            if cls._protocol_config_is_fresh():
                return cls._protocol_config
            cls._protocol_config_read_started_at = _clock()
            try:
                # A failed or empty read returns normally (see
                # ``_read_protocol_config``) and is stamped like a completed one,
                # so it is not repeated within the TTL.
                cls._read_protocol_config(backend)
                # Stamped only once the read has finished, so the stamp is never
                # fresh ahead of the config it covers. A read interrupted by a
                # ``BaseException`` leaves the check time as it was.
                cls._protocol_config_checked_at = _clock()
            finally:
                cls._protocol_config_read_started_at = None
            return cls._protocol_config
        finally:
            lock.release()

    @classmethod
    def _read_protocol_config(cls, backend: AbstractBackend) -> None:
        """Read the protocol config through ``backend`` into the cache.

        No answer, or a failed read, leaves the last known config in place.
        """
        try:
            ref = backend.get_datum_from_address(
                address=Address.decode(PROTOCOL_CONFIG_ADDRESS_MAINNET),
                asset=PROTOCOL_CONFIG_NFT_UNIT_MAINNET,
            )
            if (
                ref is None
                or ref.datum_cbor is None
                or ref.tx_hash is None
                or ref.tx_index is None
            ):
                return
            platform_fee_rate, swap_fee = _parse_protocol_config_datum(ref.datum_cbor)
        except Exception:  # noqa: BLE001 - a failed read keeps the last known config
            _logger.warning("Dano protocol config lookup failed", exc_info=True)
            return
        cls._protocol_config = DanoProtocolConfig(
            out_ref=(ref.tx_hash, ref.tx_index),
            platform_fee_rate=platform_fee_rate,
            swap_fee=swap_fee,
        )

    def batcher_fee(
        self,
        in_assets: Assets | None = None,
        out_assets: Assets | None = None,
        extra_assets: Assets | None = None,
    ) -> Assets:
        """The protocol config's per-swap fee, paid into the pool on every swap.

        Args:
            in_assets: The input assets for the swap (unused).
            out_assets: The output assets for the swap (unused).
            extra_assets: Extra assets included in the transaction (unused).
        """
        return Assets(lovelace=self.protocol_config().swap_fee)

    @classmethod
    def order_selector(cls) -> list[str]:
        """Return the order selector addresses."""
        # No off-chain order address: swaps are direct.
        return [cls._stake_address.encode()]

    @classmethod
    def pool_selector(cls) -> PoolSelector:
        """Return the pool selector for this DEX."""
        return PoolSelector(
            addresses=[
                DANO_POOL_ADDRESS_ADA_MAINNET,
                DANO_POOL_ADDRESS_NONADA_MAINNET,
            ],
            assets=cls.dex_policy(),
        )

    @classmethod
    def reference_utxo(cls) -> UTxO | None:
        """Pool script reference UTxO (shared by spend + reward redeemers).

        The Dano pool validator is a **PlutusV3** script (its v3 hash equals
        the pool address payment credential). The shared
        ``ScriptReference.to_utxo()`` hardcodes ``PlutusV2Script``, which would
        yield the wrong script hash and make every swap tx invalid, so re-type
        the reference script as ``PlutusV3Script`` here and assert it matches
        the known pool script hash before caching it.
        """
        if cls._reference_utxo is None:
            script_ref = get_backend().get_script_from_address(cls._stake_address)
            if script_ref is None or script_ref.script is None:
                return None
            utxo = script_ref.to_utxo()
            if utxo is None:
                return None
            v3_script = PlutusV3Script(bytes.fromhex(script_ref.script))
            if str(plutus_script_hash(v3_script)) != DANO_POOL_SCRIPT_HASH_MAINNET:
                raise InvalidPoolError(
                    "Dano reference script hash does not match the pool "
                    f"validator ({DANO_POOL_SCRIPT_HASH_MAINNET})",
                )
            utxo.output.script = v3_script
            cls._reference_utxo = utxo
        return cls._reference_utxo

    def _staking_reference(self, pool_address: str) -> tuple[UTxO, Address]:
        """Per-pool staking script reference UTxO + reward address.

        ADA pools delegate their lovelace via a per-pool staking script whose
        hash is the delegation part of the pool address (addr1x…). When the pool
        is overdue the swap must withdraw that stake account's rewards, which
        needs the staking script as a reference input. Like the pool script it
        is deployed on-chain keyed by its hash, so resolve it via
        ``get_script_from_address`` and re-type it as ``PlutusV3Script``.
        """
        addr = Address.decode(pool_address)
        stake_cred = addr.staking_part
        if not isinstance(stake_cred, ScriptHash):
            raise InvalidPoolError(
                "Overdue Dano ADA pool address has no script staking credential",
            )
        reward_addr = Address(staking_part=stake_cred, network=addr.network)
        sref = get_backend().get_script_from_address(
            Address(payment_part=stake_cred, network=addr.network),
        )
        if sref is None or sref.script is None:
            raise InvalidPoolError(
                "Dano staking script reference UTxO unavailable from backend",
            )
        utxo = sref.to_utxo()
        if utxo is None:
            raise InvalidPoolError(
                "Dano staking script reference UTxO unavailable from backend",
            )
        v3_script = PlutusV3Script(bytes.fromhex(sref.script))
        if bytes(plutus_script_hash(v3_script)) != bytes(stake_cred):
            raise InvalidPoolError(
                "Dano staking reference script hash does not match the pool "
                "staking credential",
            )
        utxo.output.script = v3_script
        return utxo, reward_addr

    @classmethod
    def dex_policy(cls) -> list[str] | None:
        """Return the validity-NFT policy id (the pool script hash)."""
        # Dano mints the validity NFT from the pool validator itself,
        # so the policy id == pool script hash. The 32-byte asset name is
        # a per-pool unique identifier.
        return [DANO_POOL_SCRIPT_HASH_MAINNET]

    @classmethod
    def pool_policy(cls) -> list[str] | None:
        """Return None: Dano uses a single NFT already covered by dex_policy."""
        # The validity NFT is already extracted by dex_policy(); Dano
        # uses a single NFT for both roles, so don't double-count.
        return None

    @classmethod
    def default_script_class(cls) -> type[PlutusV3Script]:
        """Return the default script class (PlutusV3) for Dano pools."""
        # Dano pool validators are PlutusV3 (verified on-chain: the script's
        # v3 hash equals the pool address payment credential).
        return PlutusV3Script

    @property
    def swap_forward(self) -> bool:
        """Return whether this DEX supports swap forwarding."""
        return False

    @property
    def stake_address(self) -> Address:
        """Return the pool's stake address."""
        return self._stake_address

    @classmethod
    def pool_datum_class(cls) -> type[DanoPoolDatum]:
        """Return the pool datum class for this DEX."""
        return DanoPoolDatum

    @classmethod
    def order_datum_class(cls) -> type[DanoOrderDatum]:
        """Return the order datum class for this DEX."""
        return DanoOrderDatum

    @property
    def pool_id(self) -> str:
        """A unique identifier for the pool."""
        if self.dex_nft is None:
            raise InvalidPoolError("Dano pool is missing its validity NFT.")
        return self.dex_nft.unit()

    # --- reserves ----------------------------------------------------------

    @property
    def _datum(self) -> DanoPoolDatum:
        return self.pool_datum  # type: ignore[return-value]

    # NOTE: Dendrite's `Assets` collection sorts units alphabetically,
    # so `assets.quantity(0)` is NOT necessarily token X. We always look
    # up reserves by the datum-declared unit_x / unit_y instead.

    @property
    def unit_a(self) -> str:
        """Return tokenX's asset unit (the canonical a-side)."""
        return self._datum.unit_x

    @property
    def unit_b(self) -> str:
        """Return tokenY's asset unit (the canonical b-side)."""
        return self._datum.unit_y

    @property
    def _x_carve(self) -> int:
        """Carve netted off the gross tokenX balance to get the active reserve.

        The platform fee, plus min-UTxO + swap-fee on the ADA (tokenX) side.
        """
        d = self._datum
        excluded_ada = ADA_MIN_UTXO + d.total_swap_fee if d.unit_x == "lovelace" else 0
        return d.platform_fee_x + excluded_ada

    @property
    def raw_x(self) -> int:
        """Return the raw (gross) tokenX balance held in the pool UTxO.

        ``assets`` stores the *active* (carve-netted) reserves — see
        ``post_init``/``skip_init`` — so the gross balance is reconstructed by
        adding the carve back. The tx-build path needs gross (platform fees +
        min-ADA stay in the pool output).
        """
        return self.assets[self._datum.unit_x] + self._x_carve

    @property
    def raw_y(self) -> int:
        """Return the raw (gross) tokenY balance held in the pool UTxO."""
        return self.assets[self._datum.unit_y] + self._datum.platform_fee_y

    @property
    def reserve_a(self) -> int:
        """Active reserve of tokenX (read directly — ``assets`` is carve-netted).

        See ``post_init`` / ``skip_init`` for the round-trip-safe representation.
        """
        return self.assets[self._datum.unit_x]

    @property
    def reserve_b(self) -> int:
        """Active reserve of tokenY (``assets`` is carve-netted at parse time)."""
        return self.assets[self._datum.unit_y]

    def _gross_assets(self) -> Assets:
        """The raw on-chain UTxO value bag (carve added back to the reserves).

        ``assets`` stores the carve-netted reserves; the tx-build path needs the
        true gross bag so the new pool output preserves the platform fees +
        min-ADA that stay in the pool.
        """
        d = self._datum
        g = Assets(root=dict(self.assets.root))
        g.root[d.unit_x] = g.root.get(d.unit_x, 0) + self._x_carve
        g.root[d.unit_y] = g.root.get(d.unit_y, 0) + d.platform_fee_y
        return g

    # --- math (single-band CLMM curve inherited from the base) -------------
    # ``virtual_reserves()`` + ``get_amount_out()``/``get_amount_in()`` + the
    # capacity cap live on ``AbstractConstantLiquidityPoolState``; Dano supplies
    # only the band bounds below. ``unit_a``/``unit_b`` == tokenX/tokenY and
    # ``reserve_a``/``reserve_b`` are the active (carve-out-netted) reserves, so
    # the base reproduces the original utils.ts:calculateConcentratedPoolSwap
    # port exactly. The tx-build path (``compute_pool_change``) keeps its own
    # virtual-reserve computation because it must net an in-tx staking reward.

    def _sqrt_price_bounds(self) -> tuple[tuple[int, int], tuple[int, int]]:
        """Band sqrt-price bounds: ``((lower_n, lower_d), (upper_n, upper_d))``."""
        d = self._datum
        return (
            (d.sqrt_lower_price.numerator, d.sqrt_lower_price.denominator),
            (d.sqrt_upper_price.numerator, d.sqrt_upper_price.denominator),
        )

    def min_amount_in(self, unit: str) -> int:
        """The smallest input of ``unit`` the pool's validator accepts in a swap.

        The datum's ``min_x_change`` for a tokenX input and ``min_y_change`` for
        a tokenY input. The validator refuses a swap whose input is below it.

        Raises:
            ValueError: ``unit`` is neither tokenX nor tokenY.
        """
        d = self._datum
        if unit == d.unit_x:
            return d.min_x_change
        if unit == d.unit_y:
            return d.min_y_change
        raise ValueError(f"Asset {unit} does not belong to pool {d.unit_x}/{d.unit_y}")

    # --- spec-driven helpers ----------------------------------------------

    def active_liquidity(self, staking_reward: int = 0) -> tuple[int, int]:
        """Return (poolinLPX, poolinLPY) per 00-biz-spec.md § Common Temp Vars.

        ``staking_reward`` is nonzero only when ADA rewards are being
        withdrawn into the pool as part of the same tx (see docs/05-04-swap.md
        "If token_x is ADA AND curEpoch > last_withdraw_epoch").
        """
        # The active liquidity IS the carve-netted reserve (reserve_a/reserve_b),
        # plus any in-tx ADA staking_reward withdrawn into the pool on the X side.
        # Equivalent to the old gross-minus-carve form, expressed in net terms.
        return self.reserve_a + staking_reward, self.reserve_b

    def compute_pool_change(
        self,
        delta_amount: int,
        staking_reward: int = 0,
    ) -> tuple[int, int]:
        """Return signed (poolChangeX, poolChangeY) per spec § Redeemer: Swap.

        Positive ``delta_amount`` => X→Y swap of ``delta_amount`` units of X;
        negative => Y→X swap of ``|delta_amount|`` units of Y.
        """
        d = self._datum
        pool_in_lp_x, pool_in_lp_y = self.active_liquidity(staking_reward)

        pa_n, pa_d = d.sqrt_lower_price.numerator, d.sqrt_lower_price.denominator
        pb_n, pb_d = d.sqrt_upper_price.numerator, d.sqrt_upper_price.denominator

        den_ab = pa_d * pb_d
        num_ab = pa_n * pb_n

        diff = pool_in_lp_y * den_ab - pool_in_lp_x * num_ab
        big = isqrt(
            diff * diff + 4 * pool_in_lp_x * pool_in_lp_y * pa_d * pa_d * pb_n * pb_n,
        )
        liq_num = pool_in_lp_y * den_ab + pool_in_lp_x * num_ab + big
        liq_den = 2 * (pb_n * pa_d - pb_d * pa_n)

        x_v = -(-(liq_num * pb_d) // (liq_den * pb_n)) + pool_in_lp_x
        y_v = -(-(liq_num * pa_n) // (liq_den * pa_d)) + pool_in_lp_y

        off_fee = FEE_BASIS - d.lp_fee_rate  # basis minus fee rate

        if delta_amount > 0:
            # poolChangeY is the new tokenY level ceil(Xv*Yv / (Xv +
            # poolChangeX*offFee)) minus Yv, clamped below at -poolinLPY,
            # rewritten here in exact integer arithmetic.
            numerator = x_v * y_v * FEE_BASIS
            denom = x_v * FEE_BASIS + delta_amount * off_fee
            # y_new_ceil is ceil(numerator/denom).
            y_new_ceil = -(-numerator // denom)
            pool_change_y = max(y_new_ceil - y_v, -pool_in_lp_y)
            return delta_amount, pool_change_y

        if delta_amount < 0:
            amount_y_in = -delta_amount
            numerator = x_v * y_v * FEE_BASIS
            denom = y_v * FEE_BASIS + amount_y_in * off_fee
            x_new_ceil = -(-numerator // denom)
            pool_change_x = max(x_new_ceil - x_v, -pool_in_lp_x)
            return pool_change_x, amount_y_in

        raise ValueError("delta_amount must be non-zero")

    def compute_new_datum(
        self,
        delta_amount: int,
        swap_fee: int,
        cur_epoch: int,
    ) -> DanoPoolDatum:
        """Build the new pool datum per spec § Redeemer: Swap § 3.2.

        Platform-fee accrual uses the redeemer ``delta_amount`` (verified
        against mainnet tx 716ce79…). ``swap_fee`` is the protocol-config
        constant added to ``total_swap_fee``.
        """
        d = self._datum
        new_x_fee = d.platform_fee_x
        new_y_fee = d.platform_fee_y

        if delta_amount > 0:
            lp_fee = (delta_amount * d.lp_fee_rate) // FEE_BASIS
            new_x_fee += (lp_fee * self.platform_fee_rate) // FEE_BASIS
        else:
            amt = -delta_amount
            lp_fee = (amt * d.lp_fee_rate) // FEE_BASIS
            new_y_fee += (lp_fee * self.platform_fee_rate) // FEE_BASIS

        return replace(
            d,
            platform_fee_x=new_x_fee,
            platform_fee_y=new_y_fee,
            total_swap_fee=d.total_swap_fee + swap_fee,
            last_withdraw_epoch=cur_epoch,
        )

    # --- swap construction -------------------------------------------------

    def _delta_from_in_assets(self, in_assets: Assets) -> int:
        """Signed redeemer delta_amount from user's intended input."""
        d = self._datum
        if len(in_assets) != 1:
            raise ValueError("in_assets must contain exactly one token")
        unit = in_assets.unit()
        qty = in_assets.quantity()
        if unit == d.unit_x:
            return qty
        if unit == d.unit_y:
            return -qty
        raise ValueError(f"Asset {unit} does not belong to pool {d.unit_x}/{d.unit_y}")

    def _new_pool_assets(
        self,
        base_assets: Assets,
        pool_change_x: int,
        pool_change_y: int,
        swap_fee: int,
        staking_reward: int = 0,
    ) -> Assets:
        d = self._datum
        # Copy the spent pool UTxO's exact value bag and mutate ONLY the traded
        # reserves + swap-fee lovelace. The pool's min-ADA, dex NFT, and any other
        # assets carry over untouched — the withdraw validator requires the
        # continuation to preserve them, and reconstructing from the net reserves
        # (``_gross_assets``) drops a token/token pool's real ADA (its min-ADA is
        # not a reserve, so ``assets`` never carried it).
        new = Assets(root=dict(base_assets.root))
        if self.dex_nft is not None:
            new.root[self.dex_nft.unit()] = 1
        new.root[d.unit_x] = new.root.get(d.unit_x, 0) + pool_change_x
        new.root[d.unit_y] = new.root.get(d.unit_y, 0) + pool_change_y
        # swap_fee (always lovelace) plus any staking reward withdrawn into the
        # pool stay in the pool's lovelace. The withdraw validator REQUIRES the
        # reward to land in the pool output, not the user's change (a reward
        # sent to change is rejected with error 3012).
        new.root["lovelace"] = new.root.get("lovelace", 0) + swap_fee + staking_reward
        return new

    def swap_utxo(  # noqa: C901, PLR0912, PLR0915
        self,
        address_source: Address,
        in_assets: Assets,
        out_assets: Assets,
        tx_builder: TransactionBuilder | None = None,
        extra_assets: Assets | None = None,
        address_target: Address | None = None,
        datum_target: PlutusData | None = None,
        staking_reward: int | None = None,
    ) -> tuple[TransactionOutput | None, PlutusData]:
        """Wire a direct-spend Dano swap into ``tx_builder``.

        Follows the Splash-style contract: this mutates ``tx_builder`` to
        add the pool script input and the withdraw-zero-trick withdrawal,
        then returns the new pool output + datum so the caller can add it
        with ``tx_builder.add_output(...)``.

        Caller contract:
          * Add user funding inputs to ``tx_builder`` FIRST.
          * Add the protocol-config UTxO to
            ``tx_builder.reference_inputs`` FIRST — it's used as a
            reference input AND its datum is parsed here to derive
            ``platform_fee_rate`` / ``swap_fee``. It is recognised by the
            NFT it holds; :meth:`protocol_config` gives its current out-ref.
          * Call this method; add the returned output to the builder.
          * Add the user's receive output + collateral, then build/sign.

        ``in_assets`` must carry exactly one asset belonging to this pool
        (either ``datum.unit_x`` or ``datum.unit_y``) with the user's
        intended input quantity.
        """
        if tx_builder is None:
            raise NotImplementedError(
                "tx_builder is required for Dano swap construction",
            )
        if self.tx_hash is None or self.tx_index is None:
            raise ValueError("pool tx_hash/tx_index required (fetched from backend)")
        if self.dex_nft is None:
            raise InvalidPoolError("pool UTxO has no validity NFT")

        # Protocol config must be a reference input on tx_builder.
        pc_utxo = _find_protocol_config(tx_builder)
        if pc_utxo is None:
            raise ValueError(
                "Protocol-config UTxO must be added to tx_builder.reference_inputs "
                "before calling swap_utxo (the UTxO holding the NFT "
                f"{PROTOCOL_CONFIG_NFT_UNIT_MAINNET})",
            )
        pc_datum = pc_utxo.output.datum if pc_utxo.output.datum is not None else None
        if pc_datum is None:
            raise ValueError("Protocol-config UTxO is missing its inline datum")
        self.platform_fee_rate, swap_fee = _parse_protocol_config_datum(
            pc_datum.to_cbor_hex()
            if hasattr(pc_datum, "to_cbor_hex")
            else pc_datum.cbor.hex(),
        )

        # Derive epoch AND slot from a single wall-clock reading so the pool
        # datum's last_withdraw_epoch and the tx validity range (set below)
        # encode the same epoch — the withdraw validator cross-checks them.
        now_ms = int(time.time() * 1000)
        cur_epoch = _current_epoch_mainnet(now_ms)

        delta_amount = self._delta_from_in_assets(in_assets)
        minimum = self.min_amount_in(in_assets.unit())
        if abs(delta_amount) < minimum:
            raise InvalidPoolError(
                f"Swap input {abs(delta_amount)} is below the pool's minimum input "
                f"{minimum}; the validator rejects it.",
            )

        # Rebuild the pool input UTxO. Address is fetched from the pool tx so we
        # pick up the correct form (addr1x… or addr1w…); the addr1x delegation
        # part also carries the per-pool staking credential used below.
        # The spent pool input value is the GROSS on-chain bag (assets is net).
        pool_in_assets = self._gross_assets()
        if self.dex_nft is not None:
            pool_in_assets.root[self.dex_nft.unit()] = 1

        order_info = get_backend().get_pool_in_tx(
            self.tx_hash,
            assets=[self.dex_nft.unit()],
            addresses=self.pool_selector().addresses,
        )
        if not order_info:
            raise InvalidPoolError("Could not re-fetch pool UTxO address via backend")
        pool_address = order_info[0].address

        # Seed the input value + new pool output from the pool UTxO's EXACT
        # on-chain value bag (min-ADA, dex NFT, any stray assets included) so the
        # swap mutates only the traded reserves + swap-fee lovelace. Reconstructing
        # from the net reserves (``_gross_assets``) drops a token/token pool's real
        # ADA — its min-ADA is not a reserve, so ``assets`` never carried it — and
        # the withdraw validator then rejects the continuation for not preserving
        # it (mirrors SaturnSwap reading its input's coin). Resolve the raw UTxO by
        # out-ref via the chain context; fall back to the reconstructed gross bag
        # when a context cannot resolve by out-ref.
        pool_bag = pool_in_assets
        resolve_utxo = getattr(tx_builder.context, "utxo_by_tx_id", None)
        if resolve_utxo is not None:
            raw_utxo = resolve_utxo(self.tx_hash, self.tx_index)
            if raw_utxo is not None:
                pool_bag = _value_to_assets(raw_utxo.output.amount)

        # Overdue ADA pool: when curEpoch > last_withdraw_epoch the validator
        # requires the pool's accrued staking rewards to be withdrawn from the
        # per-pool stake credential in the SAME tx (a second withdrawal) and the
        # reward folded into the pool's effective liquidity. The reward is often
        # zero (registered but not yet matured), but the withdrawal must still
        # be present for the validator to accept the last_withdraw_epoch bump.
        # Token/token pools have no ADA stake and are unaffected.
        is_overdue = (
            self._datum.unit_x == "lovelace"
            and cur_epoch > self._datum.last_withdraw_epoch
        )
        staking_ref_utxo: UTxO | None = None
        staking_reward_addr: Address | None = None
        if is_overdue:
            staking_ref_utxo, staking_reward_addr = self._staking_reference(
                pool_address,
            )
            if staking_reward is None:
                staking_reward = get_backend().get_stake_rewards(staking_reward_addr)
        reward = staking_reward or 0

        pool_change_x, pool_change_y = self.compute_pool_change(delta_amount, reward)

        # Capacity guard. compute_pool_change CLAMPS the output to the band
        # reserve when a swap would drain the whole concentrated-liquidity band,
        # but the validator REJECTS a clamped swap on-chain: the full band
        # reserve is unreachable with finite input (which is also why
        # get_amount_in raises there). Refuse rather than emit a tx that cannot
        # validate; callers size the input with get_amount_in to stay strictly
        # in range.
        lp_x, lp_y = self.active_liquidity(reward)
        if (delta_amount > 0 and pool_change_y <= -lp_y) or (
            delta_amount < 0 and pool_change_x <= -lp_x
        ):
            raise InvalidPoolError(
                "Swap exceeds the pool's concentrated-liquidity band capacity; "
                "the validator rejects a capacity-clamped swap. Size the input "
                "with get_amount_in to stay strictly in range.",
            )

        # Slippage: out_assets.quantity() is caller's min_out.
        computed_out = -pool_change_y if delta_amount > 0 else -pool_change_x
        if out_assets is not None and out_assets.quantity() > computed_out:
            raise InvalidPoolError(
                f"Slippage: computed_out={computed_out} < requested "
                f"min_out={out_assets.quantity()}",
            )

        new_datum = self.compute_new_datum(delta_amount, swap_fee, cur_epoch)
        new_pool_assets = self._new_pool_assets(
            pool_bag,
            pool_change_x,
            pool_change_y,
            swap_fee,
            reward,
        )

        input_utxo = UTxO(
            input=TransactionInput(
                transaction_id=TransactionId(bytes.fromhex(self.tx_hash)),
                index=self.tx_index,
            ),
            output=TransactionOutput(
                address=Address.decode(pool_address),
                amount=asset_to_value(pool_bag),
                datum=self._datum,
            ),
        )

        new_pool_output = TransactionOutput(
            address=Address.decode(pool_address),
            amount=asset_to_value(new_pool_assets),
            datum=new_datum,
        )

        script_ref = self.reference_utxo()
        if script_ref is None:
            raise InvalidPoolError(
                "Pool script reference UTxO unavailable from backend",
            )

        # Fold this pool into the tx's shared Dano swap batch. A Dano tx spends
        # N >= 1 pool UTxOs under ONE withdraw-zero: every Spend redeemer and the
        # single Withdraw redeemer carry the same batch vector, resolved
        # POST-BUILD in ``DanoSwapRedeemer.set_idx`` (the builder runs it after
        # assigning redeemer indices). Composing another Dano pool into the same
        # ``tx_builder`` appends here and reuses the existing withdraw-zero — the
        # first pool folded in owns it, later pools only extend the batch.
        batch = getattr(tx_builder, "_dano_swap_batch", None)
        if batch is None:
            batch = []
            tx_builder._dano_swap_batch = batch
        first_dano = len(batch) == 0
        batch.append((input_utxo.input, delta_amount))

        spend_redeemer = DanoSwapRedeemer(
            pool_input=input_utxo.input,
            delta_amount=delta_amount,
            is_withdraw=False,
        )
        tx_builder.add_script_input(
            utxo=input_utxo,
            script=script_ref,
            redeemer=Redeemer(spend_redeemer),
        )

        # Add the withdraw-zero (and its batch Withdraw redeemer) exactly once per
        # tx. Merge into any existing withdrawals rather than overwrite, so a
        # prior Dano pool's withdraw-zero and any overdue per-pool staking
        # withdrawal survive.
        reward_addr = Address.from_primitive(DANO_POOL_REWARD_ADDRESS_MAINNET)
        withdrawals: dict[bytes, int] = (
            dict(tx_builder.withdrawals) if tx_builder.withdrawals else {}
        )
        withdrawals[bytes(reward_addr)] = 0
        if is_overdue and staking_reward_addr is not None:
            withdrawals[bytes(staking_reward_addr)] = reward
        tx_builder.withdrawals = Withdrawals(withdrawals)
        if first_dano:
            withdraw_redeemer = DanoSwapRedeemer(
                pool_input=input_utxo.input,
                delta_amount=delta_amount,
                is_withdraw=True,
                protocol_config_input=pc_utxo.input,
            )
            tx_builder.add_withdrawal_script(
                script_ref,
                Redeemer(withdraw_redeemer),
            )
        if is_overdue and staking_ref_utxo is not None:
            # Per-pool staking-reward withdrawal. Its redeemer is pool-input
            # indexed (like Spend, NOT the protocol-config-indexed withdraw-zero).
            # add_withdrawal_script also registers the staking script reference
            # input automatically.
            staking_redeemer = DanoSwapRedeemer(
                pool_input=input_utxo.input,
                delta_amount=delta_amount,
                is_withdraw=False,
            )
            tx_builder.add_withdrawal_script(
                staking_ref_utxo,
                Redeemer(staking_redeemer),
            )

        # The withdraw validator derives curEpoch from the tx validity range and
        # requires it to match new_datum.last_withdraw_epoch. Without a validity
        # range the script terminates. Mirror the clmm-sdk's
        # setValidity(now-2min, now+4min), derived from the same now_ms used for
        # cur_epoch so both encode the same epoch. (Edge case: a swap built in
        # the first 2 min / last 4 min of an epoch can straddle the boundary —
        # the clmm-sdk has the same exposure.)
        cur_slot = _current_slot_mainnet(now_ms)
        if tx_builder.validity_start is None:
            tx_builder.validity_start = cur_slot - 120
        if tx_builder.ttl is None:
            tx_builder.ttl = cur_slot + 240

        return new_pool_output, new_datum

    # --- post-init ---------------------------------------------------------

    @classmethod
    def skip_init(cls, values: dict[str, Any]) -> bool:
        """Skip parsing when re-ingesting an already-parsed (dumped) pool.

        A parsed Dano pool exposes its ``dex_nft`` as a separate field and stores
        the *active* (carve-netted) reserves in ``assets`` (see ``post_init``). On
        re-ingest the carve must NOT be applied again, so the presence of
        ``dex_nft`` in the construction values is the "already parsed" signal:
        surface the derived ``fee`` and skip ``post_init`` (which would re-net).
        A fresh chain parse carries the dex NFT *inside* the assets bag (extracted
        later), not as a ``dex_nft`` key, so it takes the full parse path. Mirrors
        VyFi / WingRiders V2; makes the serialize→reingest round-trip idempotent
        for both the dendrite model_dump form and a downstream consumer's
        net-reserves view.
        """
        if "dex_nft" in values:
            if not isinstance(values["assets"], Assets):
                values["assets"] = Assets.model_validate(values["assets"])
            datum = cls.pool_datum_class().from_cbor(values["datum_cbor"])
            values["fee"] = datum.lp_fee_rate
            return True
        return False

    @classmethod
    def post_init(cls, values: dict[str, Any]) -> dict[str, Any]:
        """Post-initialization: surface ``lp_fee_rate`` and carve-net the reserves.

        Subtracts the platform fee (+ ADA min-utxo + swap-fee on the ADA side)
        from ``assets`` so the stored balances are the *active* reserves
        (``reserve_a``/``reserve_b`` read them directly). This is the derive-once
        step that ``skip_init`` skips on re-ingest, so the round-trip is
        idempotent; ``raw_x``/``_gross_assets`` add the carve back for tx-build.
        """
        values = super().post_init(values)
        # Surface lp_fee_rate on the model so `volume_fee` works out of the box.
        datum = cls.pool_datum_class().from_cbor(values["datum_cbor"])
        values["fee"] = datum.lp_fee_rate
        # Carve-net the reserves in place (skipped on re-ingest via skip_init).
        assets = values["assets"]
        excluded_ada = (
            ADA_MIN_UTXO + datum.total_swap_fee if datum.unit_x == "lovelace" else 0
        )
        assets.root[datum.unit_x] = (
            assets.root.get(datum.unit_x, 0) - datum.platform_fee_x - excluded_ada
        )
        assets.root[datum.unit_y] = (
            assets.root.get(datum.unit_y, 0) - datum.platform_fee_y
        )
        return values

    @property
    def tvl(self) -> Decimal:
        """Return the pool's total value locked, in ADA."""
        if self.unit_a != "lovelace":
            raise NotImplementedError("TVL only implemented for ADA pools.")
        return 2 * (Decimal(self.reserve_a) / Decimal(10**6)).quantize(
            Decimal(1) / Decimal(10**6),
        )


def _reset_protocol_config_lock_in_child() -> None:
    """Give a forked child process a free protocol-config lock.

    A fork copies the lock in whatever state it is in, but only the forking
    thread survives in the child: a lock held by any other thread would stay
    held forever there. The child starts with a new lock and no read in flight.
    """
    DanoCLMMState._protocol_config_lock = threading.Lock()
    DanoCLMMState._protocol_config_read_started_at = None


# ``os.register_at_fork`` is not available on every platform (e.g. Windows,
# which has no fork).
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_protocol_config_lock_in_child)
