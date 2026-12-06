"""Banded CL: the achievable counters form a prefix, and the prefix end search.

* On every :meth:`Ladder.from_shape` ladder, the counters at which a band is
  achievable for given reserves are ``[W, E]`` or none (``_prefix_ok``).
* ``_prefix_end`` returns ``E`` from every start when the ladder has that
  property, the start is at least ``W`` and the band is not achievable at the
  ceiling. There it memoises without the start, returns ``None`` at once when
  ``W`` fails, and starts a search from ``W`` at the band's last end (its hint)
  instead; whatever the hint, the end is the same.
* When the band is achievable at the ceiling, the gallop stops at the ceiling and
  the end depends on the start; there the search runs from the given start, as
  before, and no start-free memo entry or hint is written.
* Quotes, fills and pool reads equal those of the earlier search, which always
  started from the given start (``_reference_prefix_end``), in any order of
  reads on one ladder.
"""

from __future__ import annotations

import copy
import pickle
import random
from collections.abc import Iterator

import pytest

from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dexs.amm import sundae_v4_banded_cl_math as math
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Vault
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import Ladder

from tests.sundae_v4_bcl_ladders import edge_cases
from tests.sundae_v4_bcl_ladders import rand_state
from tests.sundae_v4_bcl_ladders import random_cases
from tests.test_sundae_v4_banded_cl_math import LIVE
from tests.test_sundae_v4_banded_cl_math import even_ladder
from tests.test_sundae_v4_banded_cl_math import mainnet_ladder
from tests.test_sundae_v4_banded_cl_quote_cost import _ladder_pool
from tests.test_sundae_v4_cl_mainnet import FIXTURE

LEDGER_MAX = 2**64 - 1
CEILING = math._COUNTER_CEILING
WINDOW = 2**8
SCALES = (2**65, 2**80, 2**200)

Case = tuple[Ladder, tuple[int, int]]

_REFERENCE_MEMOS: dict[int, tuple[Ladder, dict[tuple, int | None]]] = {}


def _reference_prefix_end(
    ladder: Ladder,
    a: int,
    b: int,
    k: int,
    start: int,
    ceiling: int | None = CEILING,
) -> int | None:
    """The prefix end search that always gallops from ``start``.

    Memoised by its full arguments, on a memo kept apart from the ladder's walk.
    """
    walk = math._walk(ladder)
    w_total = ladder.weight_total
    if (
        walk.rows is None
        or not int is type(a) is type(b) is type(k) is type(start)
        or not (ceiling is None or int is type(ceiling))
    ):
        return math._prefix_search(
            lambda counter: math.achievable(ladder, a, b, counter, k),
            w_total,
            start,
            ceiling,
        )
    key = (a, b, k, start, ceiling)
    _, memo = _REFERENCE_MEMOS.setdefault(id(ladder), (ladder, {}))
    end = memo.get(key, math._MISSING)
    if end is math._MISSING:
        holds = math._holds(walk.rows[k], w_total, a, b)
        end = math._prefix_search(holds, w_total, start, ceiling)
        memo[key] = end
    return end  # type: ignore[return-value]


@pytest.fixture(autouse=True)
def _mainnet() -> Iterator[None]:
    SundaeV4Vault.select_network("mainnet")
    SundaeV4Vault.clear_config_cache()
    try:
        yield
    finally:
        SundaeV4Vault.clear_config_cache()
        _REFERENCE_MEMOS.clear()


def _cold(ladder: Ladder) -> Ladder:
    """A copy of ``ladder`` with no walk: no memo and no hints."""
    fresh = copy.copy(ladder)
    assert "_walk" not in fresh.__dict__
    return fresh


def _scoop_states() -> list[tuple[int, int]]:
    units = FIXTURE["units"]
    return [
        (
            scoop["pool_out"]["assets"][units["a"]],
            scoop["pool_out"]["assets"][units["b"]],
        )
        for scoop in FIXTURE["scoops"]
    ]


def _cases() -> list[Case]:
    """Mainnet, random and band-edge states."""
    ladder = mainnet_ladder()
    cases = [(ladder, state) for state in (*_scoop_states(), LIVE)]
    cases += [(ladder, state) for _, ladder, state in random_cases(20261205, 30)]
    cases += edge_cases(20261206, 12)
    return cases


def _scaled(cases: list[Case], every: int = 4) -> list[Case]:
    """Every ``every``-th case's reserves scaled by each of :data:`SCALES`."""
    return [
        (ladder, (a * s, b * s)) for ladder, (a, b) in cases[::every] for s in SCALES
    ]


