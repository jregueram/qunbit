"""Angle selection for p=1 on the asynchronous native paper lane only.

The cost vector and all physical acceptance tests are unchanged. No target,
market, side, realized readout or future price is an optimizer parameter.
"""
from functools import lru_cache
from math import pi
from engines.quantum.tournament import probabilities

@lru_cache(maxsize=1)
def grid():
    import numpy as np
    # Incommensurate phase samples explore long periods without refining on readouts.
    gammas=np.r_[np.arange(1,81)*pi/4,np.arange(1,513)*pi*(5**.5-1)]
    beta=np.arange(1,16)*pi/16
    distances=np.array([[(j^k).bit_count() for j in range(8)] for k in range(8)])
    b=beta[:,None,None]
    mixers=np.cos(b)**(3-distances)*(-1j*np.sin(b))**distances
    return gammas,beta,mixers

@lru_cache(maxsize=256)
def angles(energies):
    import numpy as np
    g,b,mix=grid()
    e=np.asarray(energies,float)
    if e.shape!=(8,) or not np.isfinite(e).all() or np.ptp(e)<=0:
        return None
    phase=np.exp(-1j*g[:,None]*e)
    mass=np.abs(np.einsum("gi,bji->gbj",phase,mix))**2/8
    energy=(mass*e).sum(axis=2)
    top=np.sort(mass,axis=2)
    # A separation margin before hardware noise, plus an energy improvement.
    feasible=(top[:,:,7]-top[:,:,6]>=.20)&(energy<e.mean()-.09*np.ptp(e))
    if not feasible.any():
        return None
    i,j=np.unravel_index(np.where(feasible,energy,np.inf).argmin(),energy.shape)
    return float(g[i]),float(b[j])

def calibrated(opinion,targets):
    try:
        choice=angles(tuple(opinion["energies"]))
    except ImportError:
        return opinion
    if choice is None:
        return opinion
    gamma,beta=choice
    e=opinion["energies"]
    p=probabilities(e,3,gamma,beta)
    mode=max(range(8),key=p.__getitem__)
    if mode!=min(range(8),key=e.__getitem__):
        return opinion
    top=sorted(p,reverse=True)
    return dict(opinion,gamma=gamma,beta=beta,probabilities=p,
                mode_probability=p[mode],runner_up_gap=top[0]-top[1],
                measured_state=format(mode,"03b"),direction="allow_long" if targets[mode] else "abstain",
                max_buy_target_pct=targets[mode],expected_energy=sum(a*v for a,v in zip(e,p)))

def resolvable(spec):
    """Preflight only. Never synthesize a provider record or supply a vote."""
    from engines.quantum.decision_quality import evaluate_readout
    from engines.quantum.ibm_provider import SHOTS
    p=spec["probabilities"]
    n=[int(x*SHOTS) for x in p]
    for i in sorted(range(8),key=lambda i:n[i]-p[i]*SHOTS)[:SHOTS-sum(n)]:
        n[i]+=1
    estimate={format(i,"03b"):v for i,v in enumerate(n)}
    return evaluate_readout(spec["energies"],p,estimate,SHOTS,batch_assets=1,
                            targets=spec["targets_pct"],model_version=3)["accepted"]
