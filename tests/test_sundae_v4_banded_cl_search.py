"""The banded CL witness search: candidate-band pruning and the band step.

The pruned search skips a band outside :func:`_candidate_bands`; its docstring
proves that such a band has no witness. The reference is the same module with
the pruning turned off (``_outside_candidates`` always ``False``), run on a cold
copy of each ladder, so every comparison is pruned search against full search.
"""

from __future__ import annotations

import copy
import random
from collections.abc import Callable
from collections.abc import Iterator
from typing import Any

import pytest

from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dexs.amm import sundae_v4_banded_cl_math as bcl
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4BandedCLPool
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Vault
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import CURVE_CL
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import CURVE_CONSTANT_SUM
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import Ladder
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import Witness
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import band_output
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import banded_quote
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import curve_g
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import fillable_input
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import find_witness
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import is_witness
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import tight_witnesses
from charli3_dendrite.dexs.core.errors import InvalidPoolError

from tests.sundae_v4_bcl_ladders import edge_cases
from tests.sundae_v4_bcl_ladders import random_cases
from tests.test_sundae_v4_banded_cl_math import A_BOTH
from tests.test_sundae_v4_banded_cl_math import B_SAT
from tests.test_sundae_v4_banded_cl_math import CS_BIN
from tests.test_sundae_v4_banded_cl_math import CS_BIN_STATE
from tests.test_sundae_v4_banded_cl_math import DROP_LADDER
from tests.test_sundae_v4_banded_cl_math import DROP_STATE
from tests.test_sundae_v4_banded_cl_math import DUST_EDGE_LADDER
from tests.test_sundae_v4_banded_cl_math import DUST_EDGE_STATE
from tests.test_sundae_v4_banded_cl_math import EDGE_LAUNCH
from tests.test_sundae_v4_banded_cl_math import EDGE_STATE
from tests.test_sundae_v4_banded_cl_math import FLICKER_LADDER
from tests.test_sundae_v4_banded_cl_math import FLICKER_STATE
from tests.test_sundae_v4_banded_cl_math import LIVE
from tests.test_sundae_v4_banded_cl_math import NARROW_LADDER
from tests.test_sundae_v4_banded_cl_math import SLIVER_LADDER
from tests.test_sundae_v4_banded_cl_math import SLIVER_STATE
from tests.test_sundae_v4_banded_cl_math import even_ladder
from tests.test_sundae_v4_banded_cl_math import mainnet_ladder
from tests.test_sundae_v4_banded_cl_math import one_bin
from tests.test_sundae_v4_banded_cl_pool import _live_config
from tests.test_sundae_v4_banded_cl_pool import _shape
from tests.test_sundae_v4_banded_cl_pool import _synthetic
from tests.test_sundae_v4_banded_cl_resolution import VAULTS
from tests.test_sundae_v4_cl_mainnet import SCOOPS
from tests.test_sundae_v4_cl_mainnet import A as JIMMIES
from tests.test_sundae_v4_cl_mainnet import B as SPRINKLES
from tests.test_sundae_v4_cl_mainnet import _pool as _scoop_pool

LEDGER_MAX = 2**64 - 1
SCALES = (65, 80, 200)
TOKENS = "09169bb6f5ff5b246d65d65935b2222cc53b5e677d7ed22771878972"

Case = tuple[str, Ladder, tuple[int, int]]


@pytest.fixture(autouse=True)
def _mainnet() -> Iterator[None]:
    SundaeV4Vault.select_network("mainnet")
    SundaeV4Vault.clear_config_cache()
    try:
        yield
    finally:
        SundaeV4Vault.clear_config_cache()


# -- the reference ----------------------------------------------------------


