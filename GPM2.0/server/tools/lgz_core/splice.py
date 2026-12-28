"""Bounded, sequence-based checks shared by patch, refill and terminal cuts."""
from collections import Counter
from .common import reverse_complement


def inward_ops(ops, paired, *, reverse=False, swap=False):
    """Stop on the last requested pair. Neither trailing gaps nor clips count."""
    result = []
    for size, op in reversed(ops) if reverse else ops:
        if op in 'M=X':
            size = min(size, paired)
            paired -= size
        elif swap:
            op = 'D' if op == 'I' else 'I'
        result.append((size, op))
        if not paired:
            return result
    return []


def consumed(ops):
    return tuple(sum(n for n, op in ops if op != skip) for skip in 'DI')


_ACGT = frozenset('ACGT')


def matches(q, t, ops):
    """Count canonical pairs, refusing inconsistent explicit =/X transcripts."""
    a = b = count = 0
    for n, op in ops:
        if op in 'M=X':
            sq, st = q[a:a+n], t[b:b+n]
            if sq == st and set(sq) <= _ACGT:
                equal = n
            else:
                equal = sum(x == y and x in _ACGT for x, y in zip(sq, st))
            if (op == '=' and equal != n) or (op == 'X' and equal):
                return -1
            count += equal
        if op != 'D':
            a += n
        if op != 'I':
            b += n
    return count if (a, b) == (len(q), len(t)) else -1


def clean_window(q, t, ops, *, percent=99, contiguous=1, exact=1):
    """Both strings and operations run from the cut into the anchor."""
    paired = gaps = 0
    for n, op in ops:
        if op in 'ID':
            if paired < contiguous or n > 10:
                return False
            gaps += n
        else:
            paired += n
    return (paired >= contiguous and gaps <= 30 and not set(q+t) - set('ACGT')
            and q[:exact] == t[:exact] and 100 * matches(q, t, ops) >= percent * (paired + gaps))


def anchor_stats(h, query, target, at_end, *, exact=1):
    """True full-hit quality plus a 100-pair cut window on the PAF target axis."""
    from .structural_support import project_edge
    q = query[h['a']:h['b']].upper()
    t = target[h['c']:h['d']].upper()
    if h['strand'] == '-':
        q = reverse_complement(q)
    paired = sum(n for n, op in h['ops'] if op in 'M=X')
    m = matches(q, t, h['ops'])
    base = h['b']-1 if at_end == (h['strand'] == '+') else h['a']
    ops = inward_ops(h['ops'], 100, reverse=at_end)
    a, b = consumed(ops)
    if at_end:
        q, t = q[::-1], t[::-1]
    clean = (project_edge(h, base) == (h['d']-1 if at_end else h['c']) and
             clean_window(q[:a], t[:b], ops, percent=95, contiguous=10, exact=exact))
    return paired, m, clean


