"""SundaeV4BandedCLPool on the mainnet concentrated-liquidity vault and synthetic vaults."""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from itertools import accumulate

import pytest
from pycardano import IndefiniteList
from pycardano import RawPlutusData
from pycardano.serialization import CBORTag

from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dexs.amm.multi_asset import AbstractMultiAssetPoolState
from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLConfig
from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLCreate
from charli3_dendrite.dexs.amm.sundae_v4 import BandSpec
from charli3_dendrite.dexs.amm.sundae_v4 import Rational
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4BandedCLPool
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Deployment
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Vault
from charli3_dendrite.dexs.amm.sundae_v4 import banded_cl_ladder
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import marginal_price
from charli3_dendrite.dexs.core.errors import InvalidPoolError

from tests.sundae_v4_vault_factory import build_banded_cl_vault_utxo
from tests.test_sundae_v4_banded_cl_math import A_BOTH
from tests.test_sundae_v4_banded_cl_math import EDGE_STATE
from tests.test_sundae_v4_banded_cl_math import LIVE
from tests.test_sundae_v4_banded_cl_math import (
    assert_fillable_input_is_the_largest_fill,
)
from tests.test_sundae_v4_cl_mainnet import SCOOPS
from tests.test_sundae_v4_cl_mainnet import A as JIMMIES
from tests.test_sundae_v4_cl_mainnet import B as SPRINKLES
from tests.test_sundae_v4_cl_mainnet import _pool as _scoop_pool

LEDGER_MAX = 2**64 - 1
LIVE_TOTAL_LP = 60_129_340_357


@pytest.fixture(autouse=True)
def _mainnet() -> Iterator[None]:
    SundaeV4Vault.select_network("mainnet")
    SundaeV4Vault.clear_config_cache()
    try:
        yield
    finally:
        SundaeV4Vault.clear_config_cache()


def _live_config() -> BandedCLConfig:
    return BandedCLCreate.from_cbor(SCOOPS[0]["cl_redeemer"]).initial_state


def _shape(config: BandedCLConfig) -> dict:
    bands = list(config.bands)
    return {
        "starts": [(b.start.num, b.start.den) for b in bands],
        "closing": (config.closing.num, config.closing.den),
        "weights": [b.weight for b in bands],
        "curves": [b.curve for b in bands],
        "fee_buy": [(b.fee_buy.num, b.fee_buy.den) for b in bands],
        "fee_sell": [(b.fee_sell.num, b.fee_sell.den) for b in bands],
    }


def _synthetic(
    reserves: tuple[int, int],
    shape: dict,
    **kwargs: object,
) -> SundaeV4BandedCLPool:
    values, config = build_banded_cl_vault_utxo(
        [(JIMMIES, reserves[0]), (SPRINKLES, reserves[1])],
        total_lp=kwargs.pop("total_lp", LIVE_TOTAL_LP),  # type: ignore[arg-type]
        **shape,
        **kwargs,  # type: ignore[arg-type]
    )
    vault = SundaeV4Vault.model_validate(values)
    vault.supply_module_config(_deployment().banded_cl_hash, config)
    (pool,) = vault.pools()
    assert isinstance(pool, SundaeV4BandedCLPool)
    return pool


def _deployment() -> SundaeV4Deployment:
    return SundaeV4Deployment.for_network("mainnet")


def _pool(reserves: tuple[int, int] = LIVE) -> SundaeV4BandedCLPool:
    return _synthetic(reserves, _shape(_live_config()))


def _out(pool: SundaeV4BandedCLPool, unit_in: str, dx: int) -> int:
    unit_out = pool.asset_b if unit_in == pool.asset_a else pool.asset_a
    return pool.get_amount_out(Assets(**{unit_in: dx}), unit_out)[0].quantity()


def test_the_synthetic_vault_commits_to_the_live_ladder() -> None:
    assert _pool().config.to_cbor_hex() == _live_config().to_cbor_hex()


def test_the_vault_is_one_banded_cl_pool() -> None:
    pool = _scoop_pool(SCOOPS[-1])
    assert isinstance(pool, AbstractMultiAssetPoolState)
    assert pool.tag == 100
    assert pool.pool_id == f"{pool.vault.pool_id}:100"
    assert pool.units() == [JIMMIES, SPRINKLES]
    assert pool.dex() == "SundaeSwapV4"
    assert pool.stake_address == _deployment().order_address
    assert pool.swap_forward is True
    assert (pool.ladder.n, pool.ladder.weight_total) == (8, 8)


