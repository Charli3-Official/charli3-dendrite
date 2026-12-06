"""SundaeV4BandedCLPool: the cost of a quote, and that the faster paths change no result.

* ``get_amount_in`` off a band edge reads its answer from the ledger-max quote's
  steps and certifies it with two quotes (``_least_from_drain``); on a band edge,
  and whenever the read is not certified, it searches
  (``_searched_amount_in``). The read equals the search on random ladders, on
  band edges, on mainnet states and when the read is forced to fail; the output
  it relies on never decreases off a band edge.
* The pool keeps its per-state memos (witnesses, the ledger-max quote per
  direction, ``max_output``) for the last ``_MEMO_STATES`` reserve states, so
  moving the reserves away and back reads the earlier state's memos again. Every
  read equals a fresh pool's and a memo-less pool's, the memo stays bounded, and
  clones sharing it read correctly from several threads.
* ``banded_quote`` given a ledger-max ``drain`` that carries its plan skips the
  start state's witness search and equals ``banded_quote`` without one.
"""

from __future__ import annotations

import copy
import random
import sys
import threading
from collections.abc import Callable
from collections.abc import Iterator
from itertools import accumulate
from typing import Any

import pytest

from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dexs.amm import sundae_v4
from charli3_dendrite.dexs.amm import sundae_v4_banded_cl_math as math
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4BandedCLPool
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Vault
from charli3_dendrite.dexs.core.errors import InvalidPoolError

from tests.sundae_v4_bcl_ladders import edge_cases
from tests.sundae_v4_bcl_ladders import random_cases
from tests.sundae_v4_vault_factory import build_banded_cl_vault_utxo
from tests.test_sundae_v4_banded_cl_pool import _deployment
from tests.test_sundae_v4_cl_mainnet import SCOOPS
from tests.test_sundae_v4_cl_mainnet import A as JIMMIES
from tests.test_sundae_v4_cl_mainnet import B as SPRINKLES
from tests.test_sundae_v4_cl_mainnet import _pool as _scoop_pool

LEDGER_MAX = 2**64 - 1


@pytest.fixture(autouse=True)
def _mainnet() -> Iterator[None]:
    SundaeV4Vault.select_network("mainnet")
    SundaeV4Vault.clear_config_cache()
    try:
        yield
    finally:
        SundaeV4Vault.clear_config_cache()


@pytest.fixture()
def drain_reads(monkeypatch: pytest.MonkeyPatch) -> list[int | None]:
    """Every ``_least_from_drain`` result, in call order (``None``: not certified)."""
    results: list[int | None] = []
    real = SundaeV4BandedCLPool._least_from_drain

    def _recorded(
        self: SundaeV4BandedCLPool,
        in_unit: str,
        desired: int,
    ) -> int | None:
        least = real(self, in_unit, desired)
        results.append(least)
        return least

    monkeypatch.setattr(SundaeV4BandedCLPool, "_least_from_drain", _recorded)
    return results


def _ladder_pool(
    ladder: math.Ladder,
    reserves: tuple[int, int],
) -> SundaeV4BandedCLPool | None:
    """A synthetic vault pool over ``ladder``'s shape at ``reserves`` (``None``
    when an empty reserve leaves the vault without two assets)."""
    if min(reserves) <= 0:
        return None
    bands = ladder.bands
    values, config = build_banded_cl_vault_utxo(
        [(JIMMIES, reserves[0]), (SPRINKLES, reserves[1])],
        starts=[band.lo for band in bands],
        closing=bands[-1].hi,
        weights=[band.weight for band in bands],
        curves=[band.curve for band in bands],
        fee_buy=[band.fee_buy for band in bands],
        fee_sell=[band.fee_sell for band in bands],
        total_lp=10**9,
    )
    vault = SundaeV4Vault.model_validate(values)
    vault.supply_module_config(_deployment().banded_cl_hash, config)
    (pool,) = vault.pools()
    assert isinstance(pool, SundaeV4BandedCLPool)
    return pool


