"""Banded CL drains walked only as far as they are read.

A :class:`BandedDrain` walks the ledger-max plan, and each other start's plan on
a band edge, one step at a time as reads reach them. The reference here is the
eager derivation, frozen: every plan walked whole before any read, the start
plans built with it, and each read resumed from those whole plans. Against it:

* the walk taken in pieces, in any order, is the walk taken at once (every step,
  mark and end, for the ledger-max plan and every start's);
* every read equals the reference: the quote, the largest offer that fills, the
  solver curve ``get_amount_out(fillable_input(x))`` and the fill read with the
  quote of that fill, at dust, at every step end, around the largest offer that
  fills and at random offers, on a fresh drain per read and on one drain shared
  by every read in a random order, then the ledger-max quote from that drain;
* a read walks only the steps it reaches;
* threads sharing one drain, and copies and pickles of a partly walked drain,
  read as the reference;
* a pool's quotes and fills of smaller offers do not derive its ledger-max quote.

States: random ladders, band edges, the fixed ladders of the math tests, the
mainnet scoops, and each of those moved by a trade of 1% to 10% of a reserve.
"""

from __future__ import annotations

import copy
import pickle
import random
import sys
import threading
from collections.abc import Callable
from collections.abc import Iterator
from itertools import accumulate
from typing import NamedTuple

import pytest

from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dexs.amm import sundae_v4_banded_cl_math as math
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Vault
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import BandedDrain
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import BandedQuote
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import Ladder
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import Witness
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import _Mark
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import _Plan
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import banded_quote
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import fillable_input
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import find_witness
from charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math import tight_witnesses

from tests.sundae_v4_bcl_ladders import edge_cases
from tests.sundae_v4_bcl_ladders import random_cases
from tests.test_sundae_v4_banded_cl_math import CS_BIN
from tests.test_sundae_v4_banded_cl_math import CS_BIN_STATE
from tests.test_sundae_v4_banded_cl_math import DROP_LADDER
from tests.test_sundae_v4_banded_cl_math import DROP_STATE
from tests.test_sundae_v4_banded_cl_math import DUST_EDGE_LADDER
from tests.test_sundae_v4_banded_cl_math import DUST_EDGE_STATE
from tests.test_sundae_v4_banded_cl_math import EDGE_STATE
from tests.test_sundae_v4_banded_cl_math import FLICKER_LADDER
from tests.test_sundae_v4_banded_cl_math import FLICKER_STATE
from tests.test_sundae_v4_banded_cl_math import LIVE
from tests.test_sundae_v4_banded_cl_math import SLIVER_LADDER
from tests.test_sundae_v4_banded_cl_math import SLIVER_STATE
from tests.test_sundae_v4_banded_cl_math import even_ladder
from tests.test_sundae_v4_banded_cl_math import mainnet_ladder
from tests.test_sundae_v4_cl_mainnet import SCOOPS
from tests.test_sundae_v4_cl_mainnet import _pool as _scoop_pool

LEDGER_MAX = 2**64 - 1

# -- the eager reference, frozen -------------------------------------------------


def _ref_plan(  # noqa: C901, PLR0912, PLR0913, PLR0915
    ladder: Ladder,
    a: int,
    b: int,
    dx: int,
    a_is_input: bool,
    resume: _Plan | None = None,
    start: Witness | None = None,
) -> _Plan:
    """The eager plan, resumed from a whole plan."""
    steps: list[math.BandedStep] = []
    marks: list[_Mark] = []
    left = dx
    guard = 2 * ladder.n + 2
    known: Witness | None = start
    seed: Witness | None = start
    memo: dict[tuple[int, int], Witness | None] = {}
    if start is not None:
        memo[a, b] = start
    if resume is not None:
        for step, mark in zip(resume.steps, resume.marks):
            if left <= step.amount_in:
                break
            steps.append(step)
            marks.append(mark)
            left -= step.amount_in
            a, b = math._moved(a, b, a_is_input, step.amount_in, step.amount_out)
        if marks:
            known, guard, seed = marks[-1].after, marks[-1].guard, marks[-1].seed

    def lookup(a: int, b: int) -> Witness | None:
        nonlocal seed
        if (a, b) not in memo:
            found = math._seeded_witness(ladder, a, b, seed)
            memo[a, b] = found
            if found is not None:
                seed = found
        return memo[a, b]

    while left > 0:
        guard -= 1
        if guard == 0:
            break
        before, known = known, None
        if before is None:
            before = lookup(a, b)
            if before is None:
                break
        band = ladder.bands[before.band]
        cap = math._capacity(before, a_is_input)
        spend = math._fill(before, band, a_is_input, left, cap)
        got = math.band_output(before, band, a_is_input, spend) if spend > 0 else 0
        if got <= 0:
            break
        after_ab = math._moved(a, b, a_is_input, spend, got)
        k = (
            math._next_band(ladder, before.band, a_is_input)
            if spend < left
            else before.band
        )
        after = None
        if k is not None:
            after = math._witness_in_band(ladder, *after_ab, k, near=before.counter)
        if after is None:
            after = lookup(*after_ab)
        step = math.BandedStep(witness=before, amount_in=spend, amount_out=got)
        if after is None:
            return _Plan(tuple(steps), tuple(marks), (a, b), left, step)
        steps.append(step)
        marks.append(_Mark(after=after, guard=guard, seed=seed))
        left -= spend
        a, b = after_ab
        known = after
    return _Plan(tuple(steps), tuple(marks), (a, b), left)


