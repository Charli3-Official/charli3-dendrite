"""The first mainnet concentrated-liquidity vault, replayed transaction by transaction."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from pycardano.serialization import CBORTag

from charli3_dendrite.backend import set_backend
from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLCreate
from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLOperate
from charli3_dendrite.dexs.amm.sundae_v4 import PoolAction
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4BandedCLPool
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Deployment
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Vault
from charli3_dendrite.dexs.amm.sundae_v4 import module_config_hash
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import find_witness

from tests.test_sundae_v4_stableswap_resolution import _History

FIXTURE = json.loads(
    (Path(__file__).parent / "sundae_v4_cl_mainnet_scoops.json").read_text()
)
MODULE = bytes.fromhex(FIXTURE["module"])
A, B = FIXTURE["units"]["a"], FIXTURE["units"]["b"]
SCOOPS = FIXTURE["scoops"]
BY_REF = {f"{s['pool_out']['tx_hash']}#{s['pool_out']['tx_index']}": s for s in SCOOPS}
COMMITMENT = "08fb55a476161b634d0343ad631e3c3e6dcc0024737a15cd567a1edafc5cffcc"


@pytest.fixture(autouse=True)
def _mainnet() -> Iterator[None]:
    SundaeV4Vault.select_network("mainnet")
    SundaeV4Vault.clear_config_cache()
    try:
        yield
    finally:
        SundaeV4Vault.clear_config_cache()


def _deployment() -> SundaeV4Deployment:
    return SundaeV4Deployment.for_network("mainnet")


def _records(scoop: dict) -> list[dict]:
    return [
        {
            "tx_hash": scoop["tx_hash"],
            "purpose": "reward",
            "index": 0,
            "script_hash": FIXTURE["module"],
            "data_cbor": scoop["cl_redeemer"],
        },
    ]


def _vault(scoop: dict) -> SundaeV4Vault:
    utxo = scoop["pool_out"]
    set_backend(
        _History(
            {scoop["tx_hash"]: _records(scoop)},
            [],
            _deployment().pool_address.encode(),
        ),
    )
    return SundaeV4Vault.model_validate({**utxo, "block_time": 0, "block_index": 0})


def _pool(scoop: dict) -> SundaeV4BandedCLPool:
    (pool,) = _vault(scoop).pools()
    assert isinstance(pool, SundaeV4BandedCLPool)
    return pool


def test_the_manifest_knows_the_mainnet_cl_package() -> None:
    deployment = _deployment()
    assert deployment.banded_cl_hash == MODULE
    assert deployment.module_kind(MODULE) == "banded_cl"
    audited = deployment.validator("fee_split.withdraw.audited")
    assert deployment.module_kind(audited) == "fee_split"
    assert deployment.reference("concentrated_liquidity.withdraw") == (
        "461468832c5ae18b43d70d630c3d6413e2d8b67000e49f05bd77abfea791af96",
        0,
    )
    assert deployment.config_token("cl-pool").hex().startswith("00c72583")


def test_the_create_redeemer_round_trips_and_commits() -> None:
    create = BandedCLCreate.from_cbor(SCOOPS[0]["cl_redeemer"])
    assert create.to_cbor_hex() == SCOOPS[0]["cl_redeemer"]
    assert (create.pool_output_index, create.initial_band) == (0, 3)
    config = create.initial_state
    assert config.ext.to_cbor_hex() == "d87980"
    assert module_config_hash(config).hex() == COMMITMENT


@pytest.mark.parametrize("scoop", SCOOPS[1:], ids=lambda s: s["label"])
def test_every_operate_round_trips_and_names_the_spent_vault(scoop: dict) -> None:
    operate = BandedCLOperate.from_cbor(scoop["cl_redeemer"])
    assert operate.to_cbor_hex() == scoop["cl_redeemer"]
    (entry,) = operate.entries
    assert module_config_hash(operate.config_of(entry)).hex() == COMMITMENT
    spent = BY_REF[scoop["pool_in"]]
    oref = entry.pool_oref
    assert f"{oref.transaction_id.hex()}#{oref.output_index}" == scoop["pool_in"]
    pool = _pool(spent)
    witness = find_witness(pool.ladder, *pool._ab())
    assert (witness.counter, witness.band) == (entry.counter, entry.active_band)


@pytest.mark.parametrize("scoop", SCOOPS, ids=lambda s: s["label"])
def test_every_vault_resolves_its_config_and_is_one_pool(scoop: dict) -> None:
    pool = _pool(scoop)
    assert module_config_hash(pool.config).hex() == COMMITMENT
    assert pool.asset_a == A
    assert pool.asset_b == B


@pytest.mark.parametrize(
    "scoop", [s for s in SCOOPS if s["pool_redeemer"]], ids=lambda s: s["label"]
)
def test_every_vault_spend_re_encodes(scoop: dict) -> None:
    action = PoolAction.from_cbor(scoop["pool_redeemer"])
    for entry in action.transcript:
        assert entry.operation_data.to_cbor_hex() in scoop["pool_redeemer"]
    assert PoolAction.from_cbor(action.to_cbor_hex()) == action


def _transcript(scoop: dict) -> list[tuple[int, int, int, int]]:
    """Per step of the vault spend: A and B after, counter and band after."""
    action = PoolAction.from_cbor(scoop["pool_redeemer"])
    out = []
    for entry in action.transcript:
        state = entry.state_after
        a_after, b_after = (int(x[1]) for x in state.assets)
        data = entry.operation_data
        fields = data.data if hasattr(data, "data") else data
        if isinstance(fields, CBORTag):
            fields = fields.value
        counter_after, band_after = int(fields[0]), int(fields[1])
        out.append((a_after, b_after, counter_after, band_after))
    return out


@pytest.mark.parametrize(
    "scoop", [s for s in SCOOPS if s["kind"] == "swap"], ids=lambda s: s["label"]
)
def test_every_swap_is_quoted_step_for_step(scoop: dict) -> None:
    before = _pool(BY_REF[scoop["pool_in"]])
    a0, b0 = before._ab()
    steps = _transcript(scoop)
    a1, b1 = steps[-1][:2]
    a_is_input = a1 > a0
    unit_in, out_unit = (A, B) if a_is_input else (B, A)
    offer = (a1 - a0) if a_is_input else (b1 - b0)
    paid = (b0 - b1) if a_is_input else (a0 - a1)
    got, _ = before.get_amount_out(Assets(**{unit_in: offer}), out_unit)
    assert got.quantity() == paid
    quote = before.quote(unit_in, offer)
    a, b = a0, b0
    for step, (a_after, b_after, counter_after, band_after) in zip(
        quote.steps, steps, strict=True
    ):
        a, b = (
            (a + step.amount_in, b - step.amount_out)
            if a_is_input
            else (a - step.amount_out, b + step.amount_in)
        )
        assert (a, b) == (a_after, b_after)
        after = find_witness(before.ladder, a, b)
        assert (after.counter, after.band) == (counter_after, band_after)
    assert before.fillable_input(unit_in, offer) == offer


def test_the_live_vault_matches_the_api_band_state() -> None:
    live = _pool(SCOOPS[-1])
    witness = live.witness()
    assert (witness.counter, witness.band) == (60_139_362_879, 4)
    assert witness.state.liquidity == 7_517_420_359


def test_the_deposit_and_withdrawal_are_the_pinned_moves() -> None:
    deposit, withdraw = SCOOPS[1], SCOOPS[5]
    before = _pool(BY_REF[deposit["pool_in"]])
    after = _vault(deposit)
    pinned = before.pinned_deposit(
        Assets(
            **{
                A: after.reserves.root[A] - before.reserves.root[A],
                B: after.reserves.root[B] - before.reserves.root[B],
            }
        ),
    )
    assert pinned.lp_after == after.total_lp
    before = _pool(BY_REF[withdraw["pool_in"]])
    after = _vault(withdraw)
    lp = before.total_lp - after.total_lp
    pinned_w = before.pinned_withdraw(lp)
    assert pinned_w.payouts == [
        before.reserves.root[u] - after.reserves.root[u] for u in (A, B)
    ]