def _unpruned(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """``fn`` with candidate pruning off: the full search."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bcl, "_outside_candidates", lambda *_: False)
        return fn(*args, **kwargs)


def _cold(ladder: Ladder) -> Ladder:
    """A copy of ``ladder`` without its walk memos."""
    twin = copy.copy(ladder)
    assert "_walk" not in twin.__dict__
    return twin


class _Spy:
    """Counts the bands :func:`_outside_candidates` prunes."""

    def __init__(self) -> None:
        self.pruned = 0
        self._real = bcl._outside_candidates

    def __call__(self, ladder: Ladder, a: int, b: int, k: int) -> bool:
        out = self._real(ladder, a, b, k)
        self.pruned += out
        return out


@pytest.fixture()
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    found = _Spy()
    monkeypatch.setattr(bcl, "_outside_candidates", found)
    return found


# -- ladders and states -----------------------------------------------------


def _on_curve(
    ladder: Ladder,
    k: int,
    counter: int,
    ra: int,
) -> tuple[int, int] | None:
    """Reserves on band ``k``'s curve at ``counter`` holding ``ra`` of A."""
    state = ladder.at(counter, k)
    band = ladder.bands[k]
    if not 0 <= ra <= state.a_sat or state.b_sat < 0:
        return None
    if curve_g(band, ra, state.b_sat, state.liquidity) < 0:
        return None
    lo, hi = 0, state.b_sat
    while lo < hi:
        mid = (lo + hi) // 2
        if curve_g(band, ra, mid, state.liquidity) >= 0:
            hi = mid
        else:
            lo = mid + 1
    return (ra + state.ca, lo + state.cb)


def _band_states(
    ladder: Ladder,
    rng: random.Random,
    counters: list[int],
) -> list[tuple[int, int]]:
    """States in random bands at ``counters``: drained of either side, or inside."""
    states = []
    for counter in counters:
        k = rng.randrange(ladder.n)
        a_sat = ladder.at(counter, k).a_sat
        for ra in (0, a_sat, rng.randint(0, max(a_sat, 0))):
            found = _on_curve(ladder, k, counter, ra)
            if found is not None:
                states.append(found)
    return states


def _around(state: tuple[int, int]) -> list[tuple[int, int]]:
    a, b = state
    return [
        (a + da, b + db)
        for da in (-2, 0, 2)
        for db in (-2, 0, 2)
        if a + da >= 0 and b + db >= 0
    ]


def _scaled_counters(ladder: Ladder, rng: random.Random) -> list[int]:
    return [
        ladder.weight_total + (1 << bits) + rng.randrange(1 << (bits - 8))
        for bits in SCALES
    ]


def _vault_states() -> list[tuple[int, int]]:
    """The recorded vaults' two token reserves."""
    states = []
    for utxo in VAULTS["oracle_pools"].values():
        tokens = [q for unit, q in utxo["assets"].items() if unit.startswith(TOKENS)]
        states.append((tokens[0], tokens[1]))
    return states


def _scoop_states() -> list[tuple[int, int]]:
    return [
        (s["pool_out"]["assets"][JIMMIES], s["pool_out"]["assets"][SPRINKLES])
        for s in SCOOPS
    ]


def _drained(state: tuple[int, int]) -> list[tuple[int, int]]:
    a, b = state
    return [(0, b), (a, 0), (0, 0), (1, b), (a, 1)]


def _cases(seed: int, randoms: int, edges: int) -> list[Case]:
    rng = random.Random(seed)
    mainnet = mainnet_ladder()
    fixed: list[tuple[str, Ladder, list[tuple[int, int]]]] = [
        (
            "mainnet",
            mainnet,
            [
                LIVE,
                EDGE_LAUNCH,
                A_BOTH,
                B_SAT,
                *_scoop_states(),
                *_vault_states(),
            ],
        ),
        ("even4", even_ladder(4), [EDGE_STATE]),
        ("even5-mixed", even_ladder(5, [0, 1, 0, 1, 1]), []),
        ("one-bin", one_bin(), []),
        ("drop", Ladder.from_shape(**DROP_LADDER), [DROP_STATE]),
        ("sliver", Ladder.from_shape(**SLIVER_LADDER), [SLIVER_STATE]),
        ("flicker", Ladder.from_shape(**FLICKER_LADDER), [FLICKER_STATE]),
        ("narrow", Ladder.from_shape(**NARROW_LADDER), [(3, 17)]),
        ("dust-edge", Ladder.from_shape(**DUST_EDGE_LADDER), [DUST_EDGE_STATE]),
        ("cs-bin", Ladder.from_shape(**CS_BIN), [CS_BIN_STATE]),
    ]
    fixed.extend(
        (f"random-{i}", ladder, [state])
        for i, (_, ladder, state) in enumerate(random_cases(seed, randoms))
    )
    fixed.extend(
        (f"edge-{i}", ladder, [state])
        for i, (ladder, state) in enumerate(edge_cases(seed, edges))
    )
    cases: list[Case] = []
    for name, ladder, recorded in fixed:
        counters = [
            ladder.weight_total + rng.randrange(10 ** rng.choice((3, 9, 15)))
            for _ in range(2)
        ]
        made = _band_states(ladder, rng, counters + _scaled_counters(ladder, rng))
        states = {
            *(s for state in recorded for s in _around(state)),
            *made,
            *(s for state in recorded[:1] + made[:1] for s in _drained(state)),
        }
        cases.extend((name, ladder, state) for state in sorted(states))
    return cases


CASES = _cases(seed=11, randoms=24, edges=12)


# -- P: a band outside the candidates has no witness ------------------------


def test_every_shaped_ladder_meets_the_premise() -> None:
    for _, ladder, _ in CASES:
        assert bcl._prunable(ladder, bcl._walk(ladder))


def test_no_band_outside_the_candidates_has_a_witness() -> None:
    pruned = 0
    for _, ladder, (a, b) in CASES:
        twin = _cold(ladder)
        candidates = bcl._candidate_bands(twin, a, b)
        if candidates is None:
            continue
        for k in range(twin.n):
            if k in candidates:
                continue
            pruned += 1
            assert bcl._outside_candidates(twin, a, b, k)
            assert _unpruned(bcl._witness_in_band, twin, a, b, k) is None
            end = bcl._prefix_end(twin, a, b, k, twin.weight_total)
            if end is not None:
                for counter in (end - 1, end, end + 1):
                    assert not is_witness(twin, a, b, counter, k)
        for witness in _unpruned(tight_witnesses, twin, a, b):
            assert witness.band in candidates
    assert pruned > 1_000


def test_a_witness_at_any_counter_lies_in_the_candidates() -> None:
    """P on witnesses built directly, including counters past the search ceiling."""
    rng = random.Random(5)
    checked = 0
    for _, ladder, _ in CASES[::7]:
        for counter in [*_scaled_counters(ladder, rng), ladder.weight_total + 10**9]:
            for k in range(ladder.n):
                a_sat = ladder.at(counter, k).a_sat
                for ra in (0, a_sat, rng.randint(0, max(a_sat, 0))):
                    state = _on_curve(ladder, k, counter, ra)
                    if state is None:
                        continue
                    for c in (counter - 1, counter, counter + 1):
                        if is_witness(ladder, *state, c, k):
                            checked += 1
                            candidates = bcl._candidate_bands(ladder, *state)
                            assert candidates is not None
                            assert k in candidates
    assert checked > 200


def _walk_seeds(ladder: Ladder, a: int, b: int) -> list[tuple[int, int, Witness]]:
    """``(a, b, seed)`` along both directions' ledger-max walks."""
    found = []
    for a_is_input in (True, False):
        plan = bcl._plan(ladder, a, b, LEDGER_MAX, a_is_input)
        here = (a, b)
        for step, mark in zip(plan.steps, plan.marks):
            found.append((*here, step.witness))
            here = bcl._moved(*here, a_is_input, step.amount_in, step.amount_out)
            found.append((*here, mark.after))
    return found[:12]


def test_the_pruned_search_finds_the_reference_witnesses(spy: _Spy) -> None:
    for _, ladder, (a, b) in CASES:
        twin = _cold(ladder)
        assert find_witness(ladder, a, b) == _unpruned(find_witness, twin, a, b)
        assert tight_witnesses(ladder, a, b) == _unpruned(tight_witnesses, twin, a, b)
        seeds = _unpruned(_walk_seeds, twin, a, b)
        for x, y, seed in seeds:
            assert bcl._seeded_witness(ladder, x, y, seed) == _unpruned(
                bcl._seeded_witness,
                twin,
                x,
                y,
                seed,
            )
        nears = {None, ladder.weight_total, *(seed.counter for _, _, seed in seeds[:2])}
        for near in nears:
            for k in range(ladder.n):
                assert bcl._witness_in_band(ladder, a, b, k, near) == _unpruned(
                    bcl._witness_in_band,
                    twin,
                    a,
                    b,
                    k,
                    near,
                )
    assert spy.pruned > 1_000


# -- ladders built with another index ---------------------------------------


def _relabelled(ladder: Ladder, index: Any) -> Ladder:
    """``ladder``'s bands under another index (not a shaped ladder)."""
    return Ladder(bands=ladder.bands, weight_total=ladder.weight_total, index=index)


def _flat(ladder: Ladder) -> Ladder:
    """A monotone index: ``index_a`` held at band 0's, ``index_b`` at zero."""
    return _relabelled(ladder, tuple((ladder.index[0][0], 0) for _ in ladder.index))


def _shaped_three() -> list[tuple[str, Ladder]]:
    return [
        ("mainnet", mainnet_ladder()),
        ("drop", Ladder.from_shape(**DROP_LADDER)),
        ("mixed", even_ladder(5, [0, 1, 0, 1, 1])),
    ]


def _outside_the_premise() -> list[tuple[str, Ladder]]:
    found = []
    for name, ladder in _shaped_three():
        index = ladder.index
        lowest = index[-1][0]
        negative = tuple((ia - lowest - 1, ib) for ia, ib in index)
        found += [
            (f"{name}-reversed", _relabelled(ladder, tuple(reversed(index)))),
            (f"{name}-negative", _relabelled(ladder, negative)),
            (f"{name}-listed", _relabelled(ladder, list(index))),
        ]
    # Uneven weights: the flat index is monotone, its running sums are not.
    found.append(("drop-flat", _flat(Ladder.from_shape(**DROP_LADDER))))
    return found


def _premise_states(name: str, ladder: Ladder) -> list[tuple[int, int]]:
    """States on ``ladder``'s own bands and on its shaped twin's."""
    shaped = Ladder.from_shape(
        starts=[band.lo for band in ladder.bands],
        closing=ladder.bands[-1].hi,
        weights=[band.weight for band in ladder.bands],
        curves=[band.curve for band in ladder.bands],
        fees_buy=[band.fee_buy for band in ladder.bands],
        fees_sell=[band.fee_sell for band in ladder.bands],
        weight_total=ladder.weight_total,
    )
    rng = random.Random(name)
    counters = [ladder.weight_total + 10**6, ladder.weight_total + 10**12] * 3
    return [
        *_band_states(shaped, rng, counters),
        *_band_states(ladder, rng, counters),
    ]


def _assert_the_search_matches(ladder: Ladder, a: int, b: int) -> None:
    twin = _cold(ladder)
    for k in range(ladder.n):
        assert bcl._witness_in_band(ladder, a, b, k) == _unpruned(
            bcl._witness_in_band,
            twin,
            a,
            b,
            k,
        )
    assert tight_witnesses(ladder, a, b) == _unpruned(tight_witnesses, twin, a, b)
    assert find_witness(ladder, a, b) == _unpruned(find_witness, twin, a, b)


@pytest.mark.parametrize(
    ("name", "ladder"),
    _outside_the_premise(),
    ids=[name for name, _ in _outside_the_premise()],
)
def test_a_non_monotone_index_never_prunes(name: str, ladder: Ladder) -> None:
    """Non-monotone, negative or non-tuple indexes, or non-monotone sums."""
    assert not bcl._prunable(ladder, bcl._walk(ladder))
    for a, b in _premise_states(name, ladder):
        for k in range(ladder.n):
            assert not bcl._outside_candidates(ladder, a, b, k)
        _assert_the_search_matches(ladder, a, b)


def test_a_monotone_index_alone_is_not_the_premise() -> None:
    ladder = _flat(Ladder.from_shape(**DROP_LADDER))
    walk = bcl._walk(ladder)
    bcl._candidate_bands(ladder, *DROP_STATE)
    assert walk.candidates is not None
    assert walk.candidates[0]
    assert not bcl._prunable(ladder, walk)


@pytest.mark.parametrize("name", ["mainnet", "drop", "mixed"])
def test_another_index_inside_the_premise_prunes_exactly(name: str, spy: _Spy) -> None:
    """A doubled index keeps every condition of the premise: P applies."""
    (ladder,) = [
        _relabelled(shaped, tuple((2 * ia, 2 * ib) for ia, ib in shaped.index))
        for label, shaped in _shaped_three()
        if label == name
    ]
    assert bcl._prunable(ladder, bcl._walk(ladder))
    for a, b in _premise_states(name, ladder):
        _assert_the_search_matches(ladder, a, b)
    assert spy.pruned > 0


def test_non_int_arguments_never_prune() -> None:
    ladder = mainnet_ladder()
    a, b = LIVE
    assert bcl._outside_candidates(ladder, a, b, 0)
    assert not bcl._outside_candidates(ladder, True, b, 0)
    assert not bcl._outside_candidates(ladder, a, b, True)
    assert not bcl._outside_candidates(ladder, a, b, -1)
    assert not bcl._outside_candidates(ladder, a, b, ladder.n)


def test_the_candidates_of_the_last_state_are_kept() -> None:
    ladder = _cold(mainnet_ladder())
    first = bcl._candidate_bands(ladder, *LIVE)
    walk = bcl._walk(ladder)
    assert walk.last == (*LIVE, first)
    assert bcl._candidate_bands(ladder, *LIVE) is first
    other = bcl._candidate_bands(ladder, *EDGE_LAUNCH)
    assert walk.last == (*EDGE_LAUNCH, other)
    assert bcl._candidate_bands(_cold(ladder), *LIVE) == first


# -- the band step ----------------------------------------------------------


def _dx_points(ladder: Ladder, a: int, b: int, a_is_input: bool) -> list[int]:
    plan = bcl._plan(ladder, a, b, LEDGER_MAX, a_is_input)
    ends = [step.amount_in for step in plan.steps]
    ends += [step.amount_out for step in plan.steps]
    points = {*range(64), LEDGER_MAX - 1, LEDGER_MAX}
    points.update(e + d for e in ends for d in (-1, 0, 1) if e + d >= 0)
    rng = random.Random(a ^ b)
    points.update(rng.randrange(LEDGER_MAX) for _ in range(16))
    return sorted(points)


def test_band_output_never_decreases_as_the_input_grows() -> None:
    curves = set()
    for _, ladder, (a, b) in CASES[::3]:
        for witness in tight_witnesses(ladder, a, b):
            band = ladder.bands[witness.band]
            curves.add(band.curve)
            for a_is_input in (True, False):
                last = 0
                for dx in _dx_points(ladder, a, b, a_is_input):
                    got = band_output(witness, band, a_is_input, dx)
                    assert got >= last
                    assert band_output(witness, band, a_is_input, dx + 1) >= got
                    last = got
    assert curves == {CURVE_CL, CURVE_CONSTANT_SUM}


# -- quotes ------------------------------------------------------------------


def _amounts(rng: random.Random) -> list[int]:
    return [1, rng.randrange(1, 10**9), rng.randrange(1, 10**15)]


def _quote_fields(quote: bcl.BandedQuote) -> tuple:
    return (quote, quote._drain, quote._starts)


def test_quotes_are_unchanged(spy: _Spy) -> None:
    rng = random.Random(3)
    for _, ladder, (a, b) in CASES[::3]:
        twin = _cold(ladder)
        for a_is_input in (True, False):
            drain = banded_quote(ladder, a, b, LEDGER_MAX, a_is_input)
            ref_drain = _unpruned(banded_quote, twin, a, b, LEDGER_MAX, a_is_input)
            assert _quote_fields(drain) == _quote_fields(ref_drain)
            for dx in _amounts(rng):
                assert banded_quote(
                    ladder,
                    a,
                    b,
                    dx,
                    a_is_input,
                    drain=drain,
                ) == _unpruned(
                    banded_quote, twin, a, b, dx, a_is_input, drain=ref_drain
                )
                assert banded_quote(ladder, a, b, dx, a_is_input) == _unpruned(
                    banded_quote,
                    twin,
                    a,
                    b,
                    dx,
                    a_is_input,
                )
                assert fillable_input(ladder, a, b, a_is_input, dx) == _unpruned(
                    fillable_input,
                    twin,
                    a,
                    b,
                    a_is_input,
                    dx,
                )
    assert spy.pruned > 100


def _pool_reads(pool: SundaeV4BandedCLPool, amounts: list[int]) -> list[object]:
    reads: list[object] = [pool.witness(), pool.tight_witnesses(), pool.edge_state]
    for unit_in, unit_out in ((JIMMIES, SPRINKLES), (SPRINKLES, JIMMIES)):
        reads.append(pool.witness(unit_in == JIMMIES))
        top = pool.max_output(unit_out)
        reads.append(top)
        for dx in amounts:
            out, impact = pool.get_amount_out(Assets(**{unit_in: dx}), unit_out)
            reads.append((out.quantity(), impact))
            reads.append(pool.fillable_input(unit_in, dx))
        for want in {1, 1_000, top // 2, top - 1}:
            if want < 1:
                continue
            try:
                needed, impact = pool.get_amount_in(
                    Assets(**{unit_out: want}),
                    unit_in,
                )
                reads.append((needed.quantity(), impact))
            except InvalidPoolError as error:
                reads.append(str(error))
    return reads


def _pool_states() -> list[tuple[str, Callable[[], SundaeV4BandedCLPool]]]:
    rng = random.Random(9)
    shape = _shape(_live_config())
    live = mainnet_ladder()
    found: list[tuple[str, Callable[[], SundaeV4BandedCLPool]]] = [
        (scoop["label"], lambda s=scoop: _scoop_pool(s)) for scoop in SCOOPS
    ]
    for i, state in enumerate(_vault_states()):
        found.append((f"vault-{i}", lambda s=state: _synthetic(s, shape)))
    counters = [live.weight_total + rng.randrange(10**12) for _ in range(3)]
    for i, state in enumerate(_band_states(live, rng, counters)[:6]):
        found.append((f"random-{i}", lambda s=state: _synthetic(s, shape)))
    return found


@pytest.mark.parametrize(
    ("name", "make"),
    _pool_states(),
    ids=[name for name, _ in _pool_states()],
)
def test_pool_quotes_are_unchanged(
    name: str,
    make: Callable[[], SundaeV4BandedCLPool],
) -> None:
    rng = random.Random(name)
    amounts = [1, 997, rng.randrange(1, 10**8), rng.randrange(1, 10**12)]
    assert _pool_reads(make(), amounts) == _unpruned(
        lambda: _pool_reads(make(), amounts),
    )
