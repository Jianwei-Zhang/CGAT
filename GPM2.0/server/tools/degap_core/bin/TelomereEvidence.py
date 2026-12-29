"""Additional evidence required to relax an endpoint gate. All offsets here are 0-based."""
import re


def terminal_array(tail, side, motif):
    """Inspect only the *novel* distal end, in chromosome orientation."""
    unit = motif.upper()
    if not re.fullmatch('[ACGT]+', unit):
        raise ValueError('Invalid telomere motif')
    unit = unit.translate(str.maketrans('ACGT', 'TGCA'))[::-1] if side == 'L' else unit
    window = tail[:2000] if side == 'L' else tail[-2000:]
    hits = list(re.finditer('(?:' + unit + '){5,}', window))
    # A short interstitial array behind a long non-telomeric leader is not a tip.
    if not hits:
        return None
    hit = hits[0] if side == 'L' else hits[-1]
    n = hit.start() if side == 'L' else len(window) - hit.end()
    if n>200:
        physical=window[:700] if side=='L' else window[-700:]
        rotations={unit[i:]+unit[:i] for i in range(len(unit))}
        if sum(len(m[0]) for m in re.finditer('|'.join(sorted(rotations)),physical)) < .6*len(physical):
            return None
    # A partial terminal motif unit is not a technical leader.
    leader = (window[:n] if side == 'L' else window[len(window)-n:]) if n else ''
    if n < len(unit) and leader in unit * 2:
        n = 0
    return {'distal_offset': n, 'distal_array_bp': len(hit.group()), 'motif': unit}


def chained_tail(a, blocks, edge, minimum_identity):
    """Forward blocks must tile the inward query to its tip, in reference order.

    Do not count a displaced match elsewhere on the seed as collinear. Reject
    coverage that would require crossing a large unaligned interval on either axis.
    """
    def norm(b):
        if a['end_type'] == 'L':
            return b['s1']-1,b['e1'],b['s2']-1,b['e2']
        return a['ref_len']-b['e1'],a['ref_len']-b['s1']+1,a['qry_len']-b['e2'],a['qry_len']-b['s2']+1
    _,r,_,q = norm(a)
    if a['qry_len']-q <= edge:
        return []
    paths=[(r,q,[])]
    for x,y,u,v in sorted((norm(b) for b in blocks if b['identity']>=minimum_identity and
                            b['ref_id']==a['ref_id'] and b['qry_id']==a['qry_id'] and
                            b['s2']<b['e2'] and b['s1']<b['e1']), key=lambda t:t[3]):
        if v<=q or y<=r or min(v-u,y-x)<min(500,edge or 500):
            continue
        parent=next(((rr,qq,path) for rr,qq,path in reversed(paths) if y>rr and v>qq and
                     max(x-rr,u-qq)<=edge and abs((x-rr)-(u-qq))<=edge),None)
        if parent:
            path=parent[2]+[(x,y,u,v)]
            if a['qry_len']-v<=edge:
                return path
            paths.append((y,v,path))
    return None


def landmarks(tail, side, reference):
    """Sparse, non-periodic distal/subtelomeric landmarks from the proposed graft."""
    seq=tail if side=='L' else tail[::-1]
    ref=reference if side=='L' else reference[::-1]
    words=[]
    for i in range(0,len(seq)-30,251):
        word=seq[i:i+31]
        if len(set(word))<4 or len({word[j:j+3] for j in range(29)})<15:
            continue
        if word in ref or seq.find(word)!=i or seq.find(word,i+1)>=0:
            continue
        words.append((word,len(seq)-i))
        if len(words)==16: break
    return words


def relaxed_witness(landmarks, seq):
    """Shared ordered markers on an independent molecule, not repeat abundance."""
    last=None
    for word,d in landmarks:
        p=seq.find(word)
        if p<0 or seq.find(word,p+1)>=0:continue
        distance=len(seq)-p
        if abs(distance-d)>max(1000,.05*d):continue
        if last and last[0]-d>=500 and last[1]-distance>=500:
            return {'distal_landmarks':[last[2],word], 'landmark_distances':[[last[0],d],[last[1],distance]]}
        if last is None:last=(d,distance,word)
    return None


