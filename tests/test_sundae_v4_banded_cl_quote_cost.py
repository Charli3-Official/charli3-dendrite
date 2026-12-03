"""SundaeV4BandedCLPool: the cost of a quote, and that the faster paths change no result.

* The pool keeps its per-state memos (witnesses, the ledger-max quote per
  direction, ``max_output``) for the last ``_MEMO_STATES`` reserve states, so
  moving the reserves away and back reads the earlier state's memos again. Every
  read equals a fresh pool's and a memo-less pool's, the memo stays bounded, and
  clones sharing it read correctly from several threads.
"""

from __future__ import annotations

import copy
import random
import sys
import threading
from collections.abc import Iterator

import pytest

from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dexs.amm import sundae_v4
from charli3_dendrite.dexs.amm import sundae_v4_banded_cl_math as math
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4BandedCLPool
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Vault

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


def _other(pool: SundaeV4BandedCLPool, unit: str) -> str:
    return pool.asset_b if unit == pool.asset_a else pool.asset_a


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
