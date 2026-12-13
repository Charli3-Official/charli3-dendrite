"""Dano protocol config: located by its NFT, its swap fee is the batcher fee.

Every Dano swap pays the protocol config's ``swap_fee`` (lovelace) into the
pool it spends, so ``batcher_fee`` reports that fee. The config UTxO is found
by the NFT it holds, both through the backend (for the fee) and among a
transaction's reference inputs (for building the swap), so a move of the
config UTxO does not break either.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import charli3_dendrite.backend as backend_module
import pytest
from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dataclasses.models import ScriptReference
from charli3_dendrite.dexs.amm import dano
from charli3_dendrite.dexs.amm.dano import PROTOCOL_CONFIG_ADDRESS_MAINNET
from charli3_dendrite.dexs.amm.dano import PROTOCOL_CONFIG_NFT_NAME_MAINNET
from charli3_dendrite.dexs.amm.dano import PROTOCOL_CONFIG_NFT_POLICY_MAINNET
from charli3_dendrite.dexs.amm.dano import PROTOCOL_CONFIG_NFT_UNIT_MAINNET
from charli3_dendrite.dexs.amm.dano import PROTOCOL_CONFIG_OUT_REF_MAINNET
from charli3_dendrite.dexs.amm.dano import DanoCLMMState
from charli3_dendrite.dexs.amm.dano import DanoSwapRedeemer
from charli3_dendrite.dexs.amm.dano import _find_protocol_config
from charli3_dendrite.dexs.core.errors import InvalidPoolError
from pycardano import Address
from pycardano import MultiAsset
from pycardano import PlutusData
from pycardano import Redeemer
from pycardano import TransactionBuilder
from pycardano import TransactionId
from pycardano import TransactionInput
from pycardano import TransactionOutput
from pycardano import UTxO
from pycardano import Value

_FIX = json.loads(
    (Path(__file__).parent / "data" / "dano_pool_fixtures.json").read_text(),
)

MOVED_TX = "ab" * 32
PLATFORM_FEE_RATE = 1000
SWAP_FEE = 750_000
NEW_SWAP_FEE = 900_000


@dataclass
class _ConfigDatum(PlutusData):
    CONSTR_ID = 0
    platform_fee_rate: int
    swap_fee: int


def _config_cbor(platform_fee_rate: int, swap_fee: int) -> str:
    return _ConfigDatum(platform_fee_rate, swap_fee).to_cbor_hex()


class _FakeBackend:
    """Answers the protocol-config lookup; records every call."""

    def __init__(self, swap_fee: int, tx_hash: str = MOVED_TX) -> None:
        self.swap_fee = swap_fee
        self.tx_hash = tx_hash
        self.calls: list[tuple[str, str | None]] = []

    def get_datum_from_address(
        self,
        address: Address,
        asset: str | None = None,
    ) -> ScriptReference | None:
        self.calls.append((str(address), asset))
        return ScriptReference(
            tx_hash=self.tx_hash,
            tx_index=0,
            address=str(address),
            assets=Assets(
                root={"lovelace": 2_000_000, PROTOCOL_CONFIG_NFT_UNIT_MAINNET: 1},
            ),
            datum_hash=None,
            datum_cbor=_config_cbor(PLATFORM_FEE_RATE, self.swap_fee),
            script=None,
        )


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """A controllable clock; the protocol-config cache starts empty."""
    c = _Clock()
    monkeypatch.setattr(dano, "_clock", c)
    monkeypatch.setattr(DanoCLMMState, "_protocol_config", dano.PINNED_PROTOCOL_CONFIG)
    monkeypatch.setattr(DanoCLMMState, "_protocol_config_checked_at", None)
    return c


@pytest.fixture(autouse=True)
def _protocol_config_lock(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test starts with a free protocol-config lock and no read in flight.

    The lock in place when the test ends (one the test swapped in, if any) must
    be free and no read may be marked in flight: a caller that returned without
    releasing the lock would stall every later caller.
    """
    monkeypatch.setattr(DanoCLMMState, "_protocol_config_lock", threading.Lock())
    monkeypatch.setattr(DanoCLMMState, "_protocol_config_read_started_at", None)
    yield
    assert not DanoCLMMState._protocol_config_lock.locked(), "lock left held"
    assert DanoCLMMState._protocol_config_read_started_at is None


