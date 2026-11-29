"""Banded CL ladder math: fixed vectors, the mainnet ladder and random ladders."""

from __future__ import annotations

import random
from collections.abc import Callable
from itertools import accumulate
from itertools import product

import pytest

from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLCreate
from charli3_dendrite.dexs.amm.sundae_v4 import banded_cl_ladder
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import CURVE_CONSTANT_SUM
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import Ladder
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import achievable
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import band_output
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import banded_quote
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import fillable_input
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import find_witness
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import is_witness
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import marginal_price
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import BandedQuote
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import Witness
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import _plan
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import tight_witnesses

from tests.sundae_v4_bcl_ladders import edge_cases
from tests.sundae_v4_bcl_ladders import random_cases
from tests.test_sundae_v4_cl_mainnet import SCOOPS

LEDGER_MAX = 2**64 - 1
LIVE = (322_106_565, 411_908_790)


def mainnet_ladder() -> Ladder:
    config = BandedCLCreate.from_cbor(SCOOPS[0]["cl_redeemer"]).initial_state
    return banded_cl_ladder(list(config.bands), config.closing, config.weight_total)


def even_ladder(n: int, curves: list[int] | None = None) -> Ladder:
    """``n`` weight-1 bands with sqrt edges 1.00, 1.01, ... at denominator 1e6."""
    den = 1_000_000
    return Ladder.from_shape(
        starts=[(den + 10_000 * i, den) for i in range(n)],
        closing=(den + 10_000 * n, den),
        weights=[1] * n,
        curves=curves or [0] * n,
        fees_buy=[(3, 1000)] * n,
        fees_sell=[(3, 1000)] * n,
        weight_total=n,
    )


def one_bin() -> Ladder:
    """A single constant-sum bin at sqrt edges 2..3, fee 3/1000."""
    return Ladder.from_shape(
        starts=[(2, 1)],
        closing=(3, 1),
        weights=[1],
        curves=[CURVE_CONSTANT_SUM],
        fees_buy=[(3, 1000)],
        fees_sell=[(3, 1000)],
        weight_total=1,
    )


def _fills(ladder: Ladder, state: tuple[int, int], a_is_input: bool, dx: int) -> int:
    quote = banded_quote(ladder, *state, dx, a_is_input)
    return quote.amount_out if quote.spent == dx else 0


def _after(ladder: Ladder, state: tuple[int, int], a_is_input: bool, dx: int) -> tuple:
    quote = banded_quote(ladder, *state, dx, a_is_input)
    witness = find_witness(ladder, *quote.reserves_after)
    assert witness is not None
    return (witness.counter, witness.band)


def test_a_quote_inside_one_band() -> None:
    ladder = even_ladder(4)
    state = (4_689_396, 5_025_000)
    witness = find_witness(ladder, *state)
    assert witness is not None
    assert (witness.counter, witness.band) == (999_999_799, 2)
    quote = banded_quote(ladder, *state, 5_000, False)
    assert (quote.amount_out, quote.spent, quote.bands) == (4_790, 5_000, (2,))
    assert _after(ladder, state, False, 5_000) == (1_000_001_399, 2)


BIN_STATE = (41_666_666, 750_000_004)


def test_find_witness_in_one_bin() -> None:
    witness = find_witness(one_bin(), *BIN_STATE)
    assert witness is not None
    assert (witness.counter, witness.band) == (1_000_000_000, 0)
    assert (witness.state.a_sat, witness.state.b_sat) == (166_666_667, 10**9)


@pytest.mark.parametrize(
    ("dx", "a_is_input", "out", "counter_after"),
    [
        (333, True, 1_992, 1_000_000_006),
        (1_000_000, False, 166_166, 1_000_003_004),
        (1_000_000, True, 5_982_000, 1_000_018_000),
    ],
)
def test_a_constant_sum_bin_quote(
    dx: int,
    a_is_input: bool,
    out: int,
    counter_after: int,
) -> None:
    assert _fills(one_bin(), BIN_STATE, a_is_input, dx) == out
    assert _after(one_bin(), BIN_STATE, a_is_input, dx) == (counter_after, 0)


@pytest.mark.parametrize(
    ("dx", "out"),
    [(1, 0), (2, 6), (3, 12), (166, 990), (167, 996), (168, 1_002)],
)
def test_the_fee_rounds_up_on_each_step(dx: int, out: int) -> None:
    ladder = one_bin()
    witness = find_witness(ladder, *BIN_STATE)
    assert witness is not None
    assert band_output(witness, ladder.bands[0], True, dx) == out
    assert _fills(ladder, BIN_STATE, True, dx) == out


