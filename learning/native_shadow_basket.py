"""Comparison of rotating candidate subsets on the HP; no broker or order credentials."""
import json
import math
from collections import defaultdict
from engines.quantum.tournament import probabilities


def compare(rows):
    # One equal-notional research slot per venue; budgets are USD or USDT in
    # that venue. No transfers and no claim against the owner's balances.
    terms=[]
    for market,raw in rows:
        spread,imbalance,age,momentum,volatility,fee_fraction=json.loads(raw)[:6]
        terms.append((market, momentum-spread-volatility*.25-2*fee_fraction))
    if not terms:
        return None
    scale=max(.0001,sum(abs(edge) for _,edge in terms))
    energies=[]
    for mask in range(1<<len(terms)):
        counts=defaultdict(int)
        reward=0.
        for i,(market,edge) in enumerate(terms):
            if mask>>i & 1:
                counts[market.split(":")[0]]+=1
                reward+=edge
        energies.append(sum(max(n-1,0) for n in counts.values())*2-reward/scale)
    distribution=probabilities(energies,len(terms),1.,math.pi/8)
    exact=min(range(len(energies)),key=energies.__getitem__)
    def feasible(mask):
        venues=[market.split(":")[0] for i,(market,_) in enumerate(terms) if mask>>i & 1]
        return len(venues)==len(set(venues))
    raw_mode=max(range(len(energies)),key=distribution.__getitem__)
    allowed=[mask for mask in range(len(energies)) if feasible(mask)]
    mode=max(allowed,key=distribution.__getitem__)
    def selected(mask):
        return [market for i,(market,_) in enumerate(terms) if mask>>i & 1]
    return dict(universe=[m for m,e in terms],exact=selected(exact),simulated_qaoa=selected(mode),
                raw_mode=selected(raw_mode),raw_mode_feasible=feasible(raw_mode),
                feasible_probability=sum(distribution[i] for i in allowed),
                energy_gap=energies[mode]-energies[exact],physical=False)


def capture(db,epoch,cycle):
    # Sample windows are selected by the native scanner's cross-venue rotation.
    # Above six symbols, rotate the experiment separately from execution.
    rows=db.execute("""SELECT market,features FROM observations o WHERE epoch=? AND cycle=?
                       AND side=(SELECT min(s.side) FROM observations s WHERE s.epoch=o.epoch
                       AND s.cycle=o.cycle AND s.market=o.market) ORDER BY market""",(epoch,cycle)).fetchall()
    if not rows:
        return
    offset=int(cycle)%len(rows)
    result=compare((rows[offset:]+rows[:offset])[:6])
    def attainable(pool):
        by_venue=defaultdict(float)
        for market,raw in pool:
            spread,_,_,change,vol,fee=json.loads(raw)[:6]
            venue=market.split(":")[0]
            by_venue[venue]=max(by_venue[venue],change-spread-.25*vol-2*fee)
        return sum(by_venue.values())
    chosen=set(result["universe"])
    result["observed_pool_count"]=len(rows)
    result["preselection_score_gap"]=attainable(rows)-attainable([r for r in rows if r[0] in chosen])
    result["scope"]="observed cycle only; score difference, not realized P&L"
    db.execute("INSERT OR REPLACE INTO baskets VALUES(?,?,?)",(epoch,cycle,json.dumps(result)))