def _random_pools(seed: int, count: int) -> list[SundaeV4BandedCLPool]:
    pools = (
        _ladder_pool(ladder, state) for _, ladder, state in random_cases(seed, count)
    )
    return [pool for pool in pools if pool is not None]


def _edge_pools(seed: int, count: int) -> list[SundaeV4BandedCLPool]:
    pools = (_ladder_pool(ladder, state) for ladder, state in edge_cases(seed, count))
    return [pool for pool in pools if pool is not None]


def _other(pool: SundaeV4BandedCLPool, unit: str) -> str:
    return pool.asset_b if unit == pool.asset_a else pool.asset_a


def _asks(pool: SundaeV4BandedCLPool, unit_in: str, rng: random.Random) -> list[int]:
    """Outputs around every ledger-max step's end, dust, the largest deliverable
    output and a few at random."""
    top = pool.max_output(_other(pool, unit_in)) - 1
    ends = accumulate(step.amount_out for step in pool.quote(unit_in, LEDGER_MAX).steps)
    asks = {
        want
        for point in (0, *ends, top)
        for want in range(point - 2, point + 3)
        if 1 <= want <= top
    }
    if top >= 1:
        asks.update(rng.randint(1, top) for _ in range(4))
    return sorted(asks)


def _assert_amount_in_is_searched(pool: SundaeV4BandedCLPool, seed: int) -> int:
    """``get_amount_in`` equals ``_searched_amount_in`` on every ask of
    :func:`_asks` in both directions, and raises the same error one past the
    largest deliverable output; returns how many asks were compared."""
    rng = random.Random(seed)
    compared = 0
    for unit_in in (pool.asset_a, pool.asset_b):
        unit_out = _other(pool, unit_in)
        for want in _asks(pool, unit_in, rng):
            asset = Assets(**{unit_out: want})
            got = pool.get_amount_in(asset, unit_in)
            assert got == pool._searched_amount_in(asset, unit_in), (
                pool._ab(),
                unit_in,
                want,
            )
            compared += 1
        past = Assets(**{unit_out: pool.max_output(unit_out)})
        with pytest.raises(InvalidPoolError) as read:
            pool.get_amount_in(past, unit_in)
        with pytest.raises(InvalidPoolError) as searched:
            pool._searched_amount_in(past, unit_in)
        assert str(read.value) == str(searched.value)
    return compared


# -- get_amount_in: the certified read equals the search --------------------------


def test_the_search_is_the_two_asset_search_then_the_part_that_fills() -> None:
    """``_searched_amount_in`` is the two-asset pools' galloping search, stepped
    down to the part of its answer that fills."""
    for pool in [_scoop_pool(SCOOPS[-1]), *_random_pools(seed=20261201, count=10)]:
        base = super(SundaeV4BandedCLPool, pool)
        rng = random.Random(0)
        for unit_in in (pool.asset_a, pool.asset_b):
            unit_out = _other(pool, unit_in)
            for want in _asks(pool, unit_in, rng):
                asset = Assets(**{unit_out: want})
                needed, impact = base.get_amount_in(asset, unit_in)
                spent = pool.quote(unit_in, needed.quantity()).spent
                if spent != needed.quantity():
                    p_in, p_out = pool.price(unit_in, unit_out)
                    needed = Assets(**{unit_in: spent})
                    impact = 1.0 - (want * p_out) / (spent * p_in)
                assert pool._searched_amount_in(asset, unit_in) == (needed, impact)


def test_get_amount_in_is_the_search_on_random_ladders(
    drain_reads: list[int | None],
) -> None:
    """Off a band edge every ask is read from the drain and certified; on an edge
    (a random state can land on one) the read never runs."""
    compared = off_edge = 0
    for i, pool in enumerate(_random_pools(seed=20261202, count=50)):
        before = len(drain_reads)
        asks = _assert_amount_in_is_searched(pool, i)
        compared += asks
        if pool.edge_state:
            assert len(drain_reads) == before
        else:
            assert len(drain_reads) == before + asks
            off_edge += 1
    assert compared > 500
    assert off_edge > 40
    assert None not in drain_reads