def test_band_output_is_subadditive() -> None:
    rng = random.Random(7)
    for _ in range(500):
        fee = (rng.randint(1, 999), rng.choice([1000, 997, 10_000]))
        # A bin at price 1: a step pays its input less the fee.
        ladder = Ladder.from_shape(
            starts=[(1, 2)],
            closing=(2, 1),
            weights=[1],
            curves=[CURVE_CONSTANT_SUM],
            fees_buy=[fee],
            fees_sell=[fee],
            weight_total=1,
        )
        state = ladder.at(10**9, 0)
        ra = state.a_sat // 2
        rb = -(-(state.liquidity * ladder.bands[0].d - 2 * ra) // 2)
        witness = find_witness(ladder, ra + state.ca, rb + state.cb)
        assert witness is not None
        band = ladder.bands[0]
        dx = rng.randint(2, 10**6)
        cuts = sorted(rng.sample(range(1, dx), min(rng.randint(1, 5), dx - 1)))
        parts = [hi - lo for lo, hi in zip([0, *cuts], [*cuts, dx])]
        whole = band_output(witness, band, True, dx)
        assert sum(band_output(witness, band, True, p) for p in parts) <= whole
        assert whole <= dx - 1


EDGE_STATE = (5_618_482, 3_750_000)


def test_find_witness_on_a_band_edge() -> None:
    ladder = even_ladder(8)
    assert is_witness(ladder, *EDGE_STATE, 999_999_900, 2)
    assert is_witness(ladder, *EDGE_STATE, 999_999_786, 3)
    witness = find_witness(ladder, *EDGE_STATE)
    assert witness is not None
    assert (witness.counter, witness.band) == (999_999_900, 2)


def test_an_edge_lists_a_witness_in_each_band() -> None:
    ladder = even_ladder(8)
    found = tight_witnesses(ladder, *EDGE_STATE)
    assert [(w.counter, w.band) for w in found] == [(999_999_900, 2), (999_999_786, 3)]
    assert found[0] == find_witness(ladder, *EDGE_STATE)
    assert banded_quote(ladder, *EDGE_STATE, 5_618, True).edge_state
    assert banded_quote(ladder, *EDGE_STATE, LEDGER_MAX, False).edge_state
    assert not banded_quote(ladder, *EDGE_STATE, 0, True).edge_state


def test_a_trade_from_an_edge_fills_from_the_start_band() -> None:
    ladder = even_ladder(8)
    quote = banded_quote(ladder, *EDGE_STATE, 5_618, True)
    assert (quote.amount_out, quote.spent, quote.bands) == (5_941, 5_618, (2,))
    assert _after(ladder, EDGE_STATE, True, 5_618) == (1_000_001_759, 2)


def test_an_edge_whose_start_band_holds_none_of_the_output_does_not_fill() -> None:
    ladder = even_ladder(8)
    quote = banded_quote(ladder, *EDGE_STATE, 3_750, False)
    assert (quote.amount_out, quote.spent, quote.bands) == (0, 0, ())
    assert _fills(ladder, EDGE_STATE, False, 3_750) == 0
    drain = banded_quote(ladder, *EDGE_STATE, LEDGER_MAX, False)
    assert (drain.spent, drain.amount_out, drain.bands) == (0, 0, ())


def test_find_witness_on_a_mixed_ladder() -> None:
    ladder = Ladder.from_shape(
        starts=[(1, 1), (2, 1), (3, 1)],
        closing=(4, 1),
        weights=[1, 1, 1],
        curves=[0, CURVE_CONSTANT_SUM, 0],
        fees_buy=[(3, 1000)] * 3,
        fees_sell=[(3, 1000)] * 3,
        weight_total=3,
    )
    witness = find_witness(ladder, 41_666_666, 583_333_339)
    assert witness is not None
    assert (witness.counter, witness.band) == (1_000_000_001, 1)
    state = witness.state
    assert (state.ca, state.cb, state.liquidity) == (
        27_777_778,
        333_333_334,
        333_333_333,
    )


def test_the_live_mainnet_witness_is_tight() -> None:
    ladder = mainnet_ladder()
    witness = find_witness(ladder, *LIVE)
    assert witness is not None
    assert (witness.counter, witness.band) == (60_139_362_879, 4)
    assert witness.state.liquidity == 7_517_420_359
    assert not achievable(ladder, *LIVE, witness.counter + 1, 4)
    assert not is_witness(ladder, *LIVE, witness.counter - 1, 4)


@pytest.mark.parametrize(
    ("a_is_input", "spent", "out", "bands"),
    [
        (True, 432_827_908, 411_908_790, (4, 3, 2, 1, 0)),
        (False, 340_860_312, 322_106_565, (4, 5, 6, 7)),
    ],
)
def test_a_ledger_max_offer_fills_the_largest_offer_that_fills(
    a_is_input: bool,
    spent: int,
    out: int,
    bands: tuple[int, ...],
) -> None:
    ladder = mainnet_ladder()
    drain = banded_quote(ladder, *LIVE, LEDGER_MAX, a_is_input)
    assert (drain.spent, drain.amount_out, drain.bands) == (spent, out, bands)
    assert _fills(ladder, LIVE, a_is_input, spent) == out
    assert _fills(ladder, LIVE, a_is_input, spent + 1) == 0
    assert fillable_input(ladder, *LIVE, a_is_input, LEDGER_MAX) == spent


@pytest.mark.parametrize(
    ("dx", "a_is_input", "out", "bands"),
    [
        (100, True, 99, (4,)),
        (1_000, True, 1_006, (4,)),
        (1_000_000, True, 1_006_447, (4,)),
        (100_000_000, True, 99_333_603, (4, 3)),
        (100, False, 98, (4,)),
        (1_000, False, 987, (4,)),
        (1_000_000, False, 987_378, (4,)),
        (100_000_000, False, 97_463_840, (4, 5)),
    ],
)
def test_mainnet_quotes(
    dx: int,
    a_is_input: bool,
    out: int,
    bands: tuple[int, ...],
) -> None:
    quote = banded_quote(mainnet_ladder(), *LIVE, dx, a_is_input)
    assert (quote.amount_out, quote.spent, quote.bands) == (out, dx, bands)


@pytest.mark.parametrize(
    ("a_is_input", "cut", "outs"),
    [
        (True, 35_973_757, [36_037_771, 36_037_772, 0, 0, 36_037_773]),
        (False, 58_104_297, [56_941_824, 56_941_825, 0, 0, 56_941_826]),
    ],
)
def test_a_remainder_too_small_for_the_next_band_does_not_fill(
    a_is_input: bool,
    cut: int,
    outs: list[int],
) -> None:
    ladder = mainnet_ladder()
    got = [_fills(ladder, LIVE, a_is_input, dx) for dx in range(cut - 1, cut + 4)]
    assert got == outs
    assert fillable_input(ladder, *LIVE, a_is_input, cut + 2) == cut
    assert fillable_input(ladder, *LIVE, a_is_input, cut + 3) == cut + 3


def test_marginal_price_sits_inside_the_active_band() -> None:
    ladder = mainnet_ladder()
    witness = find_witness(ladder, *LIVE)
    assert witness is not None
    band = ladder.bands[witness.band]
    p_in, p_out = marginal_price(witness, band, True)
    (p0, q0), (p1, q1) = band.lo, band.hi
    assert p0 * p0 * p_out <= p_in * q0 * q0
    assert p_in * q1 * q1 <= p1 * p1 * p_out
    assert marginal_price(witness, band, False) == (p_out, p_in)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"starts": [], "weights": [], "curves": [], "fees": []}, "empty ladder"),
        ({"starts": [(1, 1), (1, 1)]}, "not increasing"),
        ({"starts": [(0, 1), (2, 1)]}, "not positive"),
        ({"weights": [0, 1]}, "below one"),
        ({"curves": [2, 0]}, "unknown curve"),
        ({"fees": [(1, 1), (0, 1)]}, "not in [0, 1)"),
        ({"weight_total": 3}, "weights' sum"),
    ],
)
def test_malformed_shapes_are_rejected(kwargs: dict, message: str) -> None:
    starts = kwargs.get("starts", [(1, 1), (2, 1)])
    n = len(starts)
    weights = kwargs.get("weights", [1] * n)
    fees = kwargs.get("fees", [(3, 1000)] * n)
    with pytest.raises(
        ValueError, match=message.replace("[", r"\[").replace(")", r"\)")
    ):
        Ladder.from_shape(
            starts=starts,
            closing=(3, 1),
            weights=weights,
            curves=kwargs.get("curves", [0] * n),
            fees_buy=fees,
            fees_sell=fees,
            weight_total=kwargs.get("weight_total", sum(weights)),
        )