def test_the_witness_is_derived_from_the_reserves() -> None:
    pool = _pool()
    witness = pool.witness()
    assert witness is not None
    assert (witness.counter, witness.band) == (60_139_362_879, 4)
    assert pool.active_band == 4
    assert pool.witness() is witness


QUOTES = [
    (100, True, 99, (4,)),
    (1_000, True, 1_006, (4,)),
    (10_000, True, 10_065, (4,)),
    (1_000_000, True, 1_006_447, (4,)),
    (10_000_000, True, 10_052_423, (4,)),
    (100_000_000, True, 99_333_603, (4, 3)),
    (1_000, False, 987, (4,)),
    (1_000_000, False, 987_378, (4,)),
    (10_000_000, False, 9_862_075, (4,)),
    (100_000_000, False, 97_463_840, (4, 5)),
]


@pytest.mark.parametrize(("dx", "a_in", "want", "bands"), QUOTES)
def test_get_amount_out(dx: int, a_in: bool, want: int, bands: tuple[int, ...]) -> None:
    pool = _pool()
    unit_in, unit_out = (JIMMIES, SPRINKLES) if a_in else (SPRINKLES, JIMMIES)
    out, impact = pool.get_amount_out(Assets(**{unit_in: dx}), unit_out)
    assert (out.unit(), out.quantity()) == (unit_out, want)
    assert -0.05 < impact < 0.05
    assert pool.quote(unit_in, dx).bands == bands
    assert pool.reserves.root == {JIMMIES: LIVE[0], SPRINKLES: LIVE[1]}


@pytest.mark.parametrize(
    ("want", "needed"),
    [(1, 2), (99, 100), (1_000, 994), (1_000_000, 993_593)],
)
def test_get_amount_in_is_the_least_offer_reaching_the_output(
    want: int,
    needed: int,
) -> None:
    pool = _pool()
    got, _ = pool.get_amount_in(Assets(**{SPRINKLES: want}), JIMMIES)
    assert got.quantity() == needed


@pytest.mark.parametrize(("dx", "a_in", "want", "_bands"), QUOTES)
def test_get_amount_in_reaches_the_quoted_output(
    dx: int,
    a_in: bool,
    want: int,
    _bands: tuple[int, ...],
) -> None:
    pool = _pool()
    unit_in, unit_out = (JIMMIES, SPRINKLES) if a_in else (SPRINKLES, JIMMIES)
    needed, _ = pool.get_amount_in(Assets(**{unit_out: want}), unit_in)
    assert needed.quantity() <= dx
    assert _out(pool, unit_in, needed.quantity()) >= want
    assert _out(pool, unit_in, needed.quantity() - 1) < want


@pytest.mark.parametrize(
    ("unit_in", "cap_in", "cap_out"),
    [(JIMMIES, 432_827_908, LIVE[1]), (SPRINKLES, 340_860_312, LIVE[0])],
)
def test_the_largest_offer_that_fills(unit_in: str, cap_in: int, cap_out: int) -> None:
    pool = _pool()
    unit_out = SPRINKLES if unit_in == JIMMIES else JIMMIES
    assert pool.max_output(unit_out) == cap_out + 1
    drain = pool.quote(unit_in, LEDGER_MAX)
    assert (drain.spent, drain.amount_out) == (cap_in, cap_out)
    for amount in (cap_in, cap_in + 1, 10 * cap_in, LEDGER_MAX):
        assert pool.fillable_input(unit_in, amount) == cap_in
    assert _out(pool, unit_in, cap_in) == cap_out
    assert _out(pool, unit_in, cap_in + 1) == 0
    assert _out(pool, unit_in, LEDGER_MAX) == 0
    with pytest.raises(InvalidPoolError, match="no amount"):
        pool.get_amount_in(Assets(**{unit_out: cap_out + 1}), unit_in)
    whole = pool.get_amount_in(Assets(**{unit_out: cap_out}), unit_in)[0]
    assert _out(pool, unit_in, whole.quantity()) == cap_out


def _even_shape(n: int, curves: list[int] | None = None) -> dict:
    den = 1_000_000
    return {
        "starts": [(den + 10_000 * i, den) for i in range(n)],
        "closing": (den + 10_000 * n, den),
        "curves": curves,
    }