def _end(ladder: Ladder, a: int, b: int, k: int) -> int | None:
    """Band ``k``'s prefix end, searched without a ceiling."""
    return _reference_prefix_end(ladder, a, b, k, ladder.weight_total, None)


def _free_keys(ladder: Ladder) -> list[tuple]:
    return [key for key in math._walk(ladder).prefix if len(key) == 4]


def test_every_from_shape_ladder_has_the_prefix_property() -> None:
    ladders = {id(ladder): ladder for ladder, _ in _cases()}
    assert all(math._walk(ladder).prefix_ok for ladder in ladders.values())


def test_achievable_is_a_prefix_in_the_counter() -> None:
    rng = random.Random(20261207)
    cases = _cases()
    for ladder, (a, b) in cases + _scaled(cases):
        rows = math._walk(ladder).rows
        assert rows is not None
        w_total = ladder.weight_total
        for k in range(ladder.n):
            end = _end(ladder, a, b, k)
            holds = math._holds(rows[k], w_total, a, b)
            if end is None:
                assert not any(holds(c) for c in range(w_total, w_total + WINDOW))
                for c in (rng.randint(w_total, 2 * CEILING) for _ in range(16)):
                    assert not math.achievable(ladder, a, b, c, k)
                continue
            low = max(w_total, end - WINDOW)
            assert all(holds(c) == (c <= end) for c in range(low, end + WINDOW + 1))
            assert math.achievable(ladder, a, b, end, k)
            assert not math.achievable(ladder, a, b, end + 1, k)
            for c in (rng.randint(w_total, 2 * end + 2) for _ in range(16)):
                assert math.achievable(ladder, a, b, c, k) == (c <= end)


def _hints(
    rng: random.Random,
    w_total: int,
    end: int | None,
    ceiling: int | None,
) -> list[int | None]:
    """Hints below ``W``, at it, in range, near ``end``, at and past the ceiling."""
    top = (end if end is not None else w_total) * 2 + 2**20
    hints: list[int | None] = [None, 0, w_total - 1, w_total, w_total + 1]
    hints += [rng.randint(w_total, top) for _ in range(4)]
    if end is not None:
        hints += [end + d for d in (-2, -1, 0, 1, 2)]
    if ceiling is not None:
        hints += [ceiling - 1, ceiling, ceiling + 1, 2 * ceiling]
    return hints


def test_prefix_end_is_start_independent_under_the_guard() -> None:
    rng = random.Random(20261208)
    cases = _cases()
    guarded = 0
    for ladder, (a, b) in cases + _scaled(cases):
        w_total = ladder.weight_total
        shared = _cold(ladder)
        for k in range(ladder.n):
            for ceiling in (None, CEILING):
                if ceiling is not None and math.achievable(ladder, a, b, ceiling, k):
                    continue
                guarded += 1
                end = _reference_prefix_end(ladder, a, b, k, w_total, ceiling)
                bound = (
                    ceiling if ceiling is not None else 2 * (end or w_total) + 2**20
                )
                starts = {w_total, rng.randint(w_total, bound - 1)}
                if end is not None:
                    starts |= {s for s in (end - 1, end, end + 1) if s >= w_total}
                hints = _hints(rng, w_total, end, ceiling)
                for i, start in enumerate(sorted(starts)):
                    assert _reference_prefix_end(ladder, a, b, k, start, ceiling) == end
                    assert math._prefix_end(shared, a, b, k, start, ceiling) == end
                    # A hint stands in for a start at W only.
                    for hint in hints if start == w_total else hints[i % 3 :: 3]:
                        cold = _cold(ladder)
                        math._walk(cold).hint[k] = hint
                        assert math._prefix_end(cold, a, b, k, start, ceiling) == end
                        assert _free_keys(cold) == [(a, b, k, ceiling)]
        assert all(len(key) == 4 for key in math._walk(shared).prefix)
    assert guarded > 0


def _near_ceiling(cases: list[Case]) -> list[tuple[Ladder, int, int, int]]:
    """``(ladder, a, b, k)`` scaled so that band ``k``'s end is within a few of its
    own unscaled ends of the ceiling, on both sides of ``ceiling - 1``."""
    found = []
    for ladder, (a, b) in cases[::3]:
        for k in range(ladder.n):
            end = _end(ladder, a, b, k)
            if end is None or end <= ladder.weight_total:
                continue
            s = CEILING // end
            found += [(ladder, a * t, b * t, k) for t in range(max(1, s - 1), s + 3)]
    return found