DROP_LADDER = {
    "starts": [
        (4, 10),
        (6, 10),
        (7, 10),
        (9, 10),
        (10, 10),
        (11, 10),
        (12, 10),
        (14, 10),
    ],
    "closing": (16, 10),
    "weights": [1, 1, 3, 1, 1, 7, 2, 199],
    "curves": [0] * 8,
    "fees_buy": [
        (7, 997),
        (1, 100),
        (0, 1),
        (7, 997),
        (0, 1),
        (1, 100),
        (3, 1000),
        (5, 10000),
    ],
    "fees_sell": [
        (1, 10),
        (25, 10000),
        (1, 10),
        (1, 10),
        (1, 10),
        (25, 10000),
        (11, 1009),
        (0, 1),
    ],
    "weight_total": 215,
}
DROP_STATE = (428_916_515, 11_327_381)


def test_a_walk_continues_where_the_next_band_has_a_lower_counter() -> None:
    ladder = Ladder.from_shape(**DROP_LADDER)
    quote = banded_quote(ladder, *DROP_STATE, 386_024_863, False)
    assert quote.spent == 386_024_863
    assert quote.amount_out == 202_183_112
    assert [(s.witness.band, s.witness.counter) for s in quote.steps] == [
        (2, 4_777_717_382),
        (3, 4_777_717_377),
        (4, 4_777_889_394),
        (5, 4_777_889_407),
        (6, 4_779_104_636),
        (7, 4_779_257_448),
    ]


CS_BIN = {
    "starts": [(471, 1000)],
    "closing": (1459, 1000),
    "weights": [100],
    "curves": [CURVE_CONSTANT_SUM],
    "fees_buy": [(1, 100)],
    "fees_sell": [(0, 1)],
    "weight_total": 100,
}
CS_BIN_STATE = (842_063, 244_667)


def test_the_last_unit_of_a_bin_is_not_deliverable() -> None:
    ladder = Ladder.from_shape(**CS_BIN)
    drain = banded_quote(ladder, *CS_BIN_STATE, LEDGER_MAX, True)
    assert (drain.spent, drain.amount_out) == (356_040, 244_666)
    assert _fills(ladder, CS_BIN_STATE, True, 367_000) == 0


SLIVER_LADDER = {
    "starts": [
        (69079, 80000),
        (120232, 80000),
        (120315, 80000),
        (120694, 80000),
        (120701, 80000),
        (120742, 80000),
        (139545, 80000),
        (139576, 80000),
        (156193, 80000),
    ],
    "closing": (162086, 80000),
    "weights": [2, 1, 1, 100, 1, 199, 100, 7, 100],
    "curves": [1, 0, 0, 0, 0, 0, 0, 0, 0],
    "fees_buy": [
        (1, 100),
        (1, 100),
        (7, 997),
        (7, 997),
        (1, 100),
        (1, 100),
        (3, 1000),
        (1, 100),
        (7, 997),
    ],
    "fees_sell": [
        (25, 10000),
        (11, 1009),
        (0, 1),
        (11, 1009),
        (25, 10000),
        (3, 1000),
        (3, 1000),
        (25, 10000),
        (11, 1009),
    ],
    "weight_total": 511,
}
SLIVER_STATE = (36_385, 2_346)


def test_a_state_three_bands_admit() -> None:
    ladder = Ladder.from_shape(**SLIVER_LADDER)
    for band, counter in ((3, 926_473), (4, 926_483), (5, 926_463)):
        assert is_witness(ladder, *SLIVER_STATE, counter, band)
    sells = [_fills(ladder, SLIVER_STATE, True, dx) for dx in range(1, 11)]
    assert sells == [0, 2, 4, 6, 9, 11, 13, 15, 0, 0]
    assert banded_quote(ladder, *SLIVER_STATE, 8, True).bands == (3,)
    assert fillable_input(ladder, *SLIVER_STATE, True, 10) == 8
    # Band 3 holds none of A, so a buy pays nothing from the start band.
    buys = [_fills(ladder, SLIVER_STATE, False, dx) for dx in range(1, 11)]
    assert buys == [0] * 10
    assert banded_quote(ladder, *SLIVER_STATE, 10, False).spent == 0
    found = tight_witnesses(ladder, *SLIVER_STATE)
    assert [(w.counter, w.band) for w in found] == [
        (926_473, 3),
        (926_483, 4),
        (926_463, 5),
    ]