def _use_backend(monkeypatch: pytest.MonkeyPatch, backend: object | None) -> None:
    monkeypatch.setattr(backend_module, "BACKEND", backend)
    monkeypatch.setattr(backend_module, "set_default_backend", lambda: None)


def _pool(key: str = "both_reserve") -> DanoCLMMState:
    return DanoCLMMState.model_validate(_FIX[key]["row"])


def test_constants_name_the_config_nft_and_address() -> None:
    """The config NFT, address and last known out-ref."""
    assert PROTOCOL_CONFIG_NFT_POLICY_MAINNET == (
        "bc2d3b7cf1009c788b1daf2208a38026ab20d7f8209d896ad1a09c14"
    )
    assert PROTOCOL_CONFIG_NFT_NAME_MAINNET == (
        "72f9dae79bb2dfa39bd8fadf089ea0c8377b5eaa3caef0549396668aef1f9187"
    )
    assert PROTOCOL_CONFIG_NFT_UNIT_MAINNET == (
        PROTOCOL_CONFIG_NFT_POLICY_MAINNET + PROTOCOL_CONFIG_NFT_NAME_MAINNET
    )
    assert PROTOCOL_CONFIG_ADDRESS_MAINNET == (
        "addr1z8afjx7zl8zzqmnj6ufmcdy85uh8jqg90j4m35myh6lwlrectd0zw3ydwgtk9hpse3mgyezedms0y054fa47vfkt08qsdxsvyq"
    )
    assert PROTOCOL_CONFIG_OUT_REF_MAINNET == (
        "67380365f2c95ebeb2feaef321c29462550e54b9bd888ae453170e679a8914a0",
        0,
    )


@pytest.mark.usefixtures("clock")
def test_batcher_fee_is_the_config_swap_fee(monkeypatch: pytest.MonkeyPatch) -> None:
    """The batcher fee is the swap fee of the config found by its NFT."""
    fake = _FakeBackend(swap_fee=SWAP_FEE)
    _use_backend(monkeypatch, fake)

    assert _pool().batcher_fee() == Assets(lovelace=SWAP_FEE)
    assert fake.calls == [
        (PROTOCOL_CONFIG_ADDRESS_MAINNET, PROTOCOL_CONFIG_NFT_UNIT_MAINNET),
    ]
    config = DanoCLMMState.protocol_config()
    assert config.out_ref == (MOVED_TX, 0)
    assert config.platform_fee_rate == PLATFORM_FEE_RATE
    assert config.swap_fee == SWAP_FEE