def test_a_ceiling_inside_the_prefix_keeps_the_old_search() -> None:
    rng = random.Random(20261209)
    hazards = 0
    spread = 0
    for ladder, a, b, k in _near_ceiling(_cases()):
        w_total = ladder.weight_total
        inside = math.achievable(ladder, a, b, CEILING, k)
        starts = [w_total, CEILING - 1, CEILING - 2, CEILING - 3, CEILING - 64]
        starts += [rng.randint(w_total, CEILING - 1) for _ in range(6)]
        starts += [CEILING - rng.randint(1, 2**40) for _ in range(3)]
        shared = _cold(ladder)
        ends = set()
        for start in starts:
            expected = _reference_prefix_end(ladder, a, b, k, start)
            ends.add(expected)
            assert math._prefix_end(shared, a, b, k, start) == expected
            cold = _cold(ladder)
            math._walk(cold).hint[k] = rng.choice(
                _hints(rng, w_total, expected, CEILING)
            )
            assert math._prefix_end(cold, a, b, k, start) == expected
        if inside:
            hazards += 1
            spread += len(ends) > 1
            assert _free_keys(shared) == []
            assert math._walk(shared).hint[k] is None
        else:
            assert len(ends) == 1
    assert hazards > 0
    assert spread > 0


def _probe_ceilings(ladder: Ladder, a: int, b: int, k: int) -> list[int]:
    w_total = ladder.weight_total
    end = _end(ladder, a, b, k)
    around = [] if end is None else [end - 1, end, end + 1, end + 2]
    return [c for c in (w_total - 1, w_total, w_total + 1, *around) if c >= 0]


def test_a_start_below_w_or_a_ceiling_at_or_below_it_keeps_the_old_search() -> None:
    rng = random.Random(20261210)
    for ladder, (a, b) in _cases()[::2]:
        w_total = ladder.weight_total
        for k in range(ladder.n):
            for ceiling in _probe_ceilings(ladder, a, b, k):
                shared = _cold(ladder)
                hi = max(ceiling, w_total) + 2**16
                starts = {w_total, ceiling, ceiling + 1, rng.randint(w_total, hi)}
                for start in [*sorted(starts), 0, w_total - 1]:
                    expected = _reference_prefix_end(ladder, a, b, k, start, ceiling)
                    got = math._prefix_end(shared, a, b, k, start, ceiling)
                    assert got == expected


def _bare(ladder: Ladder, **changes: object) -> Ladder:
    """``ladder``'s fields with ``changes``, built without :meth:`Ladder.from_shape`."""
    fields = {
        "bands": ladder.bands,
        "weight_total": ladder.weight_total,
        "index": ladder.index,
    }
    return Ladder(**{**fields, **changes})  # type: ignore[arg-type]


def test_a_directly_built_from_shape_ladder_keeps_the_prefix_property() -> None:
    ladder = even_ladder(4)
    assert math._walk(_bare(ladder)).prefix_ok


def test_a_negative_index_never_hints() -> None:
    rng = random.Random(20261211)
    for ladder, (a, b) in _cases()[::4]:
        if ladder.n < 2:
            continue
        index = list(ladder.index)
        k_bad = rng.randrange(ladder.n)
        ia, ib = index[k_bad]
        index[k_bad] = (-ia - 1, ib) if rng.random() < 0.5 else (ia, -ib - 1)
        bad = _bare(ladder, index=tuple(index))
        walk = math._walk(bad)
        assert walk.rows is not None
        assert not walk.prefix_ok
        w_total = bad.weight_total
        for k in range(bad.n):
            for ceiling in (None, CEILING):
                bound = ceiling if ceiling is not None else 2**70
                for start in (w_total, rng.randint(w_total, bound - 1)):
                    expected = _reference_prefix_end(bad, a, b, k, start, ceiling)
                    assert math._prefix_end(bad, a, b, k, start, ceiling) == expected
        assert all(hint is None for hint in walk.hint)
        assert _free_keys(bad) == []


def test_a_negative_weight_or_falling_edge_never_hints() -> None:
    ladder = even_ladder(3)
    first, *rest = ladder.bands
    negative = _bare(
        ladder, bands=(math.Band(**{**first.__dict__, "weight": -1}), *rest)
    )
    falling = _bare(
        ladder,
        bands=(math.Band(**{**first.__dict__, "lo": first.hi, "hi": first.lo}), *rest),
    )
    for bad in (negative, falling):
        walk = math._walk(bad)
        assert walk.rows is not None
        assert not walk.prefix_ok
        a, b = 10**9, 10**9
        for k in range(bad.n):
            expected = _reference_prefix_end(bad, a, b, k, bad.weight_total, None)
            assert math._prefix_end(bad, a, b, k, bad.weight_total, None) == expected
        assert all(hint is None for hint in walk.hint)
        assert _free_keys(bad) == []