FLICKER_LADDER = {
    "starts": [(9_664, 1_000_000), (573_249, 1_000_000), (588_345, 1_000_000)],
    "closing": (598_712, 1_000_000),
    "weights": [100, 199, 1],
    "curves": [0, 1, 0],
    "fees_buy": [(7, 997), (3, 1000), (0, 1)],
    "fees_sell": [(1, 10), (25, 10000), (0, 1)],
    "weight_total": 300,
}
FLICKER_STATE = (15_680_407_428, 267_537)


def test_fillable_input_steps_down_over_offers_that_do_not_fill() -> None:
    ladder = Ladder.from_shape(**FLICKER_LADDER)
    drain = banded_quote(ladder, *FLICKER_STATE, LEDGER_MAX, True)
    assert (drain.spent, drain.amount_out) == (2_755_272_799, FLICKER_STATE[1])
    for dx, want in [
        (2_755_272_652, 2_755_272_652),
        (2_755_272_653, 2_755_272_652),
        (2_755_272_700, 2_755_272_700),
        (2_755_272_787, 2_755_272_754),
        (2_755_272_799, 2_755_272_799),
        (2_755_272_800, 2_755_272_799),
    ]:
        assert fillable_input(ladder, *FLICKER_STATE, True, dx) == want
        assert _fills(ladder, FLICKER_STATE, True, want) == FLICKER_STATE[1]
    assert not any(
        _fills(ladder, FLICKER_STATE, True, dx)
        for dx in range(2_755_272_755, 2_755_272_788)
    )
    # An offer that does not fill quotes the largest part of it that does.
    cut = banded_quote(ladder, *FLICKER_STATE, 2_755_272_653, True)
    assert (cut.spent, cut.amount_out) == (2_755_272_652, FLICKER_STATE[1])


def test_fillable_input_without_a_drain() -> None:
    ladder = mainnet_ladder()
    for a_is_input in (True, False):
        drain = banded_quote(ladder, *LIVE, LEDGER_MAX, a_is_input)
        for dx in (1, 2, 1_000, 50_000_000, drain.spent, drain.spent + 1):
            assert fillable_input(ladder, *LIVE, a_is_input, dx) == fillable_input(
                ladder, *LIVE, a_is_input, dx, drain=drain
            )
    assert fillable_input(ladder, *LIVE, True, 1) == 0
    assert fillable_input(ladder, *LIVE, True, 2) == 2
    assert fillable_input(ladder, *LIVE, True, 0) == 0
    assert fillable_input(ladder, 0, 0, True, 1_000) == 0


FAR_FILLS = [
    (
        {
            "starts": [(4_766_332_660_905, 10**12)],
            "closing": (4_766_332_660_908, 10**12),
            "weights": [7],
            "curves": [CURVE_CONSTANT_SUM],
            "fees_buy": [(999, 1000)],
            "fees_sell": [(999, 1000)],
            "weight_total": 7,
        },
        (261_602_428, 1_575_572_948),
        False,
        (3_630_407_866_708, 159_803_659),
    ),
    (
        {
            "starts": [
                (1_000, 10**9),
                (1_050, 10**9),
                (1_100, 10**9),
                (1_150, 10**9),
            ],
            "closing": (1_200, 10**9),
            "weights": [1, 1, 1, 1],
            "curves": [0, 0, CURVE_CONSTANT_SUM, CURVE_CONSTANT_SUM],
            "fees_buy": [(5, 1000)] * 4,
            "fees_sell": [(5, 1000)] * 4,
            "weight_total": 4,
        },
        (20_656_113_166_697, 16),
        True,
        (5_372_958_113_066, 5),
    ),
]


@pytest.mark.parametrize(("shape", "state", "a_is_input", "fill"), FAR_FILLS)
def test_fillable_input_far_below_the_drain(
    shape: dict,
    state: tuple[int, int],
    a_is_input: bool,
    fill: tuple[int, int],
) -> None:
    ladder = Ladder.from_shape(**shape)
    drain = banded_quote(ladder, *state, LEDGER_MAX, a_is_input)
    assert (drain.spent, drain.amount_out) == fill
    spent = fill[0]
    for dx in (spent, spent + 1, spent + 1_000, spent + 10**9):
        assert fillable_input(ladder, *state, a_is_input, dx, drain=drain) == spent
        quote = banded_quote(ladder, *state, dx, a_is_input, drain=drain)
        assert (quote.spent, quote.amount_out) == fill


NARROW_LADDER = {
    "starts": [(1_149_439_797_896 + k, 10**12) for k in (0, 1, 3, 4, 5)],
    "closing": (1_149_439_797_902, 10**12),
    "weights": [2, 1, 1, 100, 1],
    "curves": [0, 0, CURVE_CONSTANT_SUM, CURVE_CONSTANT_SUM, 0],
    "fees_buy": [(25, 10000), (5, 10000), (3, 1000), (7, 997), (999, 1000)],
    "fees_sell": [(25, 10000), (5, 10000), (999, 1000), (0, 1), (1, 100)],
    "weight_total": 105,
}