def test_get_amount_in_on_a_band_edge_is_the_search(
    drain_reads: list[int | None],
) -> None:
    """Every band-edge state takes the search: the drain read never runs there."""
    compared = 0
    for i, pool in enumerate(_edge_pools(seed=20261203, count=30)):
        assert pool.edge_state
        compared += _assert_amount_in_is_searched(pool, i)
    assert compared > 100
    assert drain_reads == []


@pytest.mark.parametrize("scoop", SCOOPS, ids=lambda s: s["label"])
def test_get_amount_in_is_the_search_on_every_mainnet_state(
    scoop: dict,
    drain_reads: list[int | None],
) -> None:
    pool = _scoop_pool(scoop)
    compared = _assert_amount_in_is_searched(pool, 7)
    assert compared > 20
    if pool.edge_state:
        assert drain_reads == []
    else:
        assert len(drain_reads) == compared
        assert None not in drain_reads


def _skewed(skew: Callable[[int], int]) -> Callable[..., int]:
    real = math.band_output

    def _band_output(*args: Any) -> int:
        return max(0, skew(real(*args)))

    return _band_output


@pytest.mark.parametrize(
    "skew",
    [
        lambda out: 0,
        lambda out: out - 1,
        lambda out: out // 2,
        lambda out: out + 1,
        lambda out: 2 * out + 1,
    ],
    ids=["nothing", "one-less", "half", "one-more", "double"],
)
def test_a_read_that_is_not_certified_falls_back_to_the_search(
    monkeypatch: pytest.MonkeyPatch,
    drain_reads: list[int | None],
    skew: Callable[[int], int],
) -> None:
    """A drain read whose candidate is wrong fails its certificate, and
    ``get_amount_in`` then returns the search's answer."""
    pools = [_scoop_pool(SCOOPS[-1]), *_random_pools(seed=20261205, count=15)]
    pools = [pool for pool in pools if not pool.edge_state]
    expected = {}
    for i, pool in enumerate(pools):
        rng = random.Random(i)
        for unit_in in (pool.asset_a, pool.asset_b):
            for want in _asks(pool, unit_in, rng):
                asset = Assets(**{_other(pool, unit_in): want})
                expected[i, unit_in, want] = pool._searched_amount_in(asset, unit_in)
    monkeypatch.setattr(sundae_v4, "band_output", _skewed(skew))
    for (i, unit_in, want), searched in expected.items():
        pool = pools[i]
        asset = Assets(**{_other(pool, unit_in): want})
        assert pool.get_amount_in(asset, unit_in) == searched, (i, unit_in, want)
    assert len(drain_reads) == len(expected)
    assert drain_reads.count(None) > len(expected) // 10


def test_a_certified_read_is_the_least_offer_that_reaches_the_output() -> None:
    """The certificate itself: the read fills, reaches the output, and one unit
    less does not reach it."""
    certified = 0
    for pool in [_scoop_pool(SCOOPS[-1]), *_random_pools(seed=20261206, count=20)]:
        if pool.edge_state:
            continue
        rng = random.Random(certified)
        for unit_in in (pool.asset_a, pool.asset_b):
            unit_out = _other(pool, unit_in)
            for want in _asks(pool, unit_in, rng):
                least = pool._least_from_drain(unit_in, want)
                assert least is not None
                quote = pool.quote(unit_in, least)
                assert quote.spent == least
                assert quote.amount_out >= want
                assert pool._takes(unit_in, unit_out, least - 1) < want
                certified += 1
    assert certified > 200


def _probes(pool: SundaeV4BandedCLPool, unit_in: str, rng: random.Random) -> list[int]:
    """Dust offers, offers around every ledger-max step's end and the largest
    offer that fills, and a few at random."""
    drain = pool.quote(unit_in, LEDGER_MAX)
    ends = list(accumulate(step.amount_in for step in drain.steps))
    xs = set(range(1, 65))
    for end in [*ends, drain.spent]:
        xs.update(range(max(1, end - 3), end + 4))
    xs.update(rng.randint(1, max(1, drain.spent)) for _ in range(16))
    return sorted(xs)


