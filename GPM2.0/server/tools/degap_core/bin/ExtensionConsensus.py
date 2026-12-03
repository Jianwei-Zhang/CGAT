"""Bounded, seed-anchored multi-read consensus for exhausted local assembly."""
from collections import Counter


def anchored_consensus(seed, reads, prepend, limit=2000, minimum=100):
    # Work from the seed end outward. No seed bases are replaced. Three exact
    # unique local landmarks prevent shifting a read to a different repeat copy.
    orient=lambda s: s[::-1] if prepend else s
    seed=orient(seed.upper()); starts=(len(seed)-631,len(seed)-331,len(seed)-31)
    if starts[0]<0:return None
    words=[seed[p:p+31] for p in starts]
    if any(set(w)-set('ACGT') or len({w[i:i+3] for i in range(29)})<10 or seed.find(w,seed.find(w)+1)>=0 for w in words):return None
    tails={}; conflicts=set()
    for name,seq in reads:
        for s in (seq.upper(),seq.upper().translate(str.maketrans('ACGT','TGCA'))[::-1]):
            q=orient(s); pos=[q.find(w) for w in words]
            if min(pos)<0 or any(q.find(w,i+1)>=0 for w,i in zip(words,pos)):continue
            if any(abs((b-a)-300)>12 for a,b in zip(pos,pos[1:])):continue
            tail=q[pos[-1]+31:pos[-1]+31+limit]
            if len(tail)<minimum:continue
            if name in tails and tails[name]!=tail:conflicts.add(name)
            tails[name]=tail
    for n in conflicts:tails.pop(n,None)
    bases=[]; witnesses=set()
    for col in range(max(map(len,tails.values()),default=0)):
        votes={n:s[col] for n,s in tails.items() if len(s)>col}
        base,count=Counter(votes.values()).most_common(1)[0]
        if base not in 'ACGT' or count<2 or 3*count<2*len(votes):break
        bases.append(base);witnesses.update(n for n,b in votes.items() if b==base)
    return (orient(''.join(bases)), sorted(witnesses)) if len(bases)>=minimum else None
