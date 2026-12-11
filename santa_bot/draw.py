"""One private-game draw, independent of Telegram, database and UI.

Without exclusions every derangement is equally likely (mutual exchanges ARE
allowed). With exclusions every *valid assignment* is equally likely; this
does not generally imply equal per-recipient odds. No shuffling-until-lucky,
fallback reroll, logging, seed configuration, or shared mutable state.
"""

from collections.abc import Callable, Iterable
from itertools import islice
from math import factorial
from secrets import randbelow

MAX_PARTICIPANTS = 256
MAX_CONSTRAINED = 16


class DrawError(ValueError):
    """Invalid input or an instance beyond the supported resource limits."""


class ImpossibleDraw(DrawError):
    """These exclusions leave no possible complete assignment."""


def make_assignments(
    participant_ids: Iterable[int], exclusions: Iterable[tuple[int, int]] = ()
) -> dict[int, int]:
    """Return giver ID -> recipient ID, without mutating either argument.

    IDs must be unique positive integers. Exclusions are directed; to separate
    a couple in both directions, include both ordered pairs. Repeated and self
    exclusions are harmless. Plain draws allow 2..256 people; nontrivial extra
    exclusions are supported up to 16. A product may require >=3 for secrecy.
    """
    ids = list(islice(participant_ids, MAX_PARTICIPANTS + 1))
    n = len(ids)
    if not 2 <= n <= MAX_PARTICIPANTS:
        raise DrawError("unsupported participant count")
    if any(type(uid) is not int or uid <= 0 for uid in ids) or len(set(ids)) != n:
        raise DrawError("expected distinct positive integer IDs")

    positions = {uid: index for index, uid in enumerate(ids)}
    blocked = [0] * n
    for i, edge in enumerate(exclusions):
        if i >= n * n:
            raise DrawError("too many exclusions")
        if not isinstance(edge, (tuple, list)) or len(edge) != 2:
            raise DrawError("expected a directed pair")
        giver, recipient = edge
        if type(giver) is not int or type(recipient) is not int:
            raise DrawError("invalid exclusion endpoint")
        if giver not in positions or recipient not in positions:
            raise DrawError("unknown exclusion endpoint")
        if giver != recipient:
            if n > MAX_CONSTRAINED:
                raise DrawError("too many participants for a constrained draw")
            blocked[positions[giver]] |= 1 << positions[recipient]

    if not any(blocked):
        return _unrestricted(ids)
    full = (1 << n) - 1
    allowed = [full & ~(blocked[i] | (1 << i)) for i in range(n)]
    return _constrained(ids, allowed)


def _unrestricted(ids: list[int]) -> dict[int, int]:
    """Unrank a derangement using its last element's predecessor.

    With predecessor j fixed, either (a,j) is a 2-cycle, or removing a
    from j -> a -> k leaves a derangement on n-1 IDs. These two cases are
    disjoint and invertible; iterating them needs only O(n) big-int steps.
    """
    pool = ids.copy()
    d = [1, 0]
    for size in range(2, len(ids) + 1):
        d.append((size - 1) * (d[-2] + d[-1]))
    rank = randbelow(d[-1])
    insertions = []
    result = {}
    while pool:
        size = len(pool)
        anchor = pool.pop()
        index, rank = divmod(rank, d[size - 2] + d[size - 1])
        pred = pool[index]
        if rank < d[size - 2]:  # Close a 2-cycle, then solve the remainder.
            result[pred], result[anchor] = anchor, pred
            pool[index] = pool[-1]
            pool.pop()
        else:  # When unwinding, insert anchor after pred in the smaller cycle.
            insertions.append((anchor, pred))
            rank -= d[size - 2]
    for anchor, pred in reversed(insertions):
        result[anchor], result[pred] = result[pred], anchor
    return result


def _sparse_edge_limit(n: int) -> int:
    # The dense table doubles for each player, whereas an extra forbidden
    # directed edge can double the inclusion-exclusion terms. At 12+ people,
    # four disjoint couples need at most 256 terms vs 4,096..65,536 states.
    return 8 if n >= 12 else 6 if n >= 9 else 4


def _constrained(ids: list[int], allowed: list[int]) -> dict[int, int]:
    """Count suffix completions by occupied-recipient mask, then unrank.

    O(n * 2**n) time and O(2**n) integers; at n=16, 65,536 table entries.
    Unlike random greedy matching, every complete valid result has one rank.
    """
    full = (1 << len(ids)) - 1
    if not all(allowed):
        raise ImpossibleDraw("no valid assignment")
    # Prefer the exact sparse count only when its work bound is favourable.
    n = len(ids)
    extras = [full ^ (mask | (1 << i)) for i, mask in enumerate(allowed)]
    if sum(mask.bit_count() for mask in extras) <= _sparse_edge_limit(n):
        count = _sparse_counter(n, extras)
    else:
        ways = [0] * (full + 1)
        ways[full] = 1
        for used in range(full - 1, -1, -1):
            candidates = allowed[used.bit_count()] & ~used
            total = 0
            while candidates:
                bit = candidates & -candidates
                total += ways[used | bit]
                candidates ^= bit
            ways[used] = total
        count = ways.__getitem__
    total = count(0)
    if not total:
        raise ImpossibleDraw("no valid assignment")

    rank, used = randbelow(total), 0
    result = {}
    for i, giver in enumerate(ids):
        candidates = allowed[i] & ~used
        while candidates:
            bit = candidates & -candidates
            candidates ^= bit
            weight = count(used | bit)
            if rank < weight:
                result[giver] = ids[bit.bit_length() - 1]
                used |= bit
                break
            rank -= weight
    return result


def _sparse_counter(n: int, extras: list[int]) -> Callable[[int], int]:
    """Count suffix completions exactly for a few forbidden non-diagonal edges.

    diag[m][k] counts permutations of m objects avoiding k disjoint forbidden
    squares. There are m! possibilities without any squares. To forbid one
    more square, subtract the permutations which use it (one row and column
    fixed, leaving k-1 disjoint forbidden squares). For the non-diagonal
    exclusions use inclusion-exclusion: only subsets with distinct rows and
    columns can occur together. There are at most 2**8 such terms under the branch limit.
    """
    diag = [[1]]
    for m in range(1, n + 1):
        row = [factorial(m)]
        for k in range(m):
            row.append(row[-1] - diag[m - 1][k])
        diag.append(row)

    # Each term stores occupied rows, occupied columns, size, sign.
    terms = [(0, 0, 0, 1)]
    for i, edges in enumerate(extras):
        r = 1 << i
        while edges:
            c = edges & -edges
            edges ^= c
            terms += [(rows | r, cols | c, size + 1, -sign)
                      for rows, cols, size, sign in terms if not (rows & r or cols & c)]

    full = (1 << n) - 1
    def count(used: int) -> int:
        first = used.bit_count()
        remaining_rows = full ^ ((1 << first) - 1)
        remaining_cols = full ^ used
        diagonals = remaining_rows & remaining_cols
        total = 0
        for rows, cols, size, sign in terms:
            if rows & ~remaining_rows or cols & used:
                continue
            k = (diagonals & ~(rows | cols)).bit_count()
            total += sign * diag[n - first - size][k]
        return total

    return count