SKIPPED_BAND_FILLS = [
    (NARROW_LADDER, (3, 17), True, 15, (12, 15)),
    (NARROW_LADDER, (3, 17), True, 87, (12, 15)),
    (NARROW_LADDER, (3, 17), True, 991, (12, 15)),
    (NARROW_LADDER, (3, 17), True, 2_012, (2_011, 16)),
    (
        {
            "starts": [
                (709_475_814, 10**9),
                (709_769_837, 10**9),
                (710_118_630, 10**9),
                (725_568_297, 10**9),
                (741_069_719, 10**9),
                (754_712_463, 10**9),
                (764_987_943, 10**9),
                (766_237_895, 10**9),
                (956_023_495, 10**9),
            ],
            "closing": (1_043_329_861, 10**9),
            "weights": [7, 100, 2, 3, 1, 3, 100, 7, 100],
            "curves": [0, 0, 1, 0, 0, 0, 0, 0, 1],
            "fees_buy": [
                (5, 10000),
                (1, 100),
                (5, 10000),
                (25, 10000),
                (999, 1000),
                (5, 10000),
                (999, 1000),
                (11, 1009),
                (1, 10),
            ],
            "fees_sell": [
                (5, 10000),
                (1, 100),
                (5, 10000),
                (25, 10000),
                (999, 1000),
                (5, 10000),
                (25, 10000),
                (5, 10000),
                (1, 10),
            ],
            "weight_total": 323,
        },
        (111, 0),
        False,
        321,
        (2, 1),
    ),
    (
        {
            "starts": [
                (3_839_757, 10**6),
                (4_006_171, 10**6),
                (4_012_935, 10**6),
                (4_014_454, 10**6),
                (4_830_309, 10**6),
                (4_837_826, 10**6),
            ],
            "closing": (4_852_449, 10**6),
            "weights": [1, 2, 100, 199, 199, 1],
            "curves": [0, 0, 0, 1, 0, 1],
            "fees_buy": [
                (1, 100),
                (999, 1000),
                (25, 10000),
                (999, 1000),
                (999, 1000),
                (3, 1000),
            ],
            "fees_sell": [
                (0, 1),
                (999, 1000),
                (25, 10000),
                (999, 1000),
                (1, 100),
                (1, 100),
            ],
            "weight_total": 502,
        },
        (18, 1),
        False,
        130,
        (0, 0),
    ),
    (
        {
            "starts": [
                (1_826, 1000),
                (1_828, 1000),
                (1_848, 1000),
                (1_859, 1000),
                (1_881, 1000),
                (2_641, 1000),
            ],
            "closing": (2_661, 1000),
            "weights": [1, 3, 3, 2, 1, 199],
            "curves": [0, 1, 0, 1, 1, 0],
            "fees_buy": [
                (11, 1009),
                (999, 1000),
                (5, 10000),
                (999, 1000),
                (5, 10000),
                (999, 1000),
            ],
            "fees_sell": [
                (3, 1000),
                (1, 10),
                (5, 10000),
                (11, 1009),
                (25, 10000),
                (999, 1000),
            ],
            "weight_total": 209,
        },
        (18, 2),
        False,
        109,
        (0, 0),
    ),
    (
        {
            "starts": [
                (4_876_081_402, 10**9),
                (5_021_767_720, 10**9),
                (5_022_767_999, 10**9),
                (5_045_357_133, 10**9),
                (5_046_567_689, 10**9),
                (5_059_915_595, 10**9),
            ],
            "closing": (5_125_320_258, 10**9),
            "weights": [1, 199, 100, 1, 199, 100],
            "curves": [1, 0, 0, 1, 1, 1],
            "fees_buy": [
                (0, 1),
                (999, 1000),
                (5, 10000),
                (1, 10),
                (11, 1009),
                (3, 1000),
            ],
            "fees_sell": [
                (0, 1),
                (999, 1000),
                (5, 10000),
                (7, 997),
                (5, 10000),
                (3, 1000),
            ],
            "weight_total": 600,
        },
        (2, 1),
        False,
        201,
        (0, 0),
    ),
    (
        {
            "starts": [(775_850 + k, 10**6) for k in (0, 1, 3, 8, 9, 11, 12, 13)],
            "closing": (775_864, 10**6),
            "weights": [1, 1, 199, 2, 7, 7, 2, 1],
            "curves": [1, 0, 0, 0, 0, 0, 0, 0],
            "fees_buy": [
                (1, 10),
                (999, 1000),
                (5, 10000),
                (1, 10),
                (0, 1),
                (25, 10000),
                (11, 1009),
                (5, 10000),
            ],
            "fees_sell": [
                (999, 1000),
                (999, 1000),
                (25, 10000),
                (0, 1),
                (0, 1),
                (25, 10000),
                (11, 1009),
                (5, 10000),
            ],
            "weight_total": 220,
        },
        (2, 1),
        False,
        71,
        (0, 0),
    ),
]


@pytest.mark.parametrize(
    ("shape", "state", "a_is_input", "offer", "fill"),
    SKIPPED_BAND_FILLS,
)
def test_a_band_that_pays_nothing_ends_the_plan(
    shape: dict,
    state: tuple[int, int],
    a_is_input: bool,
    offer: int,
    fill: tuple[int, int],
) -> None:
    ladder = Ladder.from_shape(**shape)
    assert fillable_input(ladder, *state, a_is_input, offer) == fill[0]
    quote = banded_quote(ladder, *state, offer, a_is_input)
    assert (quote.spent, quote.amount_out) == fill


def assert_fillable_input_is_the_largest_fill(
    fillable: Callable[[int], int],
    output: Callable[[int], int],
    cap_in: int,
    edges: list[int],
    width: int,
) -> tuple[int, int]:
    """Check ``fillable`` against a scan of ``output`` near 1, each edge and ``cap_in``.

    ``output(x)`` is what ``x`` buys when it fills, else ``0``. Returns how many
    offers were checked and how many up to ``cap_in`` do not fill.
    """
    offers = sorted(
        {
            x
            for point in (0, *edges, cap_in)
            for x in range(point - width, point + width + 1)
            if x >= 1
        },
    )
    best, best_out, unfilled, previous = 0, 0, 0, 0
    for x in offers:
        if x != previous + 1:
            best = min(x - 1, cap_in)
            while best > 0 and output(best) == 0:
                best -= 1
            assert output(best) >= best_out if best else best_out == 0
            best_out = output(best) if best else 0
        got = output(x) if x <= cap_in else 0
        if got > 0:
            assert got >= best_out
            best, best_out = x, got
        elif x <= cap_in:
            unfilled += 1
        assert fillable(x) == best
        previous = x
    return len(offers), unfilled


