"""Exact SundaeSwap V4 banded concentrated-liquidity math.

A banded pool is a ladder of contiguous sqrt-price bands (price = B per A). Each
band holds a share ``w_k / W`` of the liquidity and prices as a CL arc
(``curve == 0``) or a constant-sum bin (``curve == 1``). The pool stores only its
reserves; the witness ``(X, k)``, the ladder counter and the active band, is
derived from them by the band proof (:func:`is_witness`).

All values are integers. Outputs round down; the band fee, the prefix sums and
the index coefficients round up.

A swap is quoted as a sequence of in-band steps: each step fills its band up to
the band's holding of the output asset, the fee is charged per step, and a step
that crosses moves the remainder to the next band. A step that pays nothing ends
the plan: an offer fills only if every step pays and every state after a step has
a witness. A state on a band edge has a witness in more than one band, and the
chain state does not fix which one a trade starts from; there the quote is the
least that any start which fills pays (:func:`tight_witnesses`,
:attr:`BandedQuote.edge_state`).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field

TWO64 = 1 << 64
"""The ladder index's fixed-point denominator."""

CURVE_CL = 0
CURVE_CONSTANT_SUM = 1

_WITNESS_SCAN = 2
_SLACK = 4
_COUNTER_CEILING = 1 << 80
_LEDGER_MAX = (1 << 64) - 1
_DESCENT = 64
_PREFIX_MEMO = 4096
_PAIR = 2
_MISSING = object()

Edge = tuple[int, int]
"""A sqrt-price edge ``p / q`` as ``(p, q)``."""

Fee = tuple[int, int]
"""A fee rate ``num / den``."""


@dataclass(frozen=True)
class Band:
    """One band: its edges, weight, curve and fees.

    ``fee_sell`` applies when A is the input, ``fee_buy`` when B is.
    """

    lo: Edge
    hi: Edge
    weight: int
    curve: int
    fee_buy: Fee
    fee_sell: Fee

    @property
    def d(self) -> int:
        """``p_hi * q_lo - p_lo * q_hi``."""
        (p0, q0), (p1, q1) = self.lo, self.hi
        return p1 * q0 - p0 * q1

    def fee(self, a_is_input: bool) -> Fee:
        """The fee for a trade in this direction."""
        return self.fee_sell if a_is_input else self.fee_buy


@dataclass(frozen=True)
class BandState:
    """Band ``k`` at a counter: prefix sums, liquidity and saturation constants."""

    k: int
    ca: int
    cb: int
    liquidity: int
    a_sat: int
    b_sat: int


@dataclass(frozen=True)
class Witness:
    """A band proof solution ``(counter, band)`` and the band's own holdings."""

    counter: int
    band: int
    state: BandState
    ra: int
    rb: int