def test_a_pool_on_a_band_edge_fills_only_from_its_start_band() -> None:
    pool = _synthetic(EDGE_STATE, _even_shape(8))
    assert pool.edge_state
    assert pool.quote(SPRINKLES, 3_750).bands == ()
    assert _out(pool, SPRINKLES, 3_750) == 0
    assert pool.max_output(JIMMIES) == 1
    assert pool.quote(JIMMIES, 5_618).bands == (2,)
    assert _out(pool, JIMMIES, 5_618) == 5_941
    ladder = pool.ladder
    sell, buy = pool.witness(True), pool.witness(False)
    assert (sell.band, buy.band) == (2, 3)
    assert pool.price(JIMMIES, SPRINKLES) == marginal_price(sell, ladder.bands[2], True)
    assert pool.price(SPRINKLES, JIMMIES) == marginal_price(buy, ladder.bands[3], False)


def test_price_on_an_arc_and_bin_edge() -> None:
    shape = {"starts": [(10, 10), (11, 10)], "closing": (12, 10), "curves": [0, 1]}
    pool = _synthetic((37_878_788, 50_000_000), shape, total_lp=10**9)
    assert pool.price(JIMMIES, SPRINKLES) == (60_500_000_000, 50_000_000_000)
    assert pool.price(SPRINKLES, JIMMIES) == (100, 132)
    assert [(w.counter, w.band) for w in pool.tight_witnesses()] == [
        (1_000_000_001, 0),
        (999_999_999, 1),
    ]
    assert pool.quote(SPRINKLES, 1_320).bands == ()
    assert _out(pool, SPRINKLES, 1_320) == 0
    assert pool.quote(JIMMIES, 1_320).bands == (0,)
    assert _out(pool, JIMMIES, 1_320) == 1_592


def test_apply_swap_moves_the_reserves_and_the_witness_follows() -> None:
    pool = _pool()
    quote = pool.quote(SPRINKLES, 100_000_000)
    assert quote.bands == (4, 5)
    pool.apply_swap(
        Assets(**{SPRINKLES: 100_000_000}),
        Assets(**{JIMMIES: quote.amount_out}),
    )
    moved = (pool.reserves.root[JIMMIES], pool.reserves.root[SPRINKLES])
    assert moved == quote.reserves_after
    assert pool.active_band == 5
    assert pool.vault.reserves.root[JIMMIES] == LIVE[0]
    fresh = _pool(quote.reserves_after)
    assert fresh.witness() == pool.witness()
    offer = Assets(**{JIMMIES: 50_000})
    assert fresh.get_amount_out(offer, SPRINKLES) == pool.get_amount_out(
        offer, SPRINKLES
    )


def test_price_is_the_active_band_margin_in_both_directions() -> None:
    pool = _pool()
    p_in, p_out = pool.price(JIMMIES, SPRINKLES)
    assert pool.price(SPRINKLES, JIMMIES) == (p_out, p_in)
    assert 1.0 < p_in / p_out < 1.03
    assert _out(pool, JIMMIES, 100) <= 100 * p_in // p_out
    with pytest.raises(ValueError, match="two reserves"):
        pool.price(JIMMIES, JIMMIES)
    with pytest.raises(ValueError, match="not a reserve"):
        pool.price("lovelace", JIMMIES)


def test_a_zero_offer_quotes_zero() -> None:
    pool = _pool()
    out, impact = pool.get_amount_out(Assets(**{JIMMIES: 0}), SPRINKLES)
    assert (out.quantity(), impact) == (0, 0.0)
    assert pool.quote(JIMMIES, 0).bands == ()