@pytest.mark.parametrize("a_is_input", [True, False])
def test_fillable_input_is_the_largest_offer_that_fills_on_random_ladders(
    a_is_input: bool,
) -> None:
    checked, unfilled = 0, 0
    for _shape, ladder, state in random_cases(seed=20261012, count=60):
        drain = banded_quote(ladder, *state, LEDGER_MAX, a_is_input)
        lad, at = ladder, state
        edges = list(accumulate(step.amount_in for step in drain.steps))

        def output(dx: int) -> int:
            quote = banded_quote(lad, *at, dx, a_is_input, drain=drain)
            return quote.amount_out if quote.spent == dx else 0

        def fillable(dx: int) -> int:
            return fillable_input(lad, *at, a_is_input, dx, drain=drain)

        counts = assert_fillable_input_is_the_largest_fill(
            fillable, output, drain.spent, edges, 32
        )
        checked, unfilled = checked + counts[0], unfilled + counts[1]
        assert fillable(LEDGER_MAX) == drain.spent
    assert checked > 8_000
    assert unfilled > 50


@pytest.mark.parametrize("a_is_input", [True, False])
def test_every_step_of_a_quote_is_admissible(a_is_input: bool) -> None:
    rng = random.Random(11)
    steps = 0
    for _shape, ladder, state in random_cases(seed=20261128, count=80):
        drain = banded_quote(ladder, *state, LEDGER_MAX, a_is_input)
        if drain.spent == 0:
            continue
        for dx in {drain.spent, *(rng.randint(1, drain.spent) for _ in range(6))}:
            quote = banded_quote(ladder, *state, dx, a_is_input, drain=drain)
            a, b = state
            for step in quote.steps:
                witness = step.witness
                assert is_witness(ladder, a, b, witness.counter, witness.band)
                band = ladder.bands[witness.band]
                out = band_output(witness, band, a_is_input, step.amount_in)
                assert 0 < step.amount_out == out
                assert out <= (witness.rb if a_is_input else witness.ra)
                a, b = (
                    (a + step.amount_in, b - out)
                    if a_is_input
                    else (a - out, b + step.amount_in)
                )
                assert find_witness(ladder, a, b) is not None
                steps += 1
            assert (a, b) == quote.reserves_after
            assert quote.spent == sum(step.amount_in for step in quote.steps)
    assert steps > 500


# -- steps that pay nothing and band edges ----------------------------------------


def _pairs(witnesses: tuple[Witness, ...]) -> list[tuple[int, int]]:
    return [(w.counter, w.band) for w in witnesses]


def _steps(quote: BandedQuote) -> list[tuple[int, int, int, int]]:
    return [
        (s.witness.counter, s.witness.band, s.amount_in, s.amount_out)
        for s in quote.steps
    ]


def _drain_of(
    ladder: Ladder,
    state: tuple[int, int],
    a_is_input: bool,
) -> tuple[int, int, tuple[int, ...]]:
    drain = banded_quote(ladder, *state, LEDGER_MAX, a_is_input)
    return (drain.spent, drain.amount_out, drain.bands)


def _assert_each_step_starts_where_the_last_ended(
    ladder: Ladder,
    state: tuple[int, int],
    a_is_input: bool,
    dx: int,
    start: Witness | None = None,
) -> int | None:
    """The plan's output when it fills ``dx`` from ``start``, else ``None``.

    A plan that fills prices each step on the witness the previous step ended
    on, and every step pays.
    """
    plan = _plan(ladder, *state, dx, a_is_input, start=start)
    if plan.left != 0:
        return None
    first = start if start is not None else find_witness(ladder, *state)
    assert plan.steps[0].witness == first
    for mark, step in zip(plan.marks, plan.steps[1:]):
        assert mark.after == step.witness
    assert all(step.amount_out > 0 for step in plan.steps)
    a1, b1 = plan.reserves_after
    return (state[1] - b1) if a_is_input else (state[0] - a1)


E1_LADDER = {
    "starts": [
        (10, 10),
        (13, 10),
        (14, 10),
        (16, 10),
        (18, 10),
        (19, 10),
        (20, 10),
        (21, 10),
        (22, 10),
        (23, 10),
        (24, 10),
    ],
    "closing": (25, 10),
    "weights": [3, 199, 3, 7, 1, 3, 100, 3, 1, 100, 199],
    "curves": [1, 0, 0, 1, 1, 1, 0, 0, 1, 1, 0],
    "fees_buy": [
        (7, 997),
        (0, 1),
        (3, 1000),
        (0, 1),
        (5, 10000),
        (0, 1),
        (7, 997),
        (3, 1000),
        (0, 1),
        (7, 997),
        (5, 10000),
    ],
    "fees_sell": [
        (1, 10),
        (0, 1),
        (25, 10000),
        (0, 1),
        (25, 10000),
        (1, 10),
        (25, 10000),
        (0, 1),
        (0, 1),
        (11, 1009),
        (25, 10000),
    ],
    "weight_total": 619,
}
E1_STATE = (9_142_857_638_292, 27_159_243_754_962)
E1_CUT = 592_769_202_128


def test_a_remainder_the_band_entered_pays_nothing_for_does_not_fill() -> None:
    ladder = Ladder.from_shape(**E1_LADDER)
    assert _pairs(tight_witnesses(ladder, *E1_STATE)) == [(735_977_879_753_999, 4)]
    filled = banded_quote(ladder, *E1_STATE, E1_CUT, True)
    assert (filled.spent, filled.amount_out, filled.bands) == (
        E1_CUT,
        1_715_046_613_519,
        (4, 3),
    )
    assert not filled.edge_state
    # One more unit crosses into band 3 with a remainder band 3's next witness
    # pays nothing for: the plan ends there.
    assert _fills(ladder, E1_STATE, True, E1_CUT + 1) == 0
    partial = banded_quote(ladder, *E1_STATE, E1_CUT + 1, True)
    assert (partial.spent, partial.amount_out, partial.bands) == (
        E1_CUT,
        1_715_046_613_519,
        (4, 3),
    )
    assert fillable_input(ladder, *E1_STATE, True, E1_CUT + 1) == E1_CUT
    more = banded_quote(ladder, *E1_STATE, E1_CUT + 2, True)
    assert (more.spent, more.amount_out, more.bands) == (
        E1_CUT + 2,
        1_715_046_613_521,
        (4, 3, 2),
    )
    assert _steps(more)[-1] == (735_979_347_222_065, 2, 2, 2)
    assert _drain_of(ladder, E1_STATE, True) == (
        14_827_089_624_016,
        27_159_243_754_962,
        (4, 3, 2, 1, 1, 0),
    )