def test_off_a_band_edge_the_output_never_decreases_as_the_offer_grows() -> None:
    """The premise under which the certified read is the search's answer:
    ``_takes`` is non-decreasing off a band edge, checked at dust, around every
    band crossing of the ledger-max quote and past the largest offer that
    fills, in both directions."""
    checked = 0
    pools = [*(_scoop_pool(scoop) for scoop in SCOOPS)]
    pools += _random_pools(seed=20261207, count=40)
    for i, pool in enumerate(pools):
        if pool.edge_state:
            continue
        rng = random.Random(i)
        for unit_in in (pool.asset_a, pool.asset_b):
            unit_out = _other(pool, unit_in)
            for x in _probes(pool, unit_in, rng):
                here = pool._takes(unit_in, unit_out, x)
                assert pool._takes(unit_in, unit_out, x + 1) >= here, (
                    pool._ab(),
                    unit_in,
                    x,
                )
                checked += 1
    assert checked > 5_000


def test_off_an_edge_get_amount_in_quotes_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A certified drain read costs the quote of its answer and of one less."""
    pool = _scoop_pool(SCOOPS[-1])
    assert not pool.edge_state
    want = pool.max_output(SPRINKLES) // 3
    pool.quote(JIMMIES, LEDGER_MAX)
    calls = []
    real = sundae_v4.banded_quote

    def _counted(*args: object, **kwargs: object) -> math.BandedQuote:
        calls.append(args[3])
        return real(*args, **kwargs)

    monkeypatch.setattr(sundae_v4, "banded_quote", _counted)
    needed = pool.get_amount_in(Assets(**{SPRINKLES: want}), JIMMIES)[0].quantity()
    assert calls == [needed, needed - 1]


# -- the per-state memos ---------------------------------------------------------


def _reads(pool: SundaeV4BandedCLPool, xs: list[int]) -> list[object]:
    out: list[object] = [pool.witness(), pool.tight_witnesses(), pool.edge_state]
    for unit_in in (pool.asset_a, pool.asset_b):
        unit_out = _other(pool, unit_in)
        cap = pool.max_output(unit_out)
        out += [
            pool.witness(unit_in == pool.asset_a),
            cap,
            pool.price(unit_in, unit_out),
            pool.quote(unit_in, LEDGER_MAX),
        ]
        out += [pool.quote(unit_in, x) for x in xs]
        out += [pool.fillable_input(unit_in, x) for x in xs]
        out += [
            pool.get_amount_in(Assets(**{unit_out: want}), unit_in)
            for want in (1, cap // 7, cap // 2, cap - 1)
            if want >= 1
        ]
    return out


def _states(pool: SundaeV4BandedCLPool) -> list[tuple[int, int]]:
    a, b = pool._ab()
    return [(a + k * 10_007, b - k * 9_973) for k in range(6)]


def _set(pool: SundaeV4BandedCLPool, state: tuple[int, int]) -> None:
    pool.reserves.root[pool.asset_a], pool.reserves.root[pool.asset_b] = state


def _toggled_reads(pool: SundaeV4BandedCLPool) -> list[list[object]]:
    """The reads of :func:`_reads` while the reserves toggle among
    :func:`_states` in a seeded order."""
    states = _states(pool)
    rng = random.Random(1)
    reads = []
    for _ in range(3):
        for state in rng.sample(states, len(states)):
            _set(pool, state)
            reads.append(_reads(pool, [1, 1_000, 10**6, 10**8]))
    return reads


def test_reads_are_those_of_a_pool_without_memos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toggling the reserves among several states reads the same with the
    per-state memos as with every memo discarded after each read."""
    remembered = _toggled_reads(_scoop_pool(SCOOPS[-1]))
    monkeypatch.setattr(SundaeV4BandedCLPool, "_cached", lambda self: {})
    assert _toggled_reads(_scoop_pool(SCOOPS[-1])) == remembered