def _coefficients(band: Band, weight_total: int) -> tuple[int, int]:
    """Band saturation per unit counter, scaled by ``2**64``."""
    (p0, q0), (p1, q1) = band.lo, band.hi
    shared = band.weight * band.d * TWO64
    return (
        -(-shared // (weight_total * p0 * p1)),
        -(-shared // (weight_total * q0 * q1)),
    )


def build_index(bands: list[Band], weight_total: int) -> list[tuple[int, int]]:
    """The ladder index: cumulative saturation coefficients scaled by ``2**64``."""
    coefficients = [_coefficients(band, weight_total) for band in bands]
    ca = [c[0] for c in coefficients]
    cb = [c[1] for c in coefficients]
    return [(sum(ca[k + 1 :]), sum(cb[:k])) for k in range(len(bands))]


@dataclass(frozen=True)
class Ladder:
    """Bands, their total weight and the index rebuilt from them."""

    bands: tuple[Band, ...]
    weight_total: int
    index: tuple[tuple[int, int], ...]

    @classmethod
    def from_shape(
        cls,
        starts: list[Edge],
        closing: Edge,
        weights: list[int],
        curves: list[int],
        fees_buy: list[Fee],
        fees_sell: list[Fee],
        weight_total: int,
    ) -> Ladder:
        """A ladder from its config fields.

        Raises:
            ValueError: the fields do not describe a valid ladder.
        """
        n = len(starts)
        if n == 0:
            msg = "banded_cl: an empty ladder has no active band."
            raise ValueError(msg)
        if not (n == len(weights) == len(curves) == len(fees_buy) == len(fees_sell)):
            msg = "banded_cl: the band fields are not aligned."
            raise ValueError(msg)
        edges = [*starts, closing]
        for p, q in edges:
            if p <= 0 or q <= 0:
                msg = f"banded_cl: a sqrt-price edge {p}/{q} is not positive."
                raise ValueError(msg)
        bands: list[Band] = []
        for k in range(n):
            (p0, q0), (p1, q1) = edges[k], edges[k + 1]
            if not p0 * q1 < p1 * q0:
                msg = f"banded_cl: edges {p0}/{q0} and {p1}/{q1} are not increasing."
                raise ValueError(msg)
            if weights[k] < 1:
                msg = f"banded_cl: band {k} has weight {weights[k]} below one."
                raise ValueError(msg)
            if curves[k] not in (CURVE_CL, CURVE_CONSTANT_SUM):
                msg = f"banded_cl: band {k} has unknown curve tag {curves[k]}."
                raise ValueError(msg)
            for fee in (fees_buy[k], fees_sell[k]):
                if not (fee[1] > 0 and 0 <= fee[0] < fee[1]):
                    msg = f"banded_cl: band {k} fee {fee[0]}/{fee[1]} is not in [0, 1)."
                    raise ValueError(msg)
            bands.append(
                Band(
                    lo=edges[k],
                    hi=edges[k + 1],
                    weight=weights[k],
                    curve=curves[k],
                    fee_buy=fees_buy[k],
                    fee_sell=fees_sell[k],
                ),
            )
        if sum(weights) != weight_total:
            msg = (
                f"banded_cl: weight_total {weight_total} is not the weights' sum "
                f"{sum(weights)}."
            )
            raise ValueError(msg)
        return cls(
            bands=tuple(bands),
            weight_total=weight_total,
            index=tuple(build_index(bands, weight_total)),
        )

    @property
    def n(self) -> int:
        """The band count."""
        return len(self.bands)

    def __getstate__(self) -> dict[str, object]:
        """The fields, without the walk cache: copies and pickles start cold."""
        return {key: v for key, v in self.__dict__.items() if key != "_walk"}

    def at(self, counter: int, k: int) -> BandState:
        """Band ``k``'s state at ``counter``."""
        rows = _walk(self).rows
        if rows is None or not int is type(counter) is type(k):
            return self._at(counter, k)
        nia, nib, weight, _, _, _, _, _, _, _, _, d, den_a, den_b = rows[k]
        shared = weight * counter * d
        return BandState(
            k=k,
            ca=-((nia * counter) >> 64),
            cb=-((nib * counter) >> 64),
            liquidity=weight * counter // self.weight_total,
            a_sat=-(-shared // den_a),
            b_sat=-(-shared // den_b),
        )

    def _at(self, counter: int, k: int) -> BandState:
        band = self.bands[k]
        (p0, q0), (p1, q1) = band.lo, band.hi
        shared = band.weight * counter * band.d
        w_total = self.weight_total
        return BandState(
            k=k,
            ca=-(-self.index[k][0] * counter // TWO64),
            cb=-(-self.index[k][1] * counter // TWO64),
            liquidity=band.weight * counter // w_total,
            a_sat=-(-shared // (w_total * p0 * p1)),
            b_sat=-(-shared // (w_total * q0 * q1)),
        )


_Row = tuple[int, int, int, bool, int, int, int, int, int, int, int, int, int, int]
"""A band's walk constants.

``(-index_a, -index_b, weight, is_cl, p0, q0, p1, q1, p1*q0, p0*p1, q0*q1, d,
W*p0*p1, W*q0*q1)``.
"""


class _Walk:
    """A ladder's per-band constants for the counter walk, and its memos.

    ``rows`` is ``None`` unless the ladder is plain data (see :func:`_rows`); any
    other ladder walks the generic path. The fast paths also require every
    numeric argument to be exactly ``int`` (``int is type(x)``, so no ``bool`` or
    other subclass) and fall back to the generic path otherwise. ``prefix``
    memoises :func:`_prefix_end`: by ``(a, b, k, ceiling)`` where its end does
    not depend on the start, else by ``(a, b, k, start, ceiling)``.
    ``prefix_ok`` is whether every band's achievable counters form a prefix
    (:func:`_prefix_ok`). ``hint`` holds, per band, the last start-independent
    end found, where the next such search in that band from ``W`` starts.
    ``candidates`` holds the index's monotonicity and the band coefficients,
    ``last`` the candidate bands of the last ``(a, b)`` asked, and ``prunable``
    whether the ladder meets :func:`_candidate_bands`' premise. The walk is not
    part of the ladder's pickled or copied state.
    """

    __slots__ = (
        "candidates",
        "hint",
        "last",
        "prefix",
        "prefix_ok",
        "prunable",
        "rows",
    )

    def __init__(self, ladder: Ladder) -> None:
        self.rows = _rows(ladder)
        self.prefix: dict[tuple[int | None, ...], int | None] = {}
        self.candidates: tuple[bool, list[tuple[int, int]]] | None = None
        self.last: tuple[int, int, range | None] | None = None
        self.prunable: bool | None = None
        self.prefix_ok = self.rows is not None and _prefix_ok(self.rows)
        self.hint: list[int | None] = [None] * len(self.rows or ())


def _int_pair(value: object) -> bool:
    """Whether ``value`` is a tuple of exactly two exact ``int``."""
    return (
        tuple is type(value)
        and len(value) == _PAIR
        and int is type(value[0])
        and int is type(value[1])
    )


def _rows(ladder: Ladder) -> tuple[_Row, ...] | None:
    """The walk constants of a plain ladder, else ``None``.

    Plain: ``bands`` and ``index`` are tuples of equal length, every band is a
    :class:`Band`, every index entry and edge is a pair, every value is exactly
    ``int``, and the edges and weight total are positive.
    """
    bands, index, w_total = ladder.bands, ladder.index, ladder.weight_total
    if not (tuple is type(bands) is type(index) and int is type(w_total)):
        return None
    if w_total <= 0 or len(bands) != len(index):
        return None
    rows = []
    for band, entry in zip(bands, index):
        if Band is not type(band) or not (
            _int_pair(entry) and _int_pair(band.lo) and _int_pair(band.hi)
        ):
            return None
        (ia, ib), (p0, q0), (p1, q1) = entry, band.lo, band.hi
        weight, curve = band.weight, band.curve
        if not int is type(weight) is type(curve) or min(p0, q0, p1, q1) <= 0:
            return None
        rows.append(
            (
                -ia,
                -ib,
                weight,
                curve == CURVE_CL,
                p0,
                q0,
                p1,
                q1,
                p1 * q0,
                p0 * p1,
                q0 * q1,
                band.d,
                w_total * p0 * p1,
                w_total * q0 * q1,
            ),
        )
    return tuple(rows)


def _prefix_ok(rows: tuple[_Row, ...]) -> bool:
    """Whether every band's achievable counters form a prefix.

    True when every index entry, weight and ``d`` is non-negative, which every
    :meth:`Ladder.from_shape` ladder satisfies. Then, for any reserves ``(a, b)``
    and band ``k``, the counters ``c >= W`` at which :func:`achievable` holds are
    ``[W, E]`` for some ``E``, or none.

    Proof. As ``c`` grows, ``ra = a - ceil(ia*c / 2**64)`` and ``rb`` do not
    increase (``ia, ib >= 0``), and ``L = floor(w*c / W)`` does not decrease and
    stays non-negative (``w >= 0``). Suppose band ``k`` fails at ``c``; it is
    shown to fail at ``c + 1``. If ``ra`` or ``rb`` is negative at ``c``, it
    stays negative. Otherwise ``ra, rb >= 0`` and the curve residual ``g < 0``:

    * CL: ``g = ra*rb*p1q0 + L*X - L**2*d`` with ``X = ra*p0p1 + rb*q0q1``. With
      ``L >= 0``, ``g`` does not decrease in ``ra`` or ``rb`` while both are
      non-negative, so lowering them to their values at ``c + 1`` (both still
      non-negative, or the band fails there) keeps ``g < 0``. Then, at the
      lowered reserves, ``ra*rb*p1q0 >= 0`` and ``g < 0`` give ``L > 0`` and
      ``X < L*d``, so growing ``L`` by ``j > 0`` changes ``g`` by
      ``j*(X - (2L + j)*d) < 0``.
    * Constant sum: ``g = ra*p0p1 + rb*q0q1 - L*d`` does not increase.

    So once band ``k`` fails it fails at every larger counter. The witness test
    :func:`is_witness` is not monotone in the counter; this concerns
    :func:`achievable` alone.
    """
    return all(
        nia <= 0 and nib <= 0 and weight >= 0 and d >= 0
        for nia, nib, weight, _, _, _, _, _, _, _, _, d, _, _ in rows
    )


def _walk(ladder: Ladder) -> _Walk:
    """The ladder's :class:`_Walk`, built on first use."""
    walk = ladder.__dict__.get("_walk")
    if walk is None:
        walk = _Walk(ladder)
        object.__setattr__(ladder, "_walk", walk)
    return walk


def _holds(row: _Row, w_total: int, a: int, b: int) -> Callable[[int], bool]:
    """:func:`achievable` for one band and reserves, as a function of the counter."""
    nia, nib, weight, is_cl, p0, q0, p1, q1, p1q0, p0p1, q0q1, d, _, _ = row
    if is_cl:

        def cl(counter: int) -> bool:
            if counter < w_total:
                return False
            ra = a + ((nia * counter) >> 64)
            rb = b + ((nib * counter) >> 64)
            if ra < 0 or rb < 0:
                return False
            liquidity = weight * counter // w_total
            return (ra * p1 + liquidity * q1) * (rb * q0 + liquidity * p0) >= (
                liquidity * liquidity * p1q0
            )

        return cl

    def constant_sum(counter: int) -> bool:
        if counter < w_total:
            return False
        ra = a + ((nia * counter) >> 64)
        rb = b + ((nib * counter) >> 64)
        if ra < 0 or rb < 0:
            return False
        return ra * p0p1 + rb * q0q1 >= (weight * counter // w_total) * d

    return constant_sum


def curve_g(band: Band, ra: int, rb: int, liquidity: int) -> int:
    """The band's curve residual; non-negative when ``(ra, rb)`` is reachable."""
    (p0, q0), (p1, q1) = band.lo, band.hi
    if band.curve == CURVE_CL:
        return (ra * p1 + liquidity * q1) * (rb * q0 + liquidity * p0) - (
            liquidity * liquidity * p1 * q0
        )
    return ra * p0 * p1 + rb * q0 * q1 - liquidity * band.d


def achievable(ladder: Ladder, a: int, b: int, counter: int, k: int) -> bool:
    """P1, P2, P3 and P6 of the band proof."""
    if counter < ladder.weight_total:
        return False
    rows = _walk(ladder).rows
    if rows is not None and int is type(a) is type(b) is type(counter) is type(k):
        return _holds(rows[k], ladder.weight_total, a, b)(counter)
    state = ladder.at(counter, k)
    ra, rb = a - state.ca, b - state.cb
    if ra < 0 or rb < 0:
        return False
    return curve_g(ladder.bands[k], ra, rb, state.liquidity) >= 0


def is_witness(ladder: Ladder, a: int, b: int, counter: int, k: int) -> bool:
    """The full band proof P1-P7 for ``(counter, k)``."""
    if not achievable(ladder, a, b, counter, k):
        return False
    rows = _walk(ladder).rows
    if rows is not None and int is type(a) is type(b) is type(counter) is type(k):
        nia, nib, weight, _, _, _, _, _, _, _, _, d, den_a, den_b = rows[k]
        ra, rb = a + ((nia * counter) >> 64), b + ((nib * counter) >> 64)
        shared = weight * counter * d
        if ra > -(-shared // den_a) or rb > -(-shared // den_b):
            return False
        up = counter + 1
        return (
            curve_g(
                ladder.bands[k],
                a + ((nia * up) >> 64),
                b + ((nib * up) >> 64),
                weight * up // ladder.weight_total,
            )
            < 0
        )
    state = ladder.at(counter, k)
    if a - state.ca > state.a_sat or b - state.cb > state.b_sat:
        return False
    above = ladder.at(counter + 1, k)
    return curve_g(ladder.bands[k], a - above.ca, b - above.cb, above.liquidity) < 0


def _prefix_end(
    ladder: Ladder,
    a: int,
    b: int,
    k: int,
    start: int,
    ceiling: int | None = _COUNTER_CEILING,
) -> int | None:
    """The largest counter at which band ``k`` is achievable, or ``None``.

    The search starts at ``start`` and stops at ``ceiling``; ``None`` searches
    without one (see :func:`_prefix_search`). Results are memoised per ladder.

    When the ladder's achievable counters form a prefix ``[W, E]``
    (:func:`_prefix_ok`), ``start >= W``, and there is no ceiling or
    ``ceiling >= W`` and band ``k`` is not achievable at ``ceiling``, the result
    is ``E`` (``None`` for an empty prefix) from every such start. Under that
    guard the result is memoised without the start, it is ``None`` at once when
    band ``k`` is not achievable at ``W``, and a search from ``start == W``,
    which says nothing of where the end lies, starts instead at the band's last
    such end (:attr:`_Walk.hint`) when that lies above ``W`` and below
    ``ceiling``. Otherwise the search runs from ``start``, memoised with it.
    """
    walk = _walk(ladder)
    w_total = ladder.weight_total
    if (
        walk.rows is None
        or not int is type(a) is type(b) is type(k) is type(start)
        or not (ceiling is None or int is type(ceiling))
    ):
        return _prefix_search(
            lambda counter: achievable(ladder, a, b, counter, k),
            w_total,
            start,
            ceiling,
        )
    memo = walk.prefix
    free_ok = (
        walk.prefix_ok and w_total <= start and (ceiling is None or w_total <= ceiling)
    )
    # Written only when the guard held, so valid for any start at or above W.
    free = (a, b, k, ceiling)
    end = memo.get(free, _MISSING) if free_ok else _MISSING
    if end is not _MISSING:
        return end  # type: ignore[return-value]
    key: tuple[int | None, ...] = (a, b, k, start, ceiling)
    end = memo.get(key, _MISSING)
    if end is not _MISSING:
        return end  # type: ignore[return-value]
    holds = _holds(walk.rows[k], w_total, a, b)
    if free_ok and (ceiling is None or not holds(ceiling)):
        # The prefix is empty iff W fails; otherwise any start finds its end.
        if holds(w_total):
            hint = walk.hint[k]
            if (
                start == w_total
                and hint is not None
                and w_total < hint
                and (ceiling is None or hint < ceiling)
            ):
                start = hint
            end = _prefix_search(holds, w_total, start, ceiling)
            walk.hint[k] = end
        else:
            end = None
        key = free
    else:
        end = _prefix_search(holds, w_total, start, ceiling)
    if len(memo) >= _PREFIX_MEMO:
        memo.clear()
    memo[key] = end
    return end


def _prefix_search(
    holds: Callable[[int], bool],
    w_total: int,
    start: int,
    ceiling: int | None,
) -> int | None:
    """:func:`_prefix_end`'s gallop and bisection over ``holds``.

    Gallops up from ``start`` while ``holds``, or down towards ``w_total`` while
    not, then bisects the bracket. The upward gallop stops once its next probe
    reaches ``ceiling`` without testing that probe, so when ``holds`` is true up
    to ``ceiling - 1`` or beyond, the result is the probe less one, which depends
    on ``start``. When ``holds`` is false below ``w_total`` and a prefix
    ``[w_total, E]`` from it, ``start >= w_total``, and ``ceiling`` is ``None``
    or at least ``w_total`` with ``holds(ceiling)`` false, the result is ``E``
    from every such start (``None`` when the prefix is empty).
    """
    step = 1
    if holds(start):
        lo = start
        hi = lo + step
        while (ceiling is None or hi < ceiling) and holds(hi):
            lo, step = hi, step * 2
            hi = lo + step
    else:
        hi = start
        while True:
            lo = max(hi - step, w_total)
            if holds(lo):
                break
            if lo == w_total:
                return None
            hi, step = lo, step * 2
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if holds(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _witness_in_band(
    ladder: Ladder,
    a: int,
    b: int,
    k: int,
    near: int | None = None,
) -> Witness | None:
    """Band ``k``'s witness for ``(a, b)``; the search starts at ``near``.

    A band outside the candidate bands has no witness and is not searched
    (:func:`_outside_candidates`).
    """
    if _outside_candidates(ladder, a, b, k):
        return None
    w_total = ladder.weight_total
    start = w_total if near is None else max(near, w_total)
    end = _prefix_end(ladder, a, b, k, start)
    if end is None:
        return None
    for offset in range(_WITNESS_SCAN):
        for counter in (end,) if offset == 0 else (end + offset, end - offset):
            if counter >= w_total and is_witness(ladder, a, b, counter, k):
                state = ladder.at(counter, k)
                return Witness(
                    counter=counter,
                    band=k,
                    state=state,
                    ra=a - state.ca,
                    rb=b - state.cb,
                )
    return None


def _first_true(n: int, holds: Callable[[int], bool]) -> int:
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi) // 2
        if holds(mid):
            hi = mid
        else:
            lo = mid + 1
    return lo


def _candidate_bands(ladder: Ladder, a: int, b: int) -> range | None:
    """The bands whose counter bounds from P2-P5 overlap, or ``None``.

    ``None`` when the index is not monotone or no band qualifies. The result for
    the last ``(a, b)`` asked of a plain ladder is kept on its walk.

    Write ``A_k, B_k`` for ``index[k]``, ``S_k, T_k`` for band ``k``'s
    :func:`_coefficients` and ``s`` for ``_SLACK``. Band ``k`` is a candidate
    when ``(a - s)·B_k <= b·(A_k + S_k)`` (``a_under_b``) and
    ``(b - s)·A_k <= a·(B_k + T_k)`` (``b_under_a``).

    Every band with a witness for ``(a, b)`` is in the range when the ladder
    meets the premise of :func:`_prunable`: it is plain, every ``A_k, B_k, S_k,
    T_k >= 0``, ``A_k`` and ``A_k + S_k`` do not increase in ``k``, and ``B_k``
    and ``B_k + T_k`` do not decrease. Proof:

    - Bounds. Let ``(c, k)`` be a witness, so ``c >= W > 0``. With
      ``ca = ceil(A_k·c / 2^64)`` and ``cb = ceil(B_k·c / 2^64)``, P3 gives
      ``b >= cb >= B_k·c / 2^64`` and P4 gives ``a - ca <= a_sat =
      ceil(w·d·c / (W·p0·p1))``. ``S_k >= 2^64·w·d / (W·p0·p1)``, so
      ``a_sat <= ceil(S_k·c / 2^64)``, and the two ceilings give
      ``a - 2 < (A_k + S_k)·c / 2^64``.
    - ``a_under_b(k)``. If ``B_k = 0`` the left side is 0 and the right side is
      ``>= 0``, as ``b >= 0``. Otherwise ``c <= b·2^64 / B_k``, so
      ``(a - 2)·B_k < (A_k + S_k)·b``, and ``s >= 2``. P2 and P5 give
      ``b_under_a(k)`` the same way, with the sides exchanged.
    - Order. If ``a < 0`` or ``b < 0`` no band has a witness, since ``ca, cb >=
      0``. Otherwise ``(a - s)·B_k - b·(A_k + S_k)`` does not decrease in ``k``
      when ``a >= s``, and is never positive when ``a < s``: ``a_under_b`` holds
      on a prefix of the bands. Likewise ``b_under_a`` holds on a suffix. So the
      two bisections find exactly where they change, ``lo <= k < hi``, and a band
      outside ``[lo, hi)`` has no witness.
    """
    walk = _walk(ladder)
    cached = walk.rows is not None and int is type(a) is type(b)
    last = walk.last
    if cached and last is not None and last[0] == a and last[1] == b:
        return last[2]
    found = _candidate_range(ladder, walk, a, b)
    if cached:
        walk.last = (a, b, found)
    return found


def _candidate_range(ladder: Ladder, walk: _Walk, a: int, b: int) -> range | None:
    """:func:`_candidate_bands`, without its one-entry cache."""
    index, n = ladder.index, ladder.n
    if walk.rows is not None and walk.candidates is not None:
        monotone, sat = walk.candidates
        if not monotone:
            return None
    else:
        for k in range(1, n):
            if index[k][0] > index[k - 1][0] or index[k][1] < index[k - 1][1]:
                if walk.rows is not None:
                    walk.candidates = (False, [])
                return None
        sat = [_coefficients(band, ladder.weight_total) for band in ladder.bands]
        if walk.rows is not None:
            walk.candidates = (True, sat)
    a_slack, b_slack = a - _SLACK, b - _SLACK

    def a_under_b(k: int) -> bool:
        return a_slack * index[k][1] <= b * (index[k][0] + sat[k][0])

    def b_under_a(k: int) -> bool:
        return b_slack * index[k][0] <= a * (index[k][1] + sat[k][1])

    lo = _first_true(n, b_under_a)
    hi = _first_true(n, lambda k: not a_under_b(k))
    return range(lo, hi) if lo < hi else None


def _prunable(ladder: Ladder, walk: _Walk) -> bool:
    """Whether the ladder meets :func:`_candidate_bands`' premise.

    Plain (:func:`_rows`), with non-negative index entries and band
    coefficients, ``index_a`` and ``index_a + coefficient_a`` non-increasing band
    to band, and ``index_b`` and ``index_b + coefficient_b`` non-decreasing. A
    ladder whose index is its bands' own (:func:`build_index`) qualifies: there
    ``index_a[k] + coefficient_a[k] = index_a[k - 1]`` and
    ``index_b[k] + coefficient_b[k] = index_b[k + 1]``, sums of positive
    coefficients. Computed once per walk.
    """
    if walk.prunable is not None:
        return walk.prunable
    prunable = walk.rows is not None
    if prunable:
        sat = [_coefficients(band, ladder.weight_total) for band in ladder.bands]
        a_side = [(ia, ia + sa) for (ia, _), (sa, _) in zip(ladder.index, sat)]
        b_side = [(ib, ib + sb) for (_, ib), (_, sb) in zip(ladder.index, sat)]
        prunable = (
            all(min(entry) >= 0 for entry in (*ladder.index, *sat))
            and all(x[0] >= y[0] and x[1] >= y[1] for x, y in zip(a_side, a_side[1:]))
            and all(x[0] <= y[0] and x[1] <= y[1] for x, y in zip(b_side, b_side[1:]))
        )
    walk.prunable = prunable
    return prunable


def _outside_candidates(ladder: Ladder, a: int, b: int, k: int) -> bool:
    """Whether band ``k`` is outside ``(a, b)``'s candidate bands.

    Such a band has no witness (:func:`_candidate_bands`). ``False`` unless the
    ladder meets the premise (:func:`_prunable`), ``a``, ``b`` and ``k`` are
    exactly ``int`` and ``k`` is a band; ``None`` candidates never prune.
    """
    if not int is type(a) is type(b) is type(k) or not _prunable(ladder, _walk(ladder)):
        return False
    candidates = _candidate_bands(ladder, a, b)
    return candidates is not None and 0 <= k < ladder.n and k not in candidates


def _search_order(ladder: Ladder, a: int, b: int) -> list[int]:
    candidates = _candidate_bands(ladder, a, b)
    if candidates is None:
        return list(range(ladder.n))
    return [*candidates, *(k for k in range(ladder.n) if k not in candidates)]


def find_witness(ladder: Ladder, a: int, b: int) -> Witness | None:
    """The witness for ``(a, b)``, or ``None`` if no band admits one.

    A state on an edge has a witness in both bands; the first found is returned.
    """
    for k in _search_order(ladder, a, b):
        found = _witness_in_band(ladder, a, b, k)
        if found is not None:
            return found
    return None


def tight_witnesses(ladder: Ladder, a: int, b: int) -> tuple[Witness, ...]:
    """Every band's witness for ``(a, b)``, in band order.

    Off a band edge this is the one witness :func:`find_witness` returns; a state
    on an edge has one in each band that proves it. :func:`find_witness` returns
    one of them.
    """
    found = (_witness_in_band(ladder, a, b, k) for k in range(ladder.n))
    return tuple(witness for witness in found if witness is not None)


def _seeded_witness(
    ladder: Ladder,
    a: int,
    b: int,
    seed: Witness | None,
) -> Witness | None:
    """:func:`find_witness`, trying ``seed``'s band and its neighbours first."""
    if seed is not None:
        for k in (seed.band, seed.band + 1, seed.band - 1):
            if 0 <= k < ladder.n:
                found = _witness_in_band(ladder, a, b, k, near=seed.counter)
                if found is not None:
                    return found
    return find_witness(ladder, a, b)


def _capacity(witness: Witness, a_is_input: bool) -> int:
    return witness.rb if a_is_input else witness.ra


def _next_band(ladder: Ladder, k: int, a_is_input: bool) -> int | None:
    k = k - 1 if a_is_input else k + 1
    return k if 0 <= k < ladder.n else None


def directed_witness(
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    witness: Witness | None = None,
) -> Witness | None:
    """The witness a trade in this direction starts from, or ``None``.

    On an edge where the band holds none of the output asset, the next band's
    witness when it admits the same state. This is for pricing only: a quote
    never moves to another band after a step that pays nothing.
    """
    if witness is None:
        witness = find_witness(ladder, a, b)
    if witness is None or _capacity(witness, a_is_input) > 0:
        return witness
    k = _next_band(ladder, witness.band, a_is_input)
    if k is None:
        return witness
    beyond = _witness_in_band(ladder, a, b, k, near=witness.counter)
    return witness if beyond is None else beyond


def virtual_reserves(witness: Witness, band: Band) -> tuple[int, int]:
    """A CL band's virtual reserves ``(ra*p1 + L*q1, rb*q0 + L*p0)``."""
    (p0, q0), (p1, q1) = band.lo, band.hi
    liquidity = witness.state.liquidity
    return (witness.ra * p1 + liquidity * q1, witness.rb * q0 + liquidity * p0)


def marginal_price(witness: Witness, band: Band, a_is_input: bool) -> tuple[int, int]:
    """The fee-exclusive marginal rate as ``(p_in, p_out)``: out per in."""
    (p0, q0), (p1, q1) = band.lo, band.hi
    if band.curve == CURVE_CL:
        va, vb = virtual_reserves(witness, band)
        b_per_a = (vb * p1, va * q0)
    else:
        b_per_a = (p0 * p1, q0 * q1)
    return b_per_a if a_is_input else (b_per_a[1], b_per_a[0])


def band_output(witness: Witness, band: Band, a_is_input: bool, dx: int) -> int:
    """What the band pays for ``dx``, ignoring its capacity.

    ``dx_eff = dx - ceil(dx * fee)``; the output rounds down.
    """
    fee_num, fee_den = band.fee(a_is_input)
    dx_eff = dx + (-dx * fee_num // fee_den)
    if dx_eff <= 0:
        return 0
    (p0, q0), (p1, q1) = band.lo, band.hi
    if band.curve == CURVE_CL:
        va, vb = virtual_reserves(witness, band)
        if a_is_input:
            d = dx_eff * p1
            return vb * d // ((va + d) * q0)
        d = dx_eff * q0
        return va * d // ((vb + d) * p1)
    price_num, price_den = p0 * p1, q0 * q1
    if a_is_input:
        return dx_eff * price_num // price_den
    return dx_eff * price_den // price_num


@dataclass(frozen=True)
class BandedStep:
    """One in-band step: the witness it starts from, its input and output."""

    witness: Witness
    amount_in: int
    amount_out: int


@dataclass(frozen=True)
class _Mark:
    after: Witness
    guard: int
    seed: Witness | None


@dataclass(frozen=True)
class _Plan:
    steps: tuple[BandedStep, ...]
    marks: tuple[_Mark, ...]
    reserves_after: tuple[int, int]
    left: int
    tail: BandedStep | None = None


@dataclass(frozen=True)
class BandedQuote:
    """A quote across the ladder.

    ``spent`` is the largest part of the offer that fills: the plan started from
    :func:`find_witness` absorbs it with every step paying. ``amount_out`` is the
    least that any start which fills ``spent`` pays (:func:`tight_witnesses`);
    ``steps`` are that start's in-band steps and ``reserves_after`` the resulting
    ``(A, B)``.
    """

    amount_out: int
    spent: int
    bands: tuple[int, ...]
    reserves_after: tuple[int, int]
    steps: tuple[BandedStep, ...] = ()
    edge_state: bool = False
    """The state has a witness in more than one band (a band edge).

    The chain state then does not fix which witness a scooper starts from. The
    quote is the least a start that fills pays; a scooper starting elsewhere may
    pay a few units more, or may be unable to build the fill, so the order can
    wait until the reserves or the scooper's state change. An offer quoted as not
    filling may still be filled by a scooper that starts from another witness.
    ``False`` for an empty offer and an unpriceable state.
    """
    _drain: BandedDrain | None = field(default=None, repr=False, compare=False)


def _fill(witness: Witness, band: Band, a_is_input: bool, dx: int, cap: int) -> int:
    """The largest input up to ``dx`` whose output is at most ``cap``."""
    if band_output(witness, band, a_is_input, dx) <= cap:
        return dx
    lo, hi = 0, dx
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if band_output(witness, band, a_is_input, mid) <= cap:
            lo = mid
        else:
            hi = mid
    return lo


def _moved(
    a: int,
    b: int,
    a_is_input: bool,
    amount_in: int,
    amount_out: int,
) -> tuple[int, int]:
    return (
        (a + amount_in, b - amount_out)
        if a_is_input
        else (a - amount_out, b + amount_in)
    )


class _PlanWalk:
    """:func:`_plan`'s walk, suspended between two steps.

    The walk starts from ``start`` (:func:`find_witness` when ``None``) with the
    whole offer ``dx`` left. :meth:`advance` takes one step. The walk ends when
    the offer is absorbed, the step guard runs out, no witness is found, a step
    pays nothing, or a step pays but its end has no witness (``tail``).
    """

    __slots__ = (
        "a",
        "a_is_input",
        "b",
        "ended",
        "guard",
        "known",
        "ladder",
        "left",
        "marks",
        "memo",
        "seed",
        "steps",
        "tail",
    )

    def __init__(
        self,
        ladder: Ladder,
        a: int,
        b: int,
        dx: int,
        a_is_input: bool,
        start: Witness | None,
    ) -> None:
        self.ladder = ladder
        self.a_is_input = a_is_input
        self.a, self.b, self.left = a, b, dx
        self.steps: list[BandedStep] = []
        self.marks: list[_Mark] = []
        self.guard = 2 * ladder.n + 2
        self.known: Witness | None = start
        self.seed: Witness | None = start
        self.memo: dict[tuple[int, int], Witness | None] = {}
        if start is not None:
            self.memo[a, b] = start
        self.tail: BandedStep | None = None
        self.ended = False

    def resume(self, drain: _LazyPlan) -> None:
        """Take ``drain``'s steps while the offer outlasts them.

        ``drain`` is a plan from the same state and start. Its steps are walked
        only as far as this offer reaches.
        """
        i = 0
        while (pair := drain.pair(i)) is not None:
            step, mark = pair
            if self.left <= step.amount_in:
                break
            self.steps.append(step)
            self.marks.append(mark)
            self.left -= step.amount_in
            self.a, self.b = _moved(
                self.a,
                self.b,
                self.a_is_input,
                step.amount_in,
                step.amount_out,
            )
            i += 1
        if self.marks:
            mark = self.marks[-1]
            self.known, self.guard, self.seed = mark.after, mark.guard, mark.seed

    def _lookup(self, a: int, b: int) -> Witness | None:
        memo = self.memo
        if (a, b) not in memo:
            found = _seeded_witness(self.ladder, a, b, self.seed)
            memo[a, b] = found
            if found is not None:
                self.seed = found
        return memo[a, b]

    def advance(self) -> bool:
        """Take the next step; ``False`` once the walk has ended."""
        if self.ended or self.left <= 0:
            self.ended = True
            return False
        self.guard -= 1
        if self.guard == 0:
            self.ended = True
            return False
        before, self.known = self.known, None
        if before is None:
            before = self._lookup(self.a, self.b)
            if before is None:
                self.ended = True
                return False
        ladder, a_is_input, left = self.ladder, self.a_is_input, self.left
        band = ladder.bands[before.band]
        spend = _fill(before, band, a_is_input, left, _capacity(before, a_is_input))
        got = band_output(before, band, a_is_input, spend) if spend > 0 else 0
        if got <= 0:
            self.ended = True
            return False
        after_ab = _moved(self.a, self.b, a_is_input, spend, got)
        k = _next_band(ladder, before.band, a_is_input) if spend < left else before.band
        after = None
        if k is not None:
            after = _witness_in_band(ladder, *after_ab, k, near=before.counter)
        if after is None:
            after = self._lookup(*after_ab)
        step = BandedStep(witness=before, amount_in=spend, amount_out=got)
        if after is None:
            self.tail = step
            self.ended = True
            return False
        self.marks.append(_Mark(after=after, guard=self.guard, seed=self.seed))
        self.steps.append(step)
        self.left -= spend
        self.a, self.b = after_ab
        self.known = after
        return True

    def plan(self) -> _Plan:
        """The steps walked so far, as a plan."""
        return _Plan(
            tuple(self.steps),
            tuple(self.marks),
            (self.a, self.b),
            self.left,
            self.tail,
        )


def _plan(
    ladder: Ladder,
    a: int,
    b: int,
    dx: int,
    a_is_input: bool,
    resume: _LazyPlan | None = None,
    start: Witness | None = None,
) -> _Plan:
    """The steps for ``dx``; ``left > 0`` when it does not fill.

    ``start`` is the witness the first step starts from, :func:`find_witness`
    when ``None``. A step that pays nothing ends the plan. ``resume`` is a drain
    plan from the same state and start; its steps are reused while ``dx``
    outlasts them. ``tail`` is a step that paid but whose end has no witness.
    """
    walker = _PlanWalk(ladder, a, b, dx, a_is_input, start)
    if resume is not None:
        walker.resume(resume)
    while walker.advance():
        pass
    return walker.plan()


class _LazyPlan:
    """:func:`_plan` for an offer from a start, walked only as far as it is read.

    Step ``i`` is walked when a reader first asks for it (:meth:`pair`), by
    resuming the suspended walk. A walk taken in pieces is the walk taken at
    once: each step is a function of the walk's state after the steps before it
    (the reserves, the offer left, the step guard, the witness the step starts
    from, the search seed and the witness memo), and that state is kept whole
    between pieces. So every step and mark, and the end (``left``, the reserves
    and ``tail``), equal :func:`_plan`'s for the same arguments, whichever reads
    come first.

    Readers on several threads extend it under its lock; :attr:`walked` is
    replaced, never mutated, so a reader holding it reads a prefix of the plan.
    :attr:`end` is set after the :attr:`walked` that holds every step, so a reader
    that finds the walk ended reads :attr:`walked` again to see all of it.
    Copies and pickles keep the steps walked so far.
    """

    __slots__ = ("_lock", "_walker", "end", "walked")

    def __init__(
        self,
        ladder: Ladder,
        a: int,
        b: int,
        dx: int,
        a_is_input: bool,
        start: Witness | None = None,
    ) -> None:
        self._walker = _PlanWalk(ladder, a, b, dx, a_is_input, start)
        self._lock = threading.Lock()
        self.walked: tuple[tuple[BandedStep, _Mark], ...] = ()
        """The steps walked so far, each with the mark after it."""
        self.end: _Plan | None = None
        """The whole plan, once the walk has ended."""

    def __getstate__(self) -> tuple[_PlanWalk, tuple, _Plan | None]:
        """The walk and the steps walked so far, without the lock."""
        return (self._walker, self.walked, self.end)

    def __setstate__(self, state: tuple[_PlanWalk, tuple, _Plan | None]) -> None:
        """Restore :meth:`__getstate__`'s walk with a lock of its own."""
        self._walker, self.walked, self.end = state
        self._lock = threading.Lock()

    def _extend(self, i: int | None) -> None:
        """Walk through step ``i``, or to the end when ``None``."""
        with self._lock:
            walker = self._walker
            while (i is None or len(walker.steps) <= i) and walker.advance():
                pass
            self.walked = tuple(zip(walker.steps, walker.marks))
            if walker.ended:
                self.end = walker.plan()

    def pair(self, i: int) -> tuple[BandedStep, _Mark] | None:
        """Step ``i`` and the mark after it, or ``None`` past the last step."""
        walked = self.walked
        if i < len(walked):
            return walked[i]
        if self.end is None:
            self._extend(i)
        walked = self.walked
        return walked[i] if i < len(walked) else None

    def whole(self) -> _Plan:
        """The plan, walked to its end."""
        if self.end is None:
            self._extend(None)
        return self.end  # type: ignore[return-value]

    def reach(self, amount: int) -> int:
        """``amount``, capped at the input of every step and the tail.

        The steps are walked only until their input reaches ``amount``: every
        step's input is positive, so the cap is decided there.
        """
        total = i = 0
        while total < amount:
            pair = self.pair(i)
            if pair is None:
                tail = self.whole().tail
                if tail is not None:
                    total += tail.amount_in
                return min(amount, total)
            total += pair[0].amount_in
            i += 1
        return amount


class BandedDrain:
    """One state and direction's quote of an offer, derived only as far as it is read.

    The offer is the ledger max unless given; :func:`banded_quote` and
    :func:`fillable_input` take a drain of a smaller offer as no drain. They read
    a smaller offer off this offer's plan (the *drain*,
    ``_plan(ladder, a, b, offer, a_is_input)``) and off each other
    start's plan on a band edge. Those plans are walked only through the steps
    the reads reach (:class:`_LazyPlan`), so small offers on a deep ladder walk
    a step or two where the whole quote walks every band the offer could cross.
    :meth:`quote` is the offer's own quote, derived on first use from the same
    walk.

    Every read equals the read without a drain, and equals the read after the
    whole quote has been derived: the plans' steps do not depend on how far or
    in what order they are walked. Readers on several threads may each derive
    a memo once; the values agree.
    """

    __slots__ = (
        "_cold",
        "_quote",
        "_starts",
        "a",
        "a_is_input",
        "b",
        "ladder",
        "offer",
        "raw",
    )

    def __init__(
        self,
        ladder: Ladder,
        a: int,
        b: int,
        a_is_input: bool,
        offer: int = _LEDGER_MAX,
    ) -> None:
        """A drain of ``offer`` on ``ladder`` at ``(a, b)``; nothing is walked yet."""
        self.ladder = ladder
        self.a, self.b = a, b
        self.a_is_input = a_is_input
        self.offer = offer
        self.raw = _LazyPlan(ladder, a, b, offer, a_is_input)
        """The offer's plan from :func:`find_witness`'s start."""
        self._cold: tuple[Witness | None] | None = None
        self._starts: tuple[tuple[Witness, _LazyPlan], ...] | None = None
        self._quote: BandedQuote | None = None

    def witness(self) -> Witness | None:
        """:func:`find_witness` of the state, memoised."""
        cold = self._cold
        if cold is None:
            cold = self._cold = (find_witness(self.ladder, self.a, self.b),)
        return cold[0]

    def starts(self) -> tuple[tuple[Witness, _LazyPlan], ...]:
        """The witnesses other than :meth:`witness`, each with its plan for the offer.

        In band order; memoised. Each plan is walked only as far as it is read.
        """
        starts = self._starts
        if starts is None:
            cold = self.witness()
            starts = self._starts = tuple(
                (
                    witness,
                    _LazyPlan(
                        self.ladder,
                        self.a,
                        self.b,
                        self.offer,
                        self.a_is_input,
                        start=witness,
                    ),
                )
                for witness in tight_witnesses(self.ladder, self.a, self.b)
                if cold is None or witness.band != cold.band
            )
        return starts

    def quote(self) -> BandedQuote:
        """The quote of the whole offer, memoised.

        ``banded_quote(ladder, a, b, offer, a_is_input)``; it carries this drain.
        """
        quote = self._quote
        if quote is None:
            if self.witness() is None:
                quote = BandedQuote(
                    amount_out=0,
                    spent=0,
                    bands=(),
                    reserves_after=(self.a, self.b),
                )
            else:
                quote = _read(self, self.offer)
            self._quote = quote
        return quote


def _least(
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    dx: int,
    plan: _Plan,
    starts: tuple[tuple[Witness, _LazyPlan], ...],
) -> _Plan:
    """The plan that pays least for ``dx``: ``plan`` or another start's that fills.

    ``plan`` fills ``dx`` from :func:`find_witness`; ``starts`` are the other
    witnesses with their drain plans. A tie keeps the earlier plan.
    """
    out_side = 1 if a_is_input else 0
    best, best_kept = plan, plan.reserves_after[out_side]
    for witness, drain in starts:
        other = _plan(ladder, a, b, dx, a_is_input, drain, start=witness)
        if other.left == 0 and other.reserves_after[out_side] > best_kept:
            best, best_kept = other, other.reserves_after[out_side]
    return best


def _quote(
    a: int,
    b: int,
    a_is_input: bool,
    dx: int,
    plan: _Plan,
    *,
    edge_state: bool,
    drain: BandedDrain | None = None,
) -> BandedQuote:
    a1, b1 = plan.reserves_after
    return BandedQuote(
        amount_out=(b - b1) if a_is_input else (a - a1),
        spent=dx - plan.left,
        bands=tuple(step.witness.band for step in plan.steps),
        reserves_after=(a1, b1),
        steps=plan.steps,
        edge_state=edge_state,
        _drain=drain,
    )


def _read(drain: BandedDrain, dx: int) -> BandedQuote:
    """:func:`banded_quote` of a positive ``dx`` on ``drain``'s priceable state.

    An offer below the drain's is read off the drain's plans; the drain's own
    offer (at least the ledger max) is its quote, which carries the drain.
    """
    ladder, a, b, a_is_input = drain.ladder, drain.a, drain.b, drain.a_is_input
    raw, starts = drain.raw, drain.starts()
    keep = dx >= _LEDGER_MAX
    if not keep:
        plan = _plan(ladder, a, b, dx, a_is_input, raw)
        if plan.left == 0:
            return _quote(
                a,
                b,
                a_is_input,
                dx,
                _least(ladder, a, b, a_is_input, dx, plan, starts),
                edge_state=bool(starts),
            )
    fill = _fillable(ladder, a, b, a_is_input, dx, raw)
    plan = _plan(ladder, a, b, fill, a_is_input, raw)
    if fill > 0 and plan.left == 0:
        plan = _least(ladder, a, b, a_is_input, fill, plan, starts)
    return _quote(
        a,
        b,
        a_is_input,
        fill,
        plan,
        edge_state=bool(starts),
        drain=drain if keep else None,
    )


def _carried(drain: BandedQuote | BandedDrain | None) -> BandedDrain | None:
    """The drain a ``drain`` argument carries, if it can be read below the ledger max.

    A smaller offer is read off a drain's plans only below the drain's offer, so
    a drain of an offer under the ledger max carries none.
    """
    if isinstance(drain, BandedQuote):
        drain = drain._drain
    if drain is None or drain.offer < _LEDGER_MAX:
        return None
    return drain


def banded_quote(
    ladder: Ladder,
    a: int,
    b: int,
    dx: int,
    a_is_input: bool,
    *,
    drain: BandedQuote | BandedDrain | None = None,
) -> BandedQuote:
    """The quote for the largest part of ``dx`` that fills.

    The part that fills is decided from :func:`find_witness`'s start; on a band
    edge its output is the least that any start which fills it pays.

    ``drain`` is the ledger-max quote of the same ``ladder``, reserves and
    direction (``banded_quote(ladder, a, b, 2**64 - 1, a_is_input)``), or a
    :class:`BandedDrain` of them; a fresh :class:`BandedDrain` when ``None`` or
    when the drain's offer is below the ledger max.
    The quote is read off the drain's plans, walked only through the steps it
    reaches, and the drain stands in for :func:`find_witness`, which it
    memoises. A ledger-max quote carries its drain unless its state is
    unpriceable. A ``drain`` of another state or direction gives a wrong quote.
    """
    if dx <= 0:
        return BandedQuote(amount_out=0, spent=0, bands=(), reserves_after=(a, b))
    carried = _carried(drain)
    if dx >= _LEDGER_MAX:
        if carried is None or carried.offer != dx:
            carried = BandedDrain(ladder, a, b, a_is_input, dx)
        return carried.quote()
    if carried is None:
        carried = BandedDrain(ladder, a, b, a_is_input)
    if carried.witness() is None:
        return BandedQuote(amount_out=0, spent=0, bands=(), reserves_after=(a, b))
    return _read(carried, dx)


def _tight_top(
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    k: int,
) -> int | None:
    """An upper bound on the input reserve of any state band ``k`` can prove.

    Over the states with ``(a, b)``'s output reserve and at most its input
    reserve. ``None`` when band ``k`` proves none of them.
    """
    w_total = ladder.weight_total
    if not achievable(ladder, a, b, w_total, k):
        return None
    end = _prefix_end(ladder, a, b, k, w_total, None)
    if end is None:
        return None
    state = ladder.at(end, k)
    if a_is_input:
        if b - state.cb > state.b_sat:
            return None
        top = state.ca + state.a_sat
    else:
        if a - state.ca > state.a_sat:
            return None
        top = state.cb + state.b_sat
    if ladder.bands[k].curve == CURVE_CONSTANT_SUM:
        top = min(top, _bin_top(ladder, a, b, a_is_input, end, k))
    return top


def _bin_top(
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    counter: int,
    k: int,
) -> int:
    """The largest input reserve below bin ``k``'s curve at ``counter + 1``."""
    band = ladder.bands[k]
    (p0, q0), (p1, q1) = band.lo, band.hi
    above = ladder.at(counter + 1, k)
    price_a, price_b = p0 * p1, q0 * q1
    if a_is_input:
        m = above.ca * price_a + above.liquidity * band.d - (b - above.cb) * price_b
        return (m - 1) // price_a
    m = above.cb * price_b + above.liquidity * band.d - (a - above.ca) * price_a
    return (m - 1) // price_b


def _below_unfilled(
    ladder: Ladder,
    a_is_input: bool,
    plan: _Plan,
    dx: int,
) -> int:
    """An offer below ``dx`` such that none between them fills.

    ``plan`` is the plan for ``dx``, which does not fill.
    """
    done = dx - plan.left
    tail = plan.tail
    if tail is None:
        return done
    if tail.amount_in < plan.left:
        return done + tail.amount_in
    a, b = plan.reserves_after
    witness = tail.witness
    band = ladder.bands[witness.band]
    left, got = plan.left, tail.amount_out
    after = _moved(a, b, a_is_input, left, got)
    less, same = 0, left
    while less + 1 < same:
        mid = (less + same) // 2
        if band_output(witness, band, a_is_input, mid) < got:
            less = mid
        else:
            same = mid
    base = a if a_is_input else b
    below = less
    for k in range(ladder.n):
        top = _tight_top(ladder, *after, a_is_input, k)
        if top is not None:
            below = max(below, top - base)
    return done + min(below, left - 1)


def _fillable(
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    amount: int,
    drain: _LazyPlan,
) -> int:
    def fills(dx: int) -> bool:
        return _plan(ladder, a, b, dx, a_is_input, drain).left == 0

    dx = drain.reach(amount)
    for _ in range(_DESCENT):
        if dx <= 0:
            return 0
        plan = _plan(ladder, a, b, dx, a_is_input, drain)
        if plan.left == 0:
            return dx
        dx = _below_unfilled(ladder, a_is_input, plan, dx)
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


def fillable_input(
    ladder: Ladder,
    a: int,
    b: int,
    a_is_input: bool,
    amount: int,
    *,
    drain: BandedQuote | BandedDrain | None = None,
) -> int:
    """The largest offer of at most ``amount`` that fills, ``0`` if none.

    An offer fills when the plan started from :func:`find_witness` absorbs it
    with every step paying. The offers that fill are not an interval; past a
    long run of offers that do not, the search bisects and can miss an isolated
    larger fill. ``drain`` is as in :func:`banded_quote`.
    """
    if amount <= 0:
        return 0
    carried = _carried(drain)
    if carried is None:
        carried = BandedDrain(ladder, a, b, a_is_input)
    if carried.witness() is None:
        return 0
    return _fillable(ladder, a, b, a_is_input, amount, carried.raw)