DUST_EDGE_LADDER = {
    "starts": [
        (2_014_297, 10**6),
        (2_015_812, 10**6),
        (2_570_811, 10**6),
        (2_590_671, 10**6),
        (2_591_059, 10**6),
        (3_186_031, 10**6),
    ],
    "closing": (3_206_003, 10**6),
    "weights": [1, 1, 2, 2, 199, 3],
    "curves": [0, 1, 0, 0, 0, 1],
    "fees_buy": [(5, 10000), (1, 100), (1, 100), (0, 1), (3, 1000), (1, 100)],
    "fees_sell": [(0, 1), (25, 10000), (25, 10000), (25, 10000), (3, 1000), (1, 10)],
    "weight_total": 208,
}
DUST_EDGE_STATE = (24_589, 1_022)


def test_an_edge_offer_the_start_band_pays_nothing_for_does_not_fill() -> None:
    ladder = Ladder.from_shape(**DUST_EDGE_LADDER)
    found = tight_witnesses(ladder, *DUST_EDGE_STATE)
    assert _pairs(found) == [(356_437, 2), (356_440, 3)]
    assert banded_quote(ladder, *DUST_EDGE_STATE, 7, False).edge_state
    # Band 2 pays nothing for 7; band 3's witness of the same state would.
    assert _fills(ladder, DUST_EDGE_STATE, False, 7) == 0
    assert fillable_input(ladder, *DUST_EDGE_STATE, False, 7) == 0
    assert _fills(ladder, DUST_EDGE_STATE, False, 13) == 1
    assert _fills(ladder, DUST_EDGE_STATE, False, 14) == 1
    assert banded_quote(ladder, *DUST_EDGE_STATE, 14, False).bands == (2,)
    assert _fills(ladder, DUST_EDGE_STATE, False, 15) == 0
    assert _fills(ladder, DUST_EDGE_STATE, False, 1_000) == 147
    assert _drain_of(ladder, DUST_EDGE_STATE, False) == (203_525, 24_578, (2, 4))


EDGE_LAUNCH = (103_533_962_371, 183_449_239_577)


def test_a_mainnet_ladder_edge_fills_one_way_at_the_least_start() -> None:
    ladder = mainnet_ladder()
    assert _pairs(tight_witnesses(ladder, *EDGE_LAUNCH)) == [
        (23_481_502_665_742, 4),
        (23_481_502_665_727, 5),
    ]
    assert _fills(ladder, EDGE_LAUNCH, False, 1_000_000) == 0
    assert _drain_of(ladder, EDGE_LAUNCH, False) == (0, 0, ())
    quote = banded_quote(ladder, *EDGE_LAUNCH, 1_000_000, True)
    assert (quote.spent, quote.amount_out, quote.edge_state) == (
        1_000_000,
        1_022_079,
        True,
    )
    assert _steps(quote) == [
        (23_481_502_665_727, 5, 2, 1),
        (23_481_502_665_759, 4, 999_998, 1_022_078),
    ]
    assert _drain_of(ladder, EDGE_LAUNCH, True) == (
        191_300_016_820,
        183_449_239_577,
        (4, 3, 2, 1, 0),
    )


R0 = (476_190_478, 500_000_000)


@pytest.mark.parametrize(
    ("dx", "out"),
    [
        (16, 12),
        (1_000, 994),
        (29_533_929, 29_358_876),
        (30_000_000, 29_820_803),
        (198_686_517, 194_240_965),
    ],
)
def test_the_launch_edge_quotes_from_its_start_band(dx: int, out: int) -> None:
    assert _fills(mainnet_ladder(), R0, False, dx) == out


def test_the_launch_edge() -> None:
    ladder = mainnet_ladder()
    assert _pairs(tight_witnesses(ladder, *R0)) == [
        (79_999_999_999, 3),
        (79_999_999_999, 4),
    ]
    sell = banded_quote(ladder, *R0, 10_000_000, True)
    assert (sell.amount_out, sell.bands, sell.edge_state) == (9_960_069, (3,), True)
    buy = banded_quote(ladder, *R0, 30_000_000, False)
    assert _steps(buy) == [
        (79_999_999_999, 3, 3, 1),
        (80_000_000_211, 4, 29_999_997, 29_820_802),
    ]
    for dx in (4, 5):
        assert _fills(ladder, R0, False, dx) == 0
        quote = banded_quote(ladder, *R0, dx, False)
        assert (quote.spent, quote.amount_out) == (3, 1)
    assert _drain_of(ladder, R0, True) == (527_908_798, 500_000_000, (3, 2, 1, 0))
    assert _drain_of(ladder, R0, False) == (
        501_512_458,
        476_190_478,
        (3, 4, 5, 6, 7),
    )


A_BOTH = (476_190_475, 500_000_000)