def homologous(tip, donor, *, strict=False, rival=False):
    """Anchored global edit distance to a bounded donor prefix (Myers bit vectors).

    Charge every missing base, extra base and substitution. Limiting total
    errors to 10% (7% for long tips) lower-bounds identity even with indels.
    For long tips also require >=95% query coverage via a bounded deletion
    count: deletions <= (distance + query_length - target_length) / 2.
    """
    n = len(tip)
    if not n:
        return True
    budget = n * (7 if strict else 10) // 100
    if n <= 10:
        budget = 0
    elif n < 20:
        budget = min(2, n * 15 // 100)
    donor = donor[:n+budget].upper()
    tip = tip.upper()
    if len(donor) < n-budget or set(tip)-set('ACGT') or (not rival and set(donor[:n])-set('ACGT')):
        return False
    if len(donor) >= n and sum(x != y for x, y in zip(tip, donor)) <= budget:
        return True
    masks = dict.fromkeys('ACGT', 0)
    for i, x in enumerate(tip):
        masks[x] |= 1 << i
    positive, negative, distance, top = -1, 0, n, 1 << (n-1)
    for j, x in enumerate(donor, 1):
        if x not in masks and not rival:
            return False
        eq = masks.get(x, 0)  # masked rival positions cost an edit, never a match
        vertical = eq | negative
        horizontal = (((eq & positive) + positive) ^ positive) | eq
        plus, minus = negative | ~(horizontal | positive), positive & horizontal
        distance += bool(plus & top) - bool(minus & top)
        plus = (plus << 1) | 1
        positive = (minus << 1) | ~(vertical | plus)
        negative = plus & vertical
        if distance <= budget and (not strict or 10 * (distance+n-j) <= n):
            return True
    return False


def conserved_ends(left, right, fill):
    """Require displaced tips > 100 bp to be homologous to their fill end.

    Raw broken-contig tips <= 100 bp are unaligned assembler overhangs and
    do not need to match the replacement bases.
    """
    req_l = len(left) if len(left) > 100 else 0
    req_r = len(right) if len(right) > 100 else 0
    if len(fill) < req_l + req_r:
        return False
    # The windows cannot borrow sequence reserved for the opposite tip.
    if req_l:
        stop = min(len(fill)-req_r, len(left)+max(2,len(left)//10))
        if not homologous(left, fill[:stop], strict=len(left) > 5000):
            return False
    if req_r:
        start = max(req_l, len(fill)-len(right)-max(2,len(right)//10))
        if not homologous(right[::-1], fill[start:][::-1], strict=len(right) > 5000):
            return False
    return True


def repetitive(seq):
    """Detect low complexity and shifted copies, including long tandem units."""
    n = len(seq)
    if not seq or set(seq) - set('ACGT') or max(Counter(seq).values()) > .75*n:
        return True
    last, shifts = {}, Counter()
    for i in range(n-10):
        word = seq[i:i+11]
        if word in last:
            shifts[i-last[word]] += 1
        last[word] = i
    if len(last) < .55 * (n-10):
        return True
    for shift, hits in shifts.most_common(8):
        if (shift <= .8*n or n-shift >= 1000) and hits >= .03*(n-shift):
            if sum(a == b for a, b in zip(seq, seq[shift:])) >= .85*(n-shift):
                return True
    return False


def _edit_block(a, b, prefix):
    """Unit-cost wavefront between exact seeds. One error per aligned edit column."""
    # Each diagonal retains the furthest reachable point. Prefer substitutions
    # on ties, and diagonal zero for an equally good free outer endpoint.
    la, lb = len(a), len(b)
    if not prefix and abs(la - lb) > 50:
        return None
    front = {0: (0, b'')}
    for step in range(51):
        remaining = 50 - step
        following = {}
        for diagonal in sorted(front, key=abs):
            i, errors = front[diagonal]
            j = i - diagonal
            start = i
            while i < la and j < lb and a[i] == b[j]:
                i += 1
                j += 1
            errors += bytes(i-start)
            if i == la and (prefix or j == lb):
                return errors, j
            if not remaining:
                continue
            for x, y in ((i+1, j+1), (i+1, j), (i, j+1)):
                if x <= la and y <= lb:
                    if not prefix and abs((la - x) - (lb - y)) > remaining - 1:
                        continue
                    if x > following.get(x-y, (-1,))[0]:
                        following[x-y] = x, errors + b'\x01'
        if not following:
            return None
        front = following
    return None


def _concordant_span(a, b, *, prefix=False):
    """Align from the fixed cut, optionally discovering the far end in b."""
    if not a or not b:
        return 0
    if b.startswith(a) and (prefix or len(a) == len(b)):
        return len(a)
    errors = bytearray()
    i = j = 0
    while len(a)-i > 500:
        # Seek an unambiguous 15-mer near the current diagonal. At most
        # 50 edits are legal per 500 columns; never jump a private tract.
        for offset in range(200, 401, 5):
            seed = a[i+offset:i+offset+15]
            end = j+offset+51+15
            pos = b.find(seed, j+offset-50, end)
            if pos >= 0 and b.find(seed, pos+1, end) < 0:
                break
        else:
            return 0
        block = _edit_block(a[i:i+offset], b[j:pos], False)
        if not block:
            return 0
        errors.extend(block[0])
        errors.extend(bytes(15))
        i, j = i+offset+15, pos+15
    block = _edit_block(a[i:], b[j:j+len(a)-i+50] if prefix else b[j:], prefix)
    if not block:
        return 0
    errors.extend(block[0])
    return j + block[1] if _continuous(errors) else 0


def _continuous(errors):
    n = len(errors)
    if 20 * sum(errors) > n or b'\x01' * 101 in errors:
        return False
    width = min(500, n)
    count = sum(errors[:width])
    if 10 * count > width:
        return False
    for k in range(width, n):
        count += errors[k] - errors[k-width]
        if 10 * count > width:
            return False
    return True


def continuous_overlap(left, right, replacement, *, legacy=False):
    """Require global and sliding-window agreement on all three gapped axes."""
    pairs = (left, right), (left, replacement), (right, replacement)
    if legacy:  # Read-only replay of pre-v23 fixed diagonals.
        return bool(left) and all(len(a) == len(b) and _continuous(bytes(x != y for x, y in zip(a, b)))
                                  for a, b in pairs)
    return all(_concordant_span(a, b) for a, b in pairs)


def overlap_spans(left, right, replacement):
    """Measure each removed copy independently, walking away from the gap."""
    l = _concordant_span(replacement[::-1], left[::-1], prefix=True)
    r = _concordant_span(replacement, right, prefix=True)
    if l and r and _concordant_span(left[-l:], right[:r]):
        return l, r
    return None


def extra_copy(anchor, sequence, expected=()):
    """Seed both strands, then verify candidate diagonals with anchored edits.

    Expected starts are local to sequence on the forward strand. Skip
    individually saturated seeds (e.g. a lone SSR/TE motif inside an otherwise
    unique 10 kb flank) and abstain only when at least half the sampled seeds
    are saturated.
    """
    n = len(anchor)
    if n < 31 or len(sequence) < n * .9:
        return False
    k = 19 if n >= 200 else 13
    step = max(k, n // 128)
    for reverse, word in ((False, anchor), (True, reverse_complement(anchor))):
        votes = Counter()
        total_seeds = saturated_seeds = 0
        for i in range(0, n - k + 1, step):
            total_seeds += 1
            seed = word[i:i + k]
            if 'N' in seed:
                continue
            hits = []
            p = sequence.find(seed)
            while p >= 0:
                offset = p - i
                if (-n // 10 <= offset <= len(sequence) - n + n // 10 and
                        (reverse or all(abs(offset - x) > n // 10 for x in expected))):
                    hits.append(offset)
                    if len(hits) > 16:
                        break
                p = sequence.find(seed, p + 1)
            if len(hits) > 16:
                saturated_seeds += 1
                continue
            for offset in hits:
                votes[offset] += 1
        if total_seeds and saturated_seeds * 2 >= total_seeds:
            return True
        for offset, count in votes.most_common(16):
            # A single chance seed in a large window is not evidence of a
            # copy. Neighboring diagonals can differ across an indel.
            if count < 2 and n >= 500 and not any(0 < abs(offset - x) <= n // 10 for x in votes):
                continue
            # A deletion before the first seed can place the extrapolated
            # start just inside a gap. Start from the first available base.
            start = max(0, offset)
            region = sequence[start:start + n + n // 10].lstrip('N')
            if n > 12000:
                # Avoid O(n^2/64) BigInt Myers DP on >12 kb overlap witnesses:
                # check O(n) gapped wavefront first, then high-vote end homology.
                if _concordant_span(word, region, prefix=True):
                    return True
                if count >= 32 and (
                    homologous(word[:4000], region[:4400], rival=True)
                    or homologous(word[-4000:][::-1], region[max(0, len(region) - 4400):][::-1], rival=True)
                ):
                    return True
                continue
            if homologous(word, region, rival=True):
                return True
    return False