def test_moving_away_and_back_reads_as_a_fresh_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toggling the reserves among several states: every read equals a fresh
    pool's at that state, and each state's ledger-max quote is built once per
    direction."""
    pool = _scoop_pool(SCOOPS[-1])
    states = _states(pool)
    fresh = {}
    for state in states:
        other = _scoop_pool(SCOOPS[-1])
        _set(other, state)
        fresh[state] = _reads(other, [1, 1_000, 10**6, 10**8])
    builds: list[tuple[int, int, bool]] = []
    real = sundae_v4.banded_quote

    def _counted(*args: object, **kwargs: object) -> math.BandedQuote:
        if args[3] == LEDGER_MAX:
            builds.append((args[1], args[2], args[4]))
        return real(*args, **kwargs)

    monkeypatch.setattr(sundae_v4, "banded_quote", _counted)
    rng = random.Random(1)
    for _ in range(4):
        for state in rng.sample(states, len(states)):
            _set(pool, state)
            assert _reads(pool, [1, 1_000, 10**6, 10**8]) == fresh[state]
    assert sorted(builds) == sorted(
        {(a, b, d) for a, b in states for d in (True, False)}
    )


def test_the_memo_keeps_the_states_read_last() -> None:
    """At most ``_MEMO_STATES`` states are kept; reading a kept state again keeps
    it, and the state read least recently is the one dropped."""
    pool = _scoop_pool(SCOOPS[-1])
    a, b = pool._ab()
    keep = sundae_v4._MEMO_STATES
    for k in range(keep + 5):
        _set(pool, (a + k, b))
        pool.witness()
    assert pool._memo is not None
    states = pool._memo[1]
    assert list(states) == [(a + k, b) for k in range(5, keep + 5)]
    _set(pool, (a + 5, b))
    pool.witness()
    _set(pool, (a - 1, b))
    pool.witness()
    assert len(states) == keep
    assert (a + 5, b) in states
    assert (a + 6, b) not in states
    assert next(reversed(states)) == (a - 1, b)


def test_another_ladder_does_not_read_the_memo() -> None:
    """A copy of a pool given another ladder starts its memo afresh and reads as
    a pool over that ladder; the original keeps its own."""
    (_, first, state), (_, second, _) = random_cases(seed=20261208, count=2)
    pool = _ladder_pool(first, state)
    assert pool is not None
    before = _reads(pool, [1, 10**6])
    other = _ladder_pool(second, state)
    assert other is not None
    clone = pool.model_copy(update={"ladder": second})
    assert clone.quote(clone.asset_a, 10**6) == other.quote(other.asset_a, 10**6)
    assert clone.max_output(clone.asset_b) == other.max_output(other.asset_b)
    assert _reads(pool, [1, 10**6]) == before


def test_clones_sharing_a_memo_read_from_several_threads() -> None:
    """Shallow copies of a pool share its memo. Reading them from several threads,
    each through more states than the memo keeps, raises nothing, keeps at most
    ``_MEMO_STATES`` states and reads each state as a fresh pool does."""
    pool = _scoop_pool(SCOOPS[-1])
    a, b = pool._ab()
    pool.witness()
    shared = pool._memo
    assert shared is not None
    states = [(a + k, b) for k in range(2 * sundae_v4._MEMO_STATES)]
    probe = states[: len(states) : 16]
    fresh = {}
    for state in probe:
        other = _scoop_pool(SCOOPS[-1])
        _set(other, state)
        fresh[state] = _reads(other, [1, 10**6])
    errors: list[BaseException] = []
    reads: dict[tuple[int, int], list[list[object]]] = {}

    def run(seed: int) -> None:
        clone = copy.copy(pool)
        clone.reserves = Assets(root=dict(pool.reserves.root))
        rng = random.Random(seed)
        try:
            for _ in range(3_000):
                state = rng.choice(states)
                clone.reserves.root[clone.asset_a] = state[0]
                clone._cached()
            for state in probe:
                clone.reserves.root[clone.asset_a] = state[0]
                reads.setdefault(state, []).append(_reads(clone, [1, 10**6]))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=run, args=(seed,)) for seed in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(interval)
    assert errors == []
    assert pool._memo is shared
    assert len(shared[1]) <= sundae_v4._MEMO_STATES
    assert sorted(reads) == sorted(probe)
    for state, got in reads.items():
        assert len(got) == len(threads)
        assert all(read == fresh[state] for read in got), state


def test_a_pool_with_memos_deep_copies() -> None:
    """A pool that has read states deep-copies (as builders copy pools) and the
    copy reads as the original."""
    pool = _scoop_pool(SCOOPS[-1])
    before = _reads(pool, [1, 10**6])
    for twin in (copy.deepcopy(pool), pool.model_copy(deep=True)):
        assert _reads(twin, [1, 10**6]) == before


# -- banded_quote with a ledger-max drain ----------------------------------------


def _drain_cases() -> list[tuple[math.Ladder, int, int]]:
    cases = [(ladder, a, b) for _, ladder, (a, b) in random_cases(20261204, 40)]
    cases += [(ladder, a, b) for ladder, (a, b) in edge_cases(20261209, 20)]
    for scoop in SCOOPS:
        pool = _scoop_pool(scoop)
        cases.append((pool.ladder, *pool._ab()))
    return cases


def test_a_drain_carried_quote_equals_a_fresh_quote() -> None:
    rng = random.Random(3)
    for ladder, a, b in _drain_cases():
        for a_is_input in (True, False):
            drain = math.banded_quote(ladder, a, b, LEDGER_MAX, a_is_input)
            ends = list(accumulate(step.amount_in for step in drain.steps))
            xs = {1, 2, max(1, drain.spent), drain.spent + 1, LEDGER_MAX}
            xs.update(end + d for end in ends for d in (-1, 0, 1) if end + d >= 1)
            xs.update(rng.randint(1, max(1, 2 * drain.spent)) for _ in range(4))
            for x in sorted(xs):
                assert math.banded_quote(
                    ladder,
                    a,
                    b,
                    x,
                    a_is_input,
                    drain=drain,
                ) == math.banded_quote(ladder, a, b, x, a_is_input)


def test_an_unpriceable_drain_still_quotes_zero() -> None:
    """An unpriceable state's ledger-max quote carries no plan, so a quote given
    it still finds no witness and quotes zero."""
    for _, ladder, _ in random_cases(seed=20261210, count=10):
        for a_is_input in (True, False):
            drain = math.banded_quote(ladder, 0, 0, LEDGER_MAX, a_is_input)
            assert drain._drain is None
            for x in (1, 10**6):
                quote = math.banded_quote(ladder, 0, 0, x, a_is_input, drain=drain)
                assert quote == math.banded_quote(ladder, 0, 0, x, a_is_input)
                assert (quote.amount_out, quote.spent) == (0, 0)


def test_a_drain_carrying_its_plan_skips_the_start_witness_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given a drain that carries its plan, the largest offer that fills, when it
    resumes that plan past its first step, never searches for the start state's
    witness; without the drain, the quote does."""
    searched: list[tuple[int, int]] = []
    real = math.find_witness

    def _recorded(ladder: math.Ladder, a: int, b: int) -> math.Witness | None:
        searched.append((a, b))
        return real(ladder, a, b)

    checked = 0
    for ladder, a, b in _drain_cases():
        for a_is_input in (True, False):
            drain = math.banded_quote(ladder, a, b, LEDGER_MAX, a_is_input)
            plan = None if drain._drain is None else drain._drain.raw.whole()
            x = drain.spent
            if plan is None or len(plan.steps) < 2 or x <= plan.steps[0].amount_in:
                continue
            monkeypatch.setattr(math, "find_witness", _recorded)
            searched.clear()
            carried = math.banded_quote(ladder, a, b, x, a_is_input, drain=drain)
            skipped = (a, b) not in searched
            searched.clear()
            fresh = math.banded_quote(ladder, a, b, x, a_is_input)
            monkeypatch.setattr(math, "find_witness", real)
            assert skipped
            assert (a, b) in searched
            assert carried == fresh
            assert carried.spent == x
            checked += 1
    assert checked > 20