def test_copies_and_pickles_start_without_hints() -> None:
    ladder = mainnet_ladder()
    math.find_witness(ladder, *LIVE)
    assert any(hint is not None for hint in math._walk(ladder).hint)
    for other in (
        copy.copy(ladder),
        copy.deepcopy(ladder),
        pickle.loads(pickle.dumps(ladder)),  # noqa: S301
    ):
        assert "_walk" not in other.__dict__
        assert all(hint is None for hint in math._walk(other).hint)
        assert other == ladder


def _reads(ladder: Ladder, a: int, b: int, amounts: list[int]) -> list[object]:
    """Witnesses, ledger-max quotes and quotes and fills at ``amounts``, both ways."""
    out: list[object] = [
        math.find_witness(ladder, a, b),
        math.tight_witnesses(ladder, a, b),
    ]
    for a_is_input in (True, False):
        drain = math.banded_quote(ladder, a, b, LEDGER_MAX, a_is_input)
        out += [drain, drain.edge_state]
        for dx in amounts:
            out.append(math.banded_quote(ladder, a, b, dx, a_is_input, drain=drain))
            out.append(math.fillable_input(ladder, a, b, a_is_input, dx, drain=drain))
    return out


def _amounts(rng: random.Random, a: int, b: int) -> list[int]:
    return [1, rng.randint(1, max(1, min(a, b))), rng.randint(1, 4 * max(a, b, 1))]


def test_hints_from_any_build_order_give_the_same_quotes() -> None:
    rng = random.Random(20261212)
    groups: list[tuple[Ladder, list[tuple[int, int]]]] = [
        (mainnet_ladder(), [*_scoop_states(), LIVE]),
    ]
    for _, ladder, _ in random_cases(20261213, 4):
        states = [rand_state(rng, ladder) for _ in range(10)]
        groups.append((ladder, [s for s in states if s is not None]))
    for ladder, states in groups:
        amounts = {state: _amounts(rng, *state) for state in states}
        fresh = {
            state: _reads(_cold(ladder), *state, amounts[state]) for state in states
        }
        for _ in range(2):
            order = states[:]
            rng.shuffle(order)
            shared = _cold(ladder)
            for state in order:
                assert _reads(shared, *state, amounts[state]) == fresh[state]
            assert any(hint is not None for hint in math._walk(shared).hint)


def test_quotes_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(20261214)
    cases = _cases()[::2]
    amounts = [_amounts(rng, *state) for _, state in cases]
    with monkeypatch.context() as patched:
        patched.setattr(math, "_prefix_end", _reference_prefix_end)
        expected = [
            _reads(_cold(ladder), *state, dx)
            for (ladder, state), dx in zip(cases, amounts)
        ]
    got = [
        _reads(_cold(ladder), *state, dx) for (ladder, state), dx in zip(cases, amounts)
    ]
    assert got == expected


def _pool_reads(
    ladder: Ladder, state: tuple[int, int], asks: list[int]
) -> list[object]:
    pool = _ladder_pool(ladder, state)
    if pool is None:
        return []
    out: list[object] = []
    for unit_in, unit_out in (
        (pool.asset_a, pool.asset_b),
        (pool.asset_b, pool.asset_a),
    ):
        for amount in asks:
            got, _ = pool.get_amount_out(Assets(**{unit_in: amount}), unit_out)
            out.append(got.quantity())
        top = pool.max_output(unit_out)
        for want in {1, max(1, top // 3), max(1, top - 1)}:
            if want < top:
                needed, _ = pool.get_amount_in(Assets(**{unit_out: want}), unit_in)
                out.append(needed.quantity())
    return out


def test_pool_reads_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(20261215)
    ladder = mainnet_ladder()
    cases: list[Case] = [(ladder, state) for state in (*_scoop_states(), LIVE)]
    cases += [(ladder, state) for _, ladder, state in random_cases(20261216, 6)]
    asks = [_amounts(rng, *state) for _, state in cases]
    with monkeypatch.context() as patched:
        patched.setattr(math, "_prefix_end", _reference_prefix_end)
        expected = [_pool_reads(*case, ask) for case, ask in zip(cases, asks)]
    got = [_pool_reads(*case, ask) for case, ask in zip(cases, asks)]
    assert got == expected
    assert any(got)