def test_config_is_cached_until_the_ttl_expires(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read is reused until the TTL expires, then refreshed."""
    fake = _FakeBackend(swap_fee=SWAP_FEE)
    _use_backend(monkeypatch, fake)
    pool = _pool()

    assert pool.batcher_fee() == Assets(lovelace=SWAP_FEE)
    fake.swap_fee = NEW_SWAP_FEE
    clock.now += dano.PROTOCOL_CONFIG_CACHE_TTL_SECONDS - 1
    assert pool.batcher_fee() == Assets(lovelace=SWAP_FEE)
    assert len(fake.calls) == 1

    clock.now += 2
    assert pool.batcher_fee() == Assets(lovelace=NEW_SWAP_FEE)
    assert len(fake.calls) == 2  # noqa: PLR2004


@pytest.mark.usefixtures("clock")
def test_fallback_without_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a backend the pinned config applies."""
    _use_backend(monkeypatch, None)

    assert _pool().batcher_fee() == Assets(lovelace=500_000)
    assert DanoCLMMState._batcher == Assets(lovelace=500_000)
    assert DanoCLMMState.protocol_config().out_ref == PROTOCOL_CONFIG_OUT_REF_MAINNET
    assert DanoCLMMState._protocol_config_checked_at is None


def test_keeps_the_last_known_config_when_the_backend_has_no_answer(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No answer or a failed read keeps the last known config."""
    fake = _FakeBackend(swap_fee=SWAP_FEE)
    _use_backend(monkeypatch, fake)
    pool = _pool()
    assert pool.batcher_fee() == Assets(lovelace=SWAP_FEE)

    def _no_answer(address: Address, asset: str | None = None) -> None:  # noqa: ARG001
        return None

    monkeypatch.setattr(fake, "get_datum_from_address", _no_answer)
    clock.now += dano.PROTOCOL_CONFIG_CACHE_TTL_SECONDS + 1
    assert pool.batcher_fee() == Assets(lovelace=SWAP_FEE)

    def _fails(address: Address, asset: str | None = None) -> None:  # noqa: ARG001
        raise ConnectionError("backend unavailable")

    monkeypatch.setattr(fake, "get_datum_from_address", _fails)
    clock.now += dano.PROTOCOL_CONFIG_CACHE_TTL_SECONDS + 1
    assert pool.batcher_fee() == Assets(lovelace=SWAP_FEE)


# Upper bound on any wait a test makes; a passing run never reaches it.
_WAIT_SECONDS = 10.0


class _BlockingBackend(_FakeBackend):
    """Holds each protocol-config read open until ``release`` is set."""

    def __init__(self, swap_fee: int) -> None:
        super().__init__(swap_fee=swap_fee)
        self.started = threading.Event()
        self.release = threading.Event()
        self.reads_started = 0
        # Set when a read is never released. Recorded rather than raised: the
        # read's own error handling would swallow an exception raised here.
        self.release_timed_out = False

    def get_datum_from_address(
        self,
        address: Address,
        asset: str | None = None,
    ) -> ScriptReference | None:
        self.reads_started += 1
        self.started.set()
        if not self.release.wait(_WAIT_SECONDS):
            self.release_timed_out = True
        return super().get_datum_from_address(address, asset)


class _TracingLock:
    """Wraps a lock; signals ``acquiring`` when a caller tries to take it.

    ``timeouts`` records the timeout of every attempt to take the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.acquiring = threading.Event()
        self.timeouts: list[float] = []

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.timeouts.append(timeout)
        self.acquiring.set()
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


class _Caller(threading.Thread):
    """Calls ``protocol_config`` on its own thread and keeps the answer."""

    def __init__(self, done: threading.Event | None = None) -> None:
        super().__init__(daemon=True)
        self.done = done
        self.result: dano.DanoProtocolConfig | None = None

    def run(self) -> None:
        self.result = DanoCLMMState.protocol_config()
        if self.done is not None:
            self.done.set()

    def finish(self) -> dano.DanoProtocolConfig | None:
        self.join(_WAIT_SECONDS)
        assert not self.is_alive(), "protocol_config did not return"
        return self.result


class _Threads:
    """Blocking backends and caller threads, released and joined on teardown."""

    def __init__(self) -> None:
        self.backends: list[_BlockingBackend] = []
        self.callers: list[_Caller] = []

    def backend(self, swap_fee: int) -> _BlockingBackend:
        backend = _BlockingBackend(swap_fee=swap_fee)
        self.backends.append(backend)
        return backend

    def caller(self, done: threading.Event | None = None) -> _Caller:
        caller = _Caller(done=done)
        self.callers.append(caller)
        caller.start()
        return caller

    def close(self) -> None:
        for backend in self.backends:
            backend.release.set()
        for caller in self.callers:
            caller.join(_WAIT_SECONDS)


@pytest.fixture()
def threads(clock: _Clock) -> Iterator[_Threads]:  # noqa: ARG001
    """Releases every blocked read and joins every caller after the test.

    Depends on ``clock`` so the threads finish before the patched cache state
    is restored, and no read is left holding the lock into the next test.
    """
    t = _Threads()
    try:
        yield t
    finally:
        t.close()
    assert not [c for c in t.callers if c.is_alive()], "a caller did not return"
    assert not [
        b for b in t.backends if b.release_timed_out
    ], "a blocked read was never released"


def test_concurrent_caller_waits_for_the_read_in_flight(
    monkeypatch: pytest.MonkeyPatch,
    threads: _Threads,
) -> None:
    """A caller arriving during a read gets the config that read returns.

    It is not handed the previous config as if it were fresh, and the backend
    is read once.
    """
    monkeypatch.setattr(dano, "PROTOCOL_CONFIG_READ_WAIT_SECONDS", _WAIT_SECONDS)
    fake = threads.backend(swap_fee=SWAP_FEE)
    _use_backend(monkeypatch, fake)
    lock = _TracingLock()
    monkeypatch.setattr(DanoCLMMState, "_protocol_config_lock", lock)

    first = threads.caller()
    assert fake.started.wait(_WAIT_SECONDS)

    # The second caller either returns or blocks on the lock; wait for one.
    lock.acquiring.clear()
    second = threads.caller(done=lock.acquiring)
    assert lock.acquiring.wait(_WAIT_SECONDS)

    fake.release.set()
    assert first.finish() == second.finish()
    assert second.result is not None
    assert second.result.swap_fee == SWAP_FEE
    assert second.result.out_ref == (MOVED_TX, 0)
    assert len(fake.calls) == 1
    assert not fake.release_timed_out
    assert not lock.locked()


def test_caller_past_the_wait_bound_gets_the_last_known_config(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    threads: _Threads,
) -> None:
    """A read outlasting the wait bound does not hold up other callers.

    The caller that gave up waiting returns the last known config without
    reading the backend, and leaves the check time stale.
    """
    monkeypatch.setattr(dano, "PROTOCOL_CONFIG_READ_WAIT_SECONDS", 0.05)
    fake = threads.backend(swap_fee=SWAP_FEE)
    _use_backend(monkeypatch, fake)
    last_known = dano.DanoProtocolConfig(
        out_ref=("cd" * 32, 1),
        platform_fee_rate=PLATFORM_FEE_RATE,
        swap_fee=NEW_SWAP_FEE,
    )
    stale_at = clock.now - dano.PROTOCOL_CONFIG_CACHE_TTL_SECONDS - 1
    monkeypatch.setattr(DanoCLMMState, "_protocol_config", last_known)
    monkeypatch.setattr(DanoCLMMState, "_protocol_config_checked_at", stale_at)

    first = threads.caller()
    assert fake.started.wait(_WAIT_SECONDS)

    second = threads.caller()
    assert second.finish() == last_known
    assert DanoCLMMState._protocol_config_checked_at == stale_at
    assert not DanoCLMMState._protocol_config_is_fresh()
    assert fake.reads_started == 1

    fake.release.set()
    assert first.finish() is not None
    assert first.result is not None
    assert first.result.swap_fee == SWAP_FEE
    assert DanoCLMMState._protocol_config_checked_at == clock.now
    assert len(fake.calls) == 1
    assert not fake.release_timed_out


def test_check_time_is_stamped_when_the_read_completes(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    threads: _Threads,
) -> None:
    """The check time is not advanced while a read is in flight."""
    fake = threads.backend(swap_fee=SWAP_FEE)
    _use_backend(monkeypatch, fake)

    caller = threads.caller()
    assert fake.started.wait(_WAIT_SECONDS)
    assert DanoCLMMState._protocol_config_checked_at is None
    assert DanoCLMMState._protocol_config == dano.PINNED_PROTOCOL_CONFIG
    assert DanoCLMMState._protocol_config_read_started_at == clock.now

    fake.release.set()
    assert caller.finish() is not None
    assert DanoCLMMState._protocol_config_checked_at == clock.now
    assert DanoCLMMState._protocol_config_read_started_at is None
    assert DanoCLMMState._protocol_config.swap_fee == SWAP_FEE
    assert not fake.release_timed_out


def _no_answer(address: Address, asset: str | None = None) -> None:  # noqa: ARG001
    return None


def _fails(address: Address, asset: str | None = None) -> None:  # noqa: ARG001
    raise ConnectionError("backend unavailable")


@pytest.mark.parametrize("read", [_no_answer, _fails], ids=["no_answer", "fails"])
def test_unanswered_read_is_not_repeated_within_the_ttl(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    read: object,
) -> None:
    """An empty or failed read keeps the last config and stamps the check time."""
    fake = _FakeBackend(swap_fee=SWAP_FEE)
    calls: list[str | None] = []

    def _read(address: Address, asset: str | None = None) -> None:
        calls.append(asset)
        return read(address, asset)  # type: ignore[operator]

    monkeypatch.setattr(fake, "get_datum_from_address", _read)
    _use_backend(monkeypatch, fake)

    assert DanoCLMMState.protocol_config() == dano.PINNED_PROTOCOL_CONFIG
    assert DanoCLMMState._protocol_config_checked_at == clock.now
    assert DanoCLMMState._protocol_config_read_started_at is None
    clock.now += dano.PROTOCOL_CONFIG_CACHE_TTL_SECONDS - 1
    assert DanoCLMMState.protocol_config() == dano.PINNED_PROTOCOL_CONFIG
    assert len(calls) == 1

    clock.now += 2
    assert DanoCLMMState.protocol_config() == dano.PINNED_PROTOCOL_CONFIG
    assert len(calls) == 2  # noqa: PLR2004
    assert DanoCLMMState._protocol_config_checked_at == clock.now


class _Interrupted(BaseException):
    """Stands in for an interruption raised during a read (not an ``Exception``)."""


def test_interrupted_read_is_not_stamped_and_frees_the_read(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read interrupted by a ``BaseException`` propagates it and stamps nothing.

    The config stays due for a read, no read is left marked in flight and the
    lock is free (checked at teardown), so the next caller reads again.
    """
    fake = _FakeBackend(swap_fee=SWAP_FEE)

    def _interrupt(address: Address, asset: str | None = None) -> None:  # noqa: ARG001
        raise _Interrupted

    monkeypatch.setattr(fake, "get_datum_from_address", _interrupt)
    _use_backend(monkeypatch, fake)

    with pytest.raises(_Interrupted):
        DanoCLMMState.protocol_config()
    assert DanoCLMMState._protocol_config_checked_at is None
    assert DanoCLMMState._protocol_config_read_started_at is None
    assert not DanoCLMMState._protocol_config_lock.locked()
    assert DanoCLMMState._protocol_config == dano.PINNED_PROTOCOL_CONFIG

    answering = _FakeBackend(swap_fee=NEW_SWAP_FEE)
    _use_backend(monkeypatch, answering)
    assert DanoCLMMState.protocol_config().swap_fee == NEW_SWAP_FEE
    assert DanoCLMMState._protocol_config_checked_at == clock.now
    assert len(answering.calls) == 1


_LAST_KNOWN = dano.DanoProtocolConfig(
    out_ref=("cd" * 32, 1),
    platform_fee_rate=PLATFORM_FEE_RATE,
    swap_fee=NEW_SWAP_FEE,
)


@dataclass
class _ReadInFlight:
    backend: _BlockingBackend
    lock: _TracingLock
    reader: _Caller
    stale_at: float


def _hold_a_read_open(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    threads: _Threads,
    wait_seconds: float,
) -> _ReadInFlight:
    """Start a read at ``clock.now`` over a stale cache and hold it open."""
    monkeypatch.setattr(dano, "PROTOCOL_CONFIG_READ_WAIT_SECONDS", wait_seconds)
    fake = threads.backend(swap_fee=SWAP_FEE)
    _use_backend(monkeypatch, fake)
    lock = _TracingLock()
    monkeypatch.setattr(DanoCLMMState, "_protocol_config_lock", lock)
    stale_at = clock.now - dano.PROTOCOL_CONFIG_CACHE_TTL_SECONDS - 1
    monkeypatch.setattr(DanoCLMMState, "_protocol_config", _LAST_KNOWN)
    monkeypatch.setattr(DanoCLMMState, "_protocol_config_checked_at", stale_at)

    reader = threads.caller()
    assert fake.started.wait(_WAIT_SECONDS)
    assert DanoCLMMState._protocol_config_read_started_at == clock.now
    lock.timeouts.clear()
    return _ReadInFlight(backend=fake, lock=lock, reader=reader, stale_at=stale_at)


def _finish_the_read(clock: _Clock, read: _ReadInFlight) -> None:
    read.backend.release.set()
    result = read.reader.finish()
    assert result is not None
    assert result.swap_fee == SWAP_FEE
    assert DanoCLMMState._protocol_config_checked_at == clock.now
    assert DanoCLMMState._protocol_config_read_started_at is None
    assert len(read.backend.calls) == 1
    assert not read.backend.release_timed_out
    assert not read.lock.locked()


def test_callers_after_the_wait_bound_do_not_wait(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    threads: _Threads,
) -> None:
    """Once the bound has passed since a read started, callers stop waiting on it.

    Each caller returns the last known config at once, without trying the
    lock, reading the backend or stamping the check time, so several calls
    together take less than one bound.
    """
    wait_seconds = 0.2
    calls = 5
    read = _hold_a_read_open(clock, monkeypatch, threads, wait_seconds)
    clock.now += wait_seconds

    results = [DanoCLMMState.protocol_config() for _ in range(calls)]

    assert results == [_LAST_KNOWN] * calls
    assert read.lock.timeouts == []
    assert read.backend.reads_started == 1
    assert DanoCLMMState._protocol_config_checked_at == read.stale_at

    _finish_the_read(clock, read)


def test_caller_within_the_wait_bound_waits_only_the_remainder(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    threads: _Threads,
) -> None:
    """A caller arriving part-way through the bound waits only for the rest of it."""
    remainder = 0.05
    read = _hold_a_read_open(clock, monkeypatch, threads, _WAIT_SECONDS)
    clock.now += _WAIT_SECONDS - remainder

    started = time.monotonic()
    assert DanoCLMMState.protocol_config() == _LAST_KNOWN
    elapsed = time.monotonic() - started

    assert read.lock.timeouts == [pytest.approx(remainder)]
    assert elapsed < _WAIT_SECONDS / 2
    assert read.backend.reads_started == 1
    assert DanoCLMMState._protocol_config_checked_at == read.stale_at

    _finish_the_read(clock, read)


class _CompletingLock(_TracingLock):
    """Stamps the check time as it is taken, as if a read had just completed."""

    def __init__(self, clock: _Clock) -> None:
        super().__init__()
        self._clock = clock

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        acquired = super().acquire(blocking, timeout)
        if acquired:
            DanoCLMMState._protocol_config_checked_at = self._clock.now
        return acquired


def test_caller_finding_the_config_fresh_under_the_lock_releases_it(
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller whose re-check finds a completed read returns it and frees the lock."""
    fake = _FakeBackend(swap_fee=SWAP_FEE)
    _use_backend(monkeypatch, fake)
    lock = _CompletingLock(clock)
    monkeypatch.setattr(DanoCLMMState, "_protocol_config_lock", lock)

    assert DanoCLMMState.protocol_config() == dano.PINNED_PROTOCOL_CONFIG
    assert len(lock.timeouts) == 1
    assert fake.calls == []
    assert not lock.locked()
    assert DanoCLMMState._protocol_config_read_started_at is None


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the platform has no fork")
def test_forked_child_gets_a_free_protocol_config_lock() -> None:
    """A lock held when the process forks is free in the child, with no read in flight."""
    held = DanoCLMMState._protocol_config_lock
    assert held.acquire(timeout=_WAIT_SECONDS)
    DanoCLMMState._protocol_config_read_started_at = 1.0
    try:
        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the child
            lock = DanoCLMMState._protocol_config_lock
            free = lock is not held and not lock.locked()
            idle = DanoCLMMState._protocol_config_read_started_at is None
            os._exit(0 if free and idle else 1)
        _, status = os.waitpid(pid, 0)
    finally:
        DanoCLMMState._protocol_config_read_started_at = None
        held.release()
    assert os.waitstatus_to_exitcode(status) == 0


def _config_utxo(
    tx_hash: str,
    *,
    with_nft: bool,
    swap_fee: int = 500_000,
) -> UTxO:
    multi_asset = MultiAsset.from_primitive(
        {
            bytes.fromhex(PROTOCOL_CONFIG_NFT_POLICY_MAINNET): {
                bytes.fromhex(PROTOCOL_CONFIG_NFT_NAME_MAINNET): 1,
            },
        },
    )
    amount = Value(2_000_000, multi_asset) if with_nft else Value(2_000_000)
    return UTxO(
        input=TransactionInput(TransactionId(bytes.fromhex(tx_hash)), 0),
        output=TransactionOutput(
            address=Address.decode(PROTOCOL_CONFIG_ADDRESS_MAINNET),
            amount=amount,
            datum=_ConfigDatum(PLATFORM_FEE_RATE, swap_fee),
        ),
    )


class _Context:
    """A chain context that cannot resolve UTxOs by out-ref."""


def _builder(*reference_inputs: UTxO | TransactionInput) -> TransactionBuilder:
    tb = TransactionBuilder(_Context())
    for ref in reference_inputs:
        tb.reference_inputs.add(ref)
    return tb


def test_find_protocol_config_picks_the_nft_holder() -> None:
    """The NFT holder is picked among several reference inputs."""
    holder = _config_utxo(MOVED_TX, with_nft=True)
    tb = _builder(
        _config_utxo("cd" * 32, with_nft=False),
        TransactionInput(TransactionId(bytes.fromhex("ef" * 32)), 1),
        holder,
        _config_utxo(PROTOCOL_CONFIG_OUT_REF_MAINNET[0], with_nft=False),
    )

    assert _find_protocol_config(tb) is holder


def test_find_protocol_config_none_without_the_nft() -> None:
    """No reference input holds the NFT: no config, even at the pinned out-ref."""
    tb = _builder(
        _config_utxo("cd" * 32, with_nft=False),
        _config_utxo(PROTOCOL_CONFIG_OUT_REF_MAINNET[0], with_nft=False),
    )

    assert _find_protocol_config(tb) is None


class _RecordingBuilder(TransactionBuilder):
    """Accepts the pool spend; records the withdraw-zero redeemer."""

    def add_script_input(self, *args: object, **kwargs: object) -> _RecordingBuilder:
        return self

    def add_withdrawal_script(
        self,
        script: object,
        redeemer: Redeemer | None = None,
    ) -> _RecordingBuilder:
        self.recorded_withdraw = redeemer
        return self


@dataclass
class _PoolTx:
    address: str


class _SwapBackend:
    def get_pool_in_tx(
        self,
        tx_hash: str,
        assets: list[str],
        addresses: list[str],
    ) -> list[_PoolTx]:
        return [_PoolTx(address=addresses[1])]


def _swap(
    monkeypatch: pytest.MonkeyPatch,
    *reference_inputs: UTxO | TransactionInput,
    amount_in: int = 1_000_000,
    y_in: bool = False,
) -> tuple[DanoCLMMState, _RecordingBuilder, TransactionOutput, PlutusData]:
    _use_backend(monkeypatch, _SwapBackend())
    monkeypatch.setattr(
        DanoCLMMState,
        "_reference_utxo",
        _config_utxo("12" * 32, with_nft=False),
    )
    pool = _pool("both_reserve")
    tb = _RecordingBuilder(_Context())
    for ref in reference_inputs:
        tb.reference_inputs.add(ref)
    d = pool._datum
    out, datum = pool.swap_utxo(
        address_source=Address.decode(PROTOCOL_CONFIG_ADDRESS_MAINNET),
        in_assets=Assets(root={(d.unit_y if y_in else d.unit_x): amount_in}),
        out_assets=Assets(root={(d.unit_x if y_in else d.unit_y): 1}),
        tx_builder=tb,
    )
    return pool, tb, out, datum


def test_swap_utxo_builds_against_a_moved_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A swap builds against the config at a new out-ref, using its swap fee."""
    moved = _config_utxo(MOVED_TX, with_nft=True, swap_fee=600_000)
    pool, tb, out, datum = _swap(
        monkeypatch,
        _config_utxo(PROTOCOL_CONFIG_OUT_REF_MAINNET[0], with_nft=False),
        moved,
    )

    assert datum.total_swap_fee == pool._datum.total_swap_fee + 600_000
    assert pool.platform_fee_rate == PLATFORM_FEE_RATE
    assert out.amount.coin == pool._gross_assets()["lovelace"] + 600_000
    withdraw = tb.recorded_withdraw.data
    assert isinstance(withdraw, DanoSwapRedeemer)
    assert withdraw.protocol_config_input == moved.input


def test_swap_utxo_without_the_config_names_the_nft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing config is reported by its NFT."""
    with pytest.raises(ValueError, match=PROTOCOL_CONFIG_NFT_UNIT_MAINNET):
        _swap(
            monkeypatch,
            _config_utxo(PROTOCOL_CONFIG_OUT_REF_MAINNET[0], with_nft=False),
        )


@pytest.mark.parametrize("y_in", [False, True])
def test_swap_utxo_refuses_an_input_below_the_minimum(
    monkeypatch: pytest.MonkeyPatch,
    y_in: bool,
) -> None:
    """An input below the side's minimum change is refused before any build."""
    pool = _pool()
    d = pool._datum
    minimum = d.min_y_change if y_in else d.min_x_change
    moved = _config_utxo(MOVED_TX, with_nft=True)

    with pytest.raises(InvalidPoolError, match="minimum input"):
        _swap(monkeypatch, moved, amount_in=minimum - 1, y_in=y_in)


@pytest.mark.parametrize("y_in", [False, True])
def test_swap_utxo_builds_at_the_minimum(
    monkeypatch: pytest.MonkeyPatch,
    y_in: bool,
) -> None:
    """An input exactly at the side's minimum change builds."""
    d = _pool()._datum
    minimum = d.min_y_change if y_in else d.min_x_change
    moved = _config_utxo(MOVED_TX, with_nft=True)

    _pool_after, tb, _out, _datum = _swap(
        monkeypatch,
        moved,
        amount_in=minimum,
        y_in=y_in,
    )

    assert isinstance(tb.recorded_withdraw.data, DanoSwapRedeemer)