def test_an_edge_quotes_the_least_start_that_fills() -> None:
    ladder = mainnet_ladder()
    assert _pairs(tight_witnesses(ladder, *A_BOTH)) == [
        (79_999_999_799, 3),
        (79_999_999_839, 4),
    ]
    fills = {
        dx: _fills(ladder, A_BOTH, True, dx)
        for dx in (1, 2, 3, 4, 5, 6, 10, 1_000, 10_000_000, 100_000_000)
    }
    assert fills == {
        1: 0,
        2: 0,
        3: 1,
        4: 2,
        5: 3,
        6: 2,
        10: 6,
        1_000: 994,
        10_000_000: 9_960_067,
        100_000_000: 98_715_801,
    }
    # Band 4's start cannot fill 5 but pays less than band 3's for 6: the least
    # payout is not monotone in the offer at dust.
    assert fills[6] < fills[5]
    quote = banded_quote(ladder, *A_BOTH, 10_000_000, True)
    assert _steps(quote) == [
        (79_999_999_839, 4, 3, 1),
        (79_999_999_999, 3, 9_999_997, 9_960_066),
    ]
    assert _drain_of(ladder, A_BOTH, True) == (
        527_908_798,
        499_999_999,
        (4, 3, 2, 1, 0),
    )
    assert _fills(ladder, A_BOTH, False, 10_000_000) == 0
    assert _drain_of(ladder, A_BOTH, False) == (0, 0, ())


def test_an_edge_quote_dips_just_past_each_band_crossing() -> None:
    ladder = mainnet_ladder()
    # Just past a crossing the band-4 start leaves a remainder too small for the
    # next band; one unit more and it fills again, paying less than band 3's.
    for dx, before, after in (
        (126_963_174, 125_000_002, 125_000_001),
        (257_083_243, 249_903_557, 249_903_556),
        (390_684_679, 374_902_768, 374_902_767),
    ):
        assert _fills(ladder, A_BOTH, True, dx - 1) == before
        assert _fills(ladder, A_BOTH, True, dx) == after
        assert after < before


def test_an_edge_non_fill_can_be_built_from_another_start() -> None:
    ladder = mainnet_ladder()
    cases = [
        (A_BOTH, True, 126_963_170, 124_999_999),
        (A_BOTH, True, 126_963_171, 125_000_000),
        ((476_190_478, 500_000_002), False, 30_000_000, 29_820_805),
    ]
    for state, a_is_input, dx, other in cases:
        cold, warm = tight_witnesses(ladder, *state)
        assert find_witness(ladder, *state) == cold
        assert _fills(ladder, state, a_is_input, dx) == 0
        assert (
            _assert_each_step_starts_where_the_last_ended(
                ladder, state, a_is_input, dx, cold
            )
            is None
        )
        assert (
            _assert_each_step_starts_where_the_last_ended(
                ladder, state, a_is_input, dx, warm
            )
            == other
        )


B_SAT = (476_190_478, 500_000_002)


def test_an_edge_whose_start_band_is_saturated_fills_one_way() -> None:
    ladder = mainnet_ladder()
    assert _pairs(tight_witnesses(ladder, *B_SAT)) == [
        (80_000_000_213, 3),
        (80_000_000_211, 4),
    ]
    assert _fills(ladder, B_SAT, False, 30_000_000) == 0
    assert _drain_of(ladder, B_SAT, False) == (0, 0, ())
    quote = banded_quote(ladder, *B_SAT, 10_000_000, True)
    assert (quote.amount_out, quote.bands) == (9_960_069, (3,))
    assert _drain_of(ladder, B_SAT, True) == (527_908_800, 500_000_002, (3, 2, 1, 0))


def test_off_an_edge_one_band_proves_the_state() -> None:
    ladder = mainnet_ladder()
    assert _pairs(tight_witnesses(ladder, *LIVE)) == [(60_139_362_879, 4)]
    assert not banded_quote(ladder, *LIVE, 10_000_000, True).edge_state
    assert not banded_quote(ladder, *LIVE, LEDGER_MAX, False).edge_state
    assert tight_witnesses(ladder, 0, 0) == ()
    assert not banded_quote(ladder, 0, 0, 1_000, True).edge_state


@pytest.mark.parametrize("a_is_input", [True, False])
def test_each_step_of_a_fill_starts_on_the_witness_the_last_ended_on(
    a_is_input: bool,
) -> None:
    rng = random.Random(13)
    fills = 0
    for _shape, ladder, state in random_cases(seed=20261128, count=80):
        drain = banded_quote(ladder, *state, LEDGER_MAX, a_is_input)
        if drain.spent == 0:
            continue
        for dx in {drain.spent, *(rng.randint(1, drain.spent) for _ in range(6))}:
            quote = banded_quote(ladder, *state, dx, a_is_input, drain=drain)
            if quote.spent != dx:
                continue
            out = _assert_each_step_starts_where_the_last_ended(
                ladder,
                state,
                a_is_input,
                dx,
            )
            assert out is not None
            assert out >= quote.amount_out
            fills += 1
    assert fills > 300


def test_an_edge_quotes_the_least_that_a_start_which_fills_pays() -> None:
    rng = random.Random(17)
    fills, elsewhere, spread = 0, 0, 0
    cases = edge_cases(seed=20261129, count=150)
    for (ladder, state), a_is_input in product(cases, (True, False)):
        found = tight_witnesses(ladder, *state)
        assert len(found) > 1
        drain = banded_quote(ladder, *state, LEDGER_MAX, a_is_input)
        assert drain.edge_state
        offers = {*range(1, 8), 10, 100, drain.spent, drain.spent // 2}
        offers |= {
            drain.spent - 1,
            *(rng.randint(1, drain.spent + 1) for _ in range(5)),
        }
        for dx in sorted(x for x in offers if x > 0):
            quote = banded_quote(ladder, *state, dx, a_is_input, drain=drain)
            assert quote.edge_state
            cold = _assert_each_step_starts_where_the_last_ended(
                ladder,
                state,
                a_is_input,
                dx,
            )
            if quote.spent != dx:
                assert cold is None
                continue
            assert cold is not None
            outs = [
                out
                for witness in found
                if (
                    out := _assert_each_step_starts_where_the_last_ended(
                        ladder,
                        state,
                        a_is_input,
                        dx,
                        witness,
                    )
                )
                is not None
            ]
            assert quote.amount_out == min(outs)
            fills += 1
            elsewhere += quote.steps[0].witness != find_witness(ladder, *state)
            spread = max(spread, max(outs) - min(outs))
    assert fills > 1_000
    assert elsewhere > 0
    assert spread > 0