def locus_probes(item, seq, reference, grid):
    """Probe the same aligned anchor, extended to 31 bases (no nonlocal matches)."""
    a=item['alignment']; mask=item['anchors']; out=[]
    while mask:
        bit=mask & -mask;mask-=bit; p=(bit.bit_length()-1)*grid
        w=reference[max(0,p-10):p+21]
        if len(w)==31 and seq.find(w,a['s2']-1,a['e2'])>=0:out.append(w)
    return out


def unique_on_chromosome(genome, chromosome, probes):
    from TandemTail import genomic_unique
    return genomic_unique(genome, probes, chromosome) if chromosome else set()


def chain_probes(item, sequence, reference):
    """Independent genomic placement for the added portion of each inward block."""
    a=item['alignment']; left=a['end_type']=='L'
    last=a['e2'] if left else a['qry_len']-a['s2']+1
    groups=[]
    for x,y,u,v in item['inward_chain']:
        rs,re=(x,y) if left else (len(reference)-y,len(reference)-x)
        qs,qe=(max(u,last),v) if left else (len(sequence)-v,len(sequence)-max(u,last))
        matched=sequence[qs:qe]; group=[]
        for p in range(rs,re-30,251):
            w=reference[p:p+31]
            if len(set(w))==4 and w in matched and matched.count(w)==1:
                group.append(w)
                if len(group)==3:break
        groups.append(group);last=v
    return groups


def tandem_target(reference, query, alignment, motif, edge):
    """Full-axis core-to-donor cut. A certificate is not a winning telomere."""
    from TandemTail import mapped_tip, digest

    a = alignment
    side = a["end_type"]
    if not motif or a["identity"] < 97 or min(a["len1"], a["len2"]) < 10000:
        return None
    if not (a["s1"] <= a["e1"] and a["s2"] <= a["e2"]):
        return None
    if (a["s2"] - 1 if side == "R" else len(query) - a["e2"]) > edge:
        return None
    cert = mapped_tip(reference, query, (a["s1"] - 1, a["e1"], a["s2"] - 1, a["e2"]), side, core_bp=10000)
    if not cert:
        return None
    c = cert["query_cut"]
    payload = query[c:] if side == "R" else query[:c]
    net = len(payload) - cert["tract"]["length"]
    if not payload or set(payload) - set("ACGT"):
        return None
    # Trimming a misassembled non-telomeric tandem tail and replacing it with a
    # real telomere may legitimately be shorter than the redundant tail (net <= 0),
    # provided the original reference tip did not already carry a canonical telomere.
    ref_has_tel = terminal_array(reference, side, motif) is not None
    if net <= 0 and ref_has_tel:
        return None
    # Inspect the distal tip of the grafted payload; when extending an end that
    # already carries a canonical telomere, require the net overhang to be telomeric.
    distal = (payload[-net:] if side == "R" else payload[:net]) if (net > 0 and ref_has_tel) else payload
    array = terminal_array(distal, side, motif)
    if not array:
        return None
    return dict(
        certificate=cert,
        end_type=side,
        net=net,
        array=array,
        payload_sha256=digest(payload),
        reference_sha256=digest(reference),
        source_sha256=digest(query),
        alignment=a,
    )


def verified_target_sequence(plan, reference, query):
    from TandemTail import digest

    c = plan["certificate"]
    side = plan["end_type"]
    t, q = c["ref_cut"], c["query_cut"]
    payload = query[q:] if side == "R" else query[:q]
    if (
        not 0 <= q <= len(query)
        or not 0 <= t <= len(reference)
        or [digest(reference), digest(query), digest(payload)]
        != [plan["reference_sha256"], plan["source_sha256"], plan["payload_sha256"]]
    ):
        raise ValueError("Changed telomere tandem inputs")
    linked = reference[:t] + payload if side == "R" else payload + reference[t:]
    if not payload or len(linked) - len(reference) != plan["net"]:
        raise ValueError("Invalid telomere net growth")
    if "tip_trim_bp" in plan:
        tip = len(reference) - t if side == "R" else t
        if tip != plan["tip_trim_bp"] or not 0 < tip <= 25000:
            raise ValueError("Tandem breakpoint disagrees with certified replacement cut")
        leader = plan["leader_trim_bp"]
        if leader:
            if not 0 < leader <= 200 or leader != plan["array"]["distal_offset"] or leader >= len(payload):
                raise ValueError("Invalid telomere distal leader trim")
            linked = linked[:-leader] if side == "R" else linked[leader:]
    return linked