@pytest.mark.parametrize(
    ("asset", "out_unit", "message"),
    [
        ({"lovelace": 1}, SPRINKLES, "not a reserve distinct"),
        ({SPRINKLES: 1}, SPRINKLES, "not a reserve distinct"),
        ({JIMMIES: 1, SPRINKLES: 1}, SPRINKLES, "exactly one offered asset"),
        ({JIMMIES: -1}, SPRINKLES, "negative"),
        ({JIMMIES: 1}, "lovelace", "not a reserve of this pool"),
    ],
)
def test_bad_offers_are_rejected(asset: dict, out_unit: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _pool().get_amount_out(Assets(**asset), out_unit)


def test_liquidity_moves_scale_the_lp_supply() -> None:
    pool = _pool()
    deposit = pool.pinned_deposit(Assets(**{JIMMIES: 1_000_000, SPRINKLES: 1_300_000}))
    assert deposit.lp_after == LIVE_TOTAL_LP + deposit.lp_minted
    withdraw = pool.pinned_withdraw(50_000)
    assert (withdraw.lp_after, withdraw.lp_burned) == (LIVE_TOTAL_LP - 50_000, 50_000)
    with pytest.raises(ValueError, match="every pool asset"):
        pool.pinned_deposit(Assets(**{JIMMIES: 100_000}))


def test_a_three_reserve_vault_cannot_bind_the_module() -> None:
    values, config = build_banded_cl_vault_utxo(
        [(JIMMIES, 10**6), (SPRINKLES, 10**6), ("lovelace", 10**6)],
        total_lp=10**6,
        **_shape(_live_config()),
    )
    vault = SundaeV4Vault.model_validate(values)
    vault.supply_module_config(_deployment().banded_cl_hash, config)
    with pytest.raises(InvalidPoolError, match="prices two"):
        vault.pools()


def _variant(config: BandedCLConfig, **fields: object) -> BandedCLConfig:
    return BandedCLConfig(
        bands=fields.get("bands", config.bands),  # type: ignore[arg-type]
        index=fields.get("index", config.index),  # type: ignore[arg-type]
        closing=config.closing,
        weight_total=config.weight_total,
        ext=fields.get("ext", config.ext),  # type: ignore[arg-type]
    )


def test_a_config_whose_index_is_not_its_bands_index_is_invalid() -> None:
    pool = _pool()
    index = [list(e) for e in pool.config.index]
    index[0][0] += 1
    bad = _variant(
        pool.config, index=IndefiniteList([IndefiniteList(e) for e in index])
    )
    with pytest.raises(InvalidPoolError, match="index"):
        SundaeV4BandedCLPool.from_vault(pool.vault, 100, bad)


def test_a_config_whose_ext_is_not_void_is_invalid() -> None:
    pool = _pool()
    bad = _variant(pool.config, ext=RawPlutusData(CBORTag(122, [])))
    with pytest.raises(InvalidPoolError, match="ext"):
        SundaeV4BandedCLPool.from_vault(pool.vault, 100, bad)


def test_a_ladder_rational_above_two_to_the_64_is_invalid() -> None:
    pool = _pool()
    bands = list(pool.config.bands)
    first = bands[0]
    scale = 2**60
    bands[0] = BandSpec(
        start=first.start,
        weight=first.weight,
        curve=first.curve,
        fee_buy=Rational(num=3 * scale, den=1000 * scale),
        fee_sell=first.fee_sell,
    )
    ladder = banded_cl_ladder(bands, pool.config.closing, pool.config.weight_total)
    bad = _variant(
        pool.config,
        bands=IndefiniteList(bands),
        index=IndefiniteList([IndefiniteList(list(e)) for e in ladder.index]),
    )
    with pytest.raises(InvalidPoolError, match="2\\*\\*64"):
        SundaeV4BandedCLPool.from_vault(pool.vault, 100, bad)


def test_an_unpriceable_state_quotes_zero() -> None:
    pool = _pool((0, 0))
    assert pool.witness() is None
    assert pool.active_band is None
    assert pool.price(JIMMIES, SPRINKLES) == (0, 1)
    out, impact = pool.get_amount_out(Assets(**{JIMMIES: 1_000}), SPRINKLES)
    assert (out.quantity(), impact) == (0, 0.0)


def test_public_export() -> None:
    import charli3_dendrite

    assert charli3_dendrite.SundaeV4BandedCLPool is SundaeV4BandedCLPool


def test_fillable_input_is_zero_when_no_offer_fills() -> None:
    pool = _pool()
    assert pool.fillable_input(JIMMIES, 0) == 0
    assert pool.fillable_input(JIMMIES, -5) == 0
    assert _out(pool, JIMMIES, 1) == 0
    assert pool.fillable_input(JIMMIES, 1) == 0
    assert pool.fillable_input(JIMMIES, 2) == 2
    assert pool.fillable_input(SPRINKLES, 2) == 0
    assert pool.fillable_input(SPRINKLES, 3) == 3
    assert _pool((0, 0)).fillable_input(JIMMIES, 1_000) == 0
    drained = _pool(pool.quote(JIMMIES, LEDGER_MAX).reserves_after)
    assert drained.reserves.root[SPRINKLES] == 0
    assert drained.fillable_input(JIMMIES, 10**6) == 0
    assert drained.fillable_input(SPRINKLES, 10**6) == 10**6
    with pytest.raises(ValueError, match="not a reserve"):
        pool.fillable_input("lovelace", 1_000)


@pytest.mark.parametrize("scoop", SCOOPS, ids=lambda s: s["label"])
def test_fillable_input_is_the_largest_offer_that_fills_on_every_mainnet_state(
    scoop: dict,
) -> None:
    pool = _scoop_pool(scoop)
    for unit_in in pool.units():
        drain = pool.quote(unit_in, LEDGER_MAX)
        checked, _ = assert_fillable_input_is_the_largest_fill(
            partial(pool.fillable_input, unit_in),
            partial(_out, pool, unit_in),
            drain.spent,
            list(accumulate(step.amount_in for step in drain.steps)),
            16,
        )
        assert checked > 32


@pytest.mark.parametrize("scoop", SCOOPS, ids=lambda s: s["label"])
def test_get_amount_in_names_an_offer_that_fills(scoop: dict) -> None:
    pool = _scoop_pool(scoop)
    for unit_in in pool.units():
        unit_out = pool.asset_b if unit_in == pool.asset_a else pool.asset_a
        top = pool.max_output(unit_out) - 1
        edges = accumulate(
            step.amount_out for step in pool.quote(unit_in, LEDGER_MAX).steps
        )
        wanted = sorted(
            {
                want
                for point in (0, *edges, top)
                for want in range(point - 4, point + 5)
                if 1 <= want <= top
            },
        )
        for want in wanted:
            needed = pool.get_amount_in(Assets(**{unit_out: want}), unit_in)[0]
            assert _out(pool, unit_in, needed.quantity()) >= want


@pytest.mark.parametrize("scoop", SCOOPS, ids=lambda s: s["label"])
def test_only_the_launch_state_sits_on_a_band_edge(scoop: dict) -> None:
    pool = _scoop_pool(scoop)
    witnesses = pool.tight_witnesses()
    assert witnesses[0] == pool.witness()
    edge = scoop["label"] == "R0"
    assert pool.edge_state is edge
    assert len(witnesses) == (2 if edge else 1)
    for unit_in in pool.units():
        assert pool.quote(unit_in, 1_000).edge_state is edge
        assert pool.quote(unit_in, LEDGER_MAX).edge_state is edge


def test_a_pool_on_a_band_edge_quotes_the_least_start() -> None:
    pool = _pool(A_BOTH)
    assert pool.edge_state
    witnesses = pool.tight_witnesses()
    assert len(witnesses) == 2
    assert pool.tight_witnesses() is witnesses
    assert pool.quote(JIMMIES, 10_000_000).edge_state
    assert _out(pool, JIMMIES, 10_000_000) == 9_960_067
    assert pool.max_output(SPRINKLES) == 500_000_000
    needed = pool.get_amount_in(Assets(**{SPRINKLES: 9_960_067}), JIMMIES)[0]
    assert pool.quote(JIMMIES, needed.quantity()).spent == needed.quantity()
    assert _out(pool, JIMMIES, needed.quantity()) >= 9_960_067
    assert pool.fillable_input(SPRINKLES, 10**6) == 0
    assert pool.max_output(JIMMIES) == 1
    with pytest.raises(InvalidPoolError, match="no amount"):
        pool.get_amount_in(Assets(**{JIMMIES: 1}), SPRINKLES)


def test_an_edge_get_amount_in_reaches_but_may_exceed_the_least_offer() -> None:
    pool = _pool(A_BOTH)
    for want, needed, least in (
        (249_903_557, 257_083_244, 257_083_242),
        (374_902_768, 390_684_680, 390_684_678),
    ):
        got = pool.get_amount_in(Assets(**{SPRINKLES: want}), JIMMIES)[0]
        assert got.quantity() == needed
        assert _out(pool, JIMMIES, needed) >= want
        assert _out(pool, JIMMIES, least) >= want
        assert _out(pool, JIMMIES, needed - 1) < want


def test_an_unpriceable_pool_is_not_on_an_edge() -> None:
    pool = _pool((0, 0))
    assert pool.tight_witnesses() == ()
    assert not pool.edge_state