class _Eager(NamedTuple):
    """A state and direction's whole plans: the ledger-max one and the starts'."""

    raw: _Plan
    starts: tuple[tuple[Witness, _Plan], ...]


def _ref_drain(
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    dx: int = LEDGER_MAX,
) -> _Eager:
    cold = find_witness(ladder, a, b)
    return _Eager(
        _ref_plan(ladder, a, b, dx, a_is_input),
        tuple(
            (witness, _ref_plan(ladder, a, b, dx, a_is_input, start=witness))
            for witness in tight_witnesses(ladder, a, b)
            if cold is None or witness.band != cold.band
        ),
    )


def _ref_least(  # noqa: PLR0913
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    dx: int,
    plan: _Plan,
    starts: tuple[tuple[Witness, _Plan], ...],
) -> _Plan:
    out_side = 1 if a_is_input else 0
    best, best_kept = plan, plan.reserves_after[out_side]
    for witness, drain in starts:
        other = _ref_plan(ladder, a, b, dx, a_is_input, drain, start=witness)
        if other.left == 0 and other.reserves_after[out_side] > best_kept:
            best, best_kept = other, other.reserves_after[out_side]
    return best


def _ref_fillable(  # noqa: PLR0913
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    amount: int,
    drain: _Plan,
) -> int:
    steps = drain.steps if drain.tail is None else (*drain.steps, drain.tail)
    if not steps:
        return 0

    def fills(dx: int) -> bool:
        return _ref_plan(ladder, a, b, dx, a_is_input, drain).left == 0

    dx = min(amount, sum(step.amount_in for step in steps))
    for _ in range(math._DESCENT):
        if dx <= 0:
            return 0
        plan = _ref_plan(ladder, a, b, dx, a_is_input, drain)
        if plan.left == 0:
            return dx
        dx = math._below_unfilled(ladder, a_is_input, plan, dx)
    if dx <= 0:
        return 0
    if fills(dx):
        return dx
    hi, gap = dx, 1
    while dx - gap > 0 and not fills(dx - gap):
        hi, gap = dx - gap, gap * 2
    lo = max(dx - gap, 0)
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fills(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _ref_result(
    a: int,
    b: int,
    a_is_input: bool,
    dx: int,
    plan: _Plan,
    edge_state: bool,
) -> BandedQuote:
    a1, b1 = plan.reserves_after
    return BandedQuote(
        amount_out=(b - b1) if a_is_input else (a - a1),
        spent=dx - plan.left,
        bands=tuple(step.witness.band for step in plan.steps),
        reserves_after=(a1, b1),
        steps=plan.steps,
        edge_state=edge_state,
    )


def ref_quote(  # noqa: PLR0913
    ladder: Ladder,
    a: int,
    b: int,
    dx: int,
    a_is_input: bool,
    eager: _Eager,
) -> BandedQuote:
    """The eager ``banded_quote``, read off ``eager`` below the ledger max."""
    if dx <= 0 or find_witness(ladder, a, b) is None:
        return BandedQuote(amount_out=0, spent=0, bands=(), reserves_after=(a, b))
    if dx >= LEDGER_MAX:
        eager = _ref_drain(ladder, a, b, a_is_input, dx)
    else:
        plan = _ref_plan(ladder, a, b, dx, a_is_input, eager.raw)
        if plan.left == 0:
            least = _ref_least(ladder, a, b, a_is_input, dx, plan, eager.starts)
            return _ref_result(a, b, a_is_input, dx, least, bool(eager.starts))
    fill = _ref_fillable(ladder, a, b, a_is_input, dx, eager.raw)
    plan = _ref_plan(ladder, a, b, fill, a_is_input, eager.raw)
    if fill > 0 and plan.left == 0:
        plan = _ref_least(ladder, a, b, a_is_input, fill, plan, eager.starts)
    return _ref_result(a, b, a_is_input, fill, plan, bool(eager.starts))


def ref_fillable(  # noqa: PLR0913
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    amount: int,
    eager: _Eager,
) -> int:
    """The eager ``fillable_input``, read off ``eager``."""
    if amount <= 0 or find_witness(ladder, a, b) is None:
        return 0
    return _ref_fillable(ladder, a, b, a_is_input, amount, eager.raw)


# -- the four reads ----------------------------------------------------------------

Reads = tuple[BandedQuote, int, int, tuple[int, int | None]]
"""The quote, the largest offer that fills, the curve, and the fill with its quote."""


class _Case(NamedTuple):
    ladder: Ladder
    a: int
    b: int
    a_is_input: bool


def _out(quote: BandedQuote, x: int) -> int:
    """``get_amount_out``: the output when the whole offer fills, else zero."""
    return quote.amount_out if quote.spent == x else 0


def _reads(
    case: _Case,
    x: int,
    quote: Callable[[int], BandedQuote],
    fillable: Callable[[int], int],
) -> Reads:
    """Quote, Fillable, Curve and the fused fill-and-quote of ``x``."""
    q = quote(x)
    fill = fillable(x)
    curve = _out(quote(fill), fill) if fill > 0 else 0
    fused_fill = fillable(x)
    fused = (
        fused_fill,
        _out(quote(fused_fill), fused_fill) if fused_fill > 0 else None,
    )
    return (q, fill, curve, fused)


def ref_reads(case: _Case, eager: _Eager, x: int) -> Reads:
    ladder, a, b, a_is_input = case
    return _reads(
        case,
        x,
        lambda dx: ref_quote(ladder, a, b, dx, a_is_input, eager),
        lambda dx: ref_fillable(ladder, a, b, a_is_input, dx, eager),
    )


def lazy_reads(case: _Case, drain: BandedDrain | BandedQuote | None, x: int) -> Reads:
    ladder, a, b, a_is_input = case
    return _reads(
        case,
        x,
        lambda dx: banded_quote(ladder, a, b, dx, a_is_input, drain=drain),
        lambda dx: fillable_input(ladder, a, b, a_is_input, dx, drain=drain),
    )


# -- states ------------------------------------------------------------------------


def _moved(ladder: Ladder, a: int, b: int, rng: random.Random) -> list[tuple[int, int]]:
    """The state after a trade of 1% to 10% of a reserve, each way."""
    states = []
    for a_is_input, reserve in ((True, a), (False, b)):
        dx = max(1, reserve * rng.randint(1, 10) // 100)
        quote = banded_quote(ladder, a, b, dx, a_is_input)
        if quote.spent > 0:
            states.append(quote.reserves_after)
    return states


def _named_states() -> list[tuple[Ladder, tuple[int, int]]]:
    states = [
        (Ladder.from_shape(**DROP_LADDER), DROP_STATE),
        (Ladder.from_shape(**CS_BIN), CS_BIN_STATE),
        (Ladder.from_shape(**SLIVER_LADDER), SLIVER_STATE),
        (Ladder.from_shape(**FLICKER_LADDER), FLICKER_STATE),
        (Ladder.from_shape(**DUST_EDGE_LADDER), DUST_EDGE_STATE),
        (even_ladder(8), EDGE_STATE),
        (mainnet_ladder(), LIVE),
    ]
    for scoop in SCOOPS:
        pool = _scoop_pool(scoop)
        states.append((pool.ladder, pool._ab()))
    return states


@pytest.fixture(scope="module")
def _network() -> Iterator[None]:
    SundaeV4Vault.select_network("mainnet")
    SundaeV4Vault.clear_config_cache()
    try:
        yield
    finally:
        SundaeV4Vault.clear_config_cache()


@pytest.fixture(scope="module")
def cases(_network: None) -> list[tuple[_Case, _Eager]]:
    """Every case in both directions, with its eager reference drain."""
    rng = random.Random(20261206)
    base = [(ladder, state) for _, ladder, state in random_cases(20261206, 24)]
    base += edge_cases(20261207, 12)
    base += _named_states()
    states = []
    for ladder, (a, b) in base:
        states.append((ladder, (a, b)))
        states += [(ladder, moved) for moved in _moved(ladder, a, b, rng)]
    out = []
    for ladder, (a, b) in states:
        for a_is_input in (True, False):
            case = _Case(ladder, a, b, a_is_input)
            out.append((case, _ref_drain(ladder, a, b, a_is_input)))
    return out


def _amounts(eager: _Eager, rng: random.Random, spent: int) -> list[int]:
    """Dust, every ledger-max step's end and the tail's, around the largest offer
    that fills, and a few at random."""
    ends = list(accumulate(step.amount_in for step in eager.raw.steps))
    if eager.raw.tail is not None:
        ends.append((ends[-1] if ends else 0) + eager.raw.tail.amount_in)
    xs = {0, 1, 2, 3, spent - 1, spent, spent + 1, LEDGER_MAX - 1}
    xs.update(end + d for end in ends for d in (-1, 0, 1))
    xs.update(rng.randint(1, max(1, 2 * spent)) for _ in range(6))
    return sorted(x for x in xs if 0 <= x < LEDGER_MAX)


# -- the walk ----------------------------------------------------------------------


def _pieces(plan: math._LazyPlan, rng: random.Random) -> None:
    """Walk ``plan`` in random pieces, asking for steps out of order."""
    for _ in range(6):
        plan.pair(rng.randint(0, 2 * len(plan.walked) + 2))
    plan.reach(rng.randint(1, 10**12))


def test_the_walk_taken_in_pieces_is_the_walk_taken_at_once(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    """Every step, mark and end of a lazily walked plan, the ledger-max plan's and
    each start's, equals the eager plan's, however the walk was split."""
    rng = random.Random(1)
    starts = 0
    for case, eager in cases:
        drain = BandedDrain(*case)
        _pieces(drain.raw, rng)
        assert drain.raw.whole() == eager.raw
        assert drain.raw.walked == tuple(zip(eager.raw.steps, eager.raw.marks))
        lazy_starts = drain.starts()
        assert [w for w, _ in lazy_starts] == [w for w, _ in eager.starts]
        for (_, lazy), (_, whole) in zip(lazy_starts, eager.starts):
            _pieces(lazy, rng)
            assert lazy.whole() == whole
            starts += 1
    assert starts > 20


def test_reach_is_the_offer_capped_at_the_whole_plan(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    rng = random.Random(2)
    for case, eager in cases:
        steps = (
            *eager.raw.steps,
            *(() if eager.raw.tail is None else (eager.raw.tail,)),
        )
        total = sum(step.amount_in for step in steps)
        for amount in {
            0,
            1,
            total - 1,
            total,
            total + 1,
            rng.randint(1, 2 * total + 1),
        }:
            assert BandedDrain(*case).raw.reach(amount) == min(amount, total)


# -- the reads ---------------------------------------------------------------------


def test_every_read_on_a_fresh_drain_equals_the_eager_reference(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    """Each read on its own fresh drain (the least walking) and without a drain."""
    rng = random.Random(3)
    compared = 0
    for case, eager in cases:
        spent = ref_quote(*case[:3], LEDGER_MAX, case.a_is_input, eager).spent
        xs = _amounts(eager, rng, spent)
        for x in rng.sample(xs, min(6, len(xs))):
            want = ref_reads(case, eager, x)
            assert lazy_reads(case, BandedDrain(*case), x) == want, (case, x)
            assert lazy_reads(case, None, x) == want, (case, x)
            compared += 1
    assert compared > 300


def test_every_read_on_one_shared_drain_equals_the_eager_reference(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    """Every read on one drain read in a random order, then its ledger-max quote,
    which reads off the walk the reads left; and every read again through that
    quote."""
    rng = random.Random(4)
    compared = 0
    for case, eager in cases:
        ladder, a, b, a_is_input = case
        drain_quote = ref_quote(ladder, a, b, LEDGER_MAX, a_is_input, eager)
        xs = _amounts(eager, rng, drain_quote.spent)
        rng.shuffle(xs)
        want = {x: ref_reads(case, eager, x) for x in xs}
        drain = BandedDrain(*case)
        for x in xs:
            assert lazy_reads(case, drain, x) == want[x], (case, x)
            compared += 1
        carried = banded_quote(ladder, a, b, LEDGER_MAX, a_is_input, drain=drain)
        assert carried == drain_quote
        assert carried is drain.quote()
        assert banded_quote(ladder, a, b, LEDGER_MAX, a_is_input) == drain_quote
        for x in xs:
            assert lazy_reads(case, carried, x) == want[x], (case, x)
    assert compared > 1_500


def test_the_ledger_max_quote_derived_first_reads_the_same(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    """Deriving the ledger-max quote before any read (the whole walk first) and
    then reading gives the reference reads."""
    rng = random.Random(5)
    for case, eager in cases:
        ladder, a, b, a_is_input = case
        drain = BandedDrain(*case)
        whole = drain.quote()
        assert drain.raw.end is not None or whole.spent == 0
        xs = _amounts(eager, rng, whole.spent)
        for x in rng.sample(xs, min(4, len(xs))):
            assert lazy_reads(case, drain, x) == ref_reads(case, eager, x)


def test_an_unpriceable_state_reads_zero(cases: list[tuple[_Case, _Eager]]) -> None:
    ladder = cases[0][0].ladder
    for a_is_input in (True, False):
        case = _Case(ladder, 0, 0, a_is_input)
        drain = BandedDrain(*case)
        quote = drain.quote()
        assert (quote.amount_out, quote.spent, quote._drain) == (0, 0, None)
        for x in (1, 10**6, LEDGER_MAX):
            got = banded_quote(ladder, 0, 0, x, a_is_input, drain=drain)
            assert (got.amount_out, got.spent) == (0, 0)
            assert fillable_input(ladder, 0, 0, a_is_input, x, drain=drain) == 0


# -- how far a read walks ----------------------------------------------------------


def test_a_read_walks_only_the_steps_it_reaches(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    """Off a band edge a quote or fill of an offer inside step ``j`` of the
    ledger-max plan walks steps ``0..j`` and no further, and no other start's
    plan."""
    checked = 0
    for case, eager in cases:
        steps = eager.raw.steps
        if eager.starts or len(steps) < 3:
            continue
        ends = list(accumulate(step.amount_in for step in steps))
        for j in range(len(steps) - 1):
            x = ends[j] - steps[j].amount_in // 2
            if ref_quote(*case[:3], x, case.a_is_input, eager).spent != x:
                continue
            for read in (banded_quote, fillable_input):
                drain = BandedDrain(*case)
                if read is banded_quote:
                    read(*case[:3], x, case.a_is_input, drain=drain)
                else:
                    read(*case, x, drain=drain)
                assert len(drain.raw.walked) == j + 1, (case, j)
                assert drain.raw.end is None
                assert drain._quote is None
                checked += 1
    assert checked > 50


# -- sharing, copying ----------------------------------------------------------------


def test_threads_sharing_a_drain_read_the_reference(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    """Several threads read one drain at once, each through the offers in its own
    order; every read equals the reference."""
    picked = [(case, eager) for case, eager in cases if len(eager.raw.steps) >= 3][:6]
    assert picked
    rng = random.Random(6)
    errors: list[BaseException] = []
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for case, eager in picked:
            spent = ref_quote(*case[:3], LEDGER_MAX, case.a_is_input, eager).spent
            xs = _amounts(eager, rng, spent)
            want = {x: ref_reads(case, eager, x) for x in xs}
            drain = BandedDrain(*case)

            def run(seed: int, drain: BandedDrain = drain, xs: list = xs) -> None:
                order = random.Random(seed).sample(xs, len(xs))
                try:
                    for x in order:
                        assert lazy_reads(case, drain, x) == want[x]  # noqa: B023
                except BaseException as exc:  # noqa: BLE001 - reported below
                    errors.append(exc)

            threads = [threading.Thread(target=run, args=(s,)) for s in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert drain.raw.whole() == eager.raw
    finally:
        sys.setswitchinterval(interval)
    assert errors == []


_END = math._LazyPlan.__dict__["end"]
_MIN_STEPS = 3
_RACED = 8
_MIN_SPENT = 10
_SMALL_DRAINS = 12


class _EndedMidRead(math._LazyPlan):
    """A plan another reader walks to its end at the first read of ``end``, once armed.

    In :meth:`~math._LazyPlan.pair` that read follows the read of ``walked``.
    """

    __slots__ = ("armed",)

    def __init__(self, case: _Case) -> None:
        super().__init__(case.ladder, case.a, case.b, LEDGER_MAX, case.a_is_input)
        self.armed = False

    @property
    def end(self) -> _Plan | None:
        if self.armed:
            self.armed = False
            self.whole()
        return _END.__get__(self)

    @end.setter
    def end(self, value: _Plan | None) -> None:
        _END.__set__(self, value)


def test_a_walk_ended_between_a_readers_reads_is_read_whole(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    """A reader that finds the walk ended by another reads every step.

    The walk ends after the reader read ``walked``; its reach and fill still
    equal the reference.
    """
    checked = 0
    for case, eager in cases:
        if len(eager.raw.steps) < _MIN_STEPS:
            continue
        steps = (
            *eager.raw.steps,
            *(() if eager.raw.tail is None else (eager.raw.tail,)),
        )
        total = sum(step.amount_in for step in steps)
        plan = _EndedMidRead(case)
        plan.pair(0)
        plan.armed = True
        assert plan.reach(LEDGER_MAX - 1) == min(LEDGER_MAX - 1, total), case
        assert not plan.armed
        drain = BandedDrain(*case)
        drain.raw = _EndedMidRead(case)
        drain.raw.pair(0)
        drain.raw.armed = True
        got = fillable_input(*case, LEDGER_MAX - 1, drain=drain)
        assert got == ref_fillable(*case, LEDGER_MAX - 1, eager), case
        checked += 1
        if checked == _RACED:
            break
    assert checked == _RACED


def test_a_drain_of_an_offer_below_the_ledger_max_reads_as_no_drain(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    """A drain built for a smaller offer is not read.

    Every read, above its offer or not, equals the reference, and its plan stays
    unwalked.
    """
    checked = 0
    for case, eager in cases:
        spent = ref_quote(*case[:3], LEDGER_MAX, case.a_is_input, eager).spent
        if spent < _MIN_SPENT:
            continue
        small = BandedDrain(*case, offer=spent // 3)
        for x in (spent // 4, spent // 2, LEDGER_MAX - 1):
            assert lazy_reads(case, small, x) == ref_reads(case, eager, x), (case, x)
        assert small.raw.walked == ()
        checked += 1
        if checked == _SMALL_DRAINS:
            break
    assert checked == _SMALL_DRAINS


def test_a_partly_walked_drain_copies_and_pickles(
    cases: list[tuple[_Case, _Eager]],
) -> None:
    rng = random.Random(7)
    for case, eager in cases[:20]:
        drain = BandedDrain(*case)
        if eager.raw.steps:
            drain.raw.pair(0)
        drain.starts()
        spent = ref_quote(*case[:3], LEDGER_MAX, case.a_is_input, eager).spent
        xs = _amounts(eager, rng, spent)
        for twin in (copy.deepcopy(drain), pickle.loads(pickle.dumps(drain))):
            assert twin.raw.walked == drain.raw.walked
            for x in rng.sample(xs, min(3, len(xs))):
                assert lazy_reads(case, twin, x) == ref_reads(case, eager, x)
            assert twin.raw.whole() == eager.raw


# -- the pool ----------------------------------------------------------------------


def test_a_pool_quotes_small_offers_without_its_ledger_max_quote(
    _network: None,
) -> None:
    """A pool's quotes and fills below the ledger max read its drain, not its
    ledger-max quote, and equal the reference."""
    for scoop in SCOOPS:
        pool = _scoop_pool(scoop)
        a, b = pool._ab()
        for unit_in, a_is_input in ((pool.asset_a, True), (pool.asset_b, False)):
            case = _Case(pool.ladder, a, b, a_is_input)
            eager = _ref_drain(*case)
            for x in (1, 1_000, 10**6):
                got = pool.quote(unit_in, x)
                assert got == ref_quote(pool.ladder, a, b, x, a_is_input, eager)
                assert pool.fillable_input(unit_in, x) == ref_fillable(
                    *case,
                    x,
                    eager,
                )
            assert ("drain", a_is_input) not in pool._cached()
            assert ("walk", a_is_input) in pool._cached()
            whole = pool.quote(unit_in, LEDGER_MAX)
            assert whole == ref_quote(pool.ladder, a, b, LEDGER_MAX, a_is_input, eager)
            assert whole._drain is pool._walk(a_is_input)
            out_unit = pool.asset_b if a_is_input else pool.asset_a
            want = max(1, whole.amount_out // 3)
            needed, _ = pool.get_amount_in(Assets(**{out_unit: want}), unit_in)
            assert pool.quote(unit_in, needed.quantity()).amount_out >= want
