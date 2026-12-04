"""Versioned p=1 QAOA exposure ceilings from finalized, observed CHF bars."""

from datetime import datetime
from functools import lru_cache
import math
from statistics import fmean

from engines.quantum.tournament import probabilities
from paper_trading.v2_market import BAR_SECONDS, stamp


ALGORITHM = "QAOA p=1"
BACKEND = "statevector_cpu"
LEGACY_TARGETS = (0, 4, 8, 12)
TARGETS = (0,1,2,4,6,8,10,12)
AUTONOMOUS_TARGETS = (0, 1, 5, 15, 30, 50, 75, 100)
MODEL_NAME = "drift-rms-risk-p1"


@lru_cache(maxsize=256)
def solve(energies):
    """Uniform superposition, diagonal phase separator, two Rx mixers, Born readout."""
    best = None
    if len(energies)==8:
        def score(gamma,beta):
            probs=probabilities(energies,3,gamma,beta)
            return (sum(p*e for p,e in zip(probs,energies)),probs,gamma,beta)
        # Fixed coarse grid then local angle refinement, independent of future returns.
        dg,db=math.pi/2,math.pi/16
        best=min((score(i*dg,j*db) for i in range(32) for j in range(16)),key=lambda x:x[0])
        for _ in range(3):
            g,b=best[2:]
            dg,db=dg/3,db/3
            best=min((score(g+i*dg,b+j*db) for i in range(-2,3) for j in range(-2,3)),key=lambda x:x[0])
        return best
    for gi in range(1, 9):
        gamma = gi * math.pi / 4
        for bi in range(1, 8):
            beta = bi * math.pi / 8
            probs = probabilities(energies, 2, gamma, beta)
            expected = sum(p * e for p, e in zip(probs, energies))
            if best is None or expected < best[0]:
                best = (expected, probs, gamma, beta)
    return best


def assess(bars, asof, targets=TARGETS):
    bars = bars[-32:]
    if (
        len(bars) < 3
        or any(
            not all(math.isfinite(x) for x in (end, close, known))
            or close <= 0
            or end % BAR_SECONDS
            or not end <= known <= asof
            for end, close, known in bars
        )
        or any(right[0] - left[0] != BAR_SECONDS for left, right in zip(bars, bars[1:]))
        or (asof - bars[-1][0] >= BAR_SECONDS + 30)
    ):
        return dict(
            direction="abstain",
            max_buy_target_pct=0,
            observations=len(bars),
            probabilities=[],
            last_close_utc=None,
            reason="insufficient_causal_bars",
        )
    changes = [right[1] / left[1] - 1 for left, right in zip(bars, bars[1:])]
    rms = math.sqrt(fmean(r * r for r in changes))
    # Normalize historical drift by RMS; 1 bp floor guards division at zero.
    strength = fmean(changes) / max(rms, 0.0001)
    # Normalize each immutable model domain to unit exposure.
    scale = targets[-1]
    energies = tuple(
        0.5 * (target / scale) ** 2 - strength * target / scale for target in targets
    )
    expected, probs, gamma, beta = solve(energies)
    mode = max(range(len(targets)), key=lambda i: (round(probs[i], 12), -i))
    cap = targets[mode]
    top = sorted(probs, reverse=True)
    return dict(
        direction="allow_long" if cap else "abstain",
        max_buy_target_pct=cap,
        observations=len(bars),
        first_close_utc=stamp(bars[0][0]),
        last_close_utc=stamp(bars[-1][0]),
        known_at_utc=stamp(max(b[2] for b in bars)),
        probabilities=probs,
        mode_probability=top[0], runner_up_gap=top[0]-top[1],
        energies=list(energies),
        gamma=gamma,
        beta=beta,
        measured_state=format(mode, f"0{(len(targets)-1).bit_length()}b"),
        expected_energy=expected,
        mean_return=fmean(changes),
        rms_return=rms,
    )


def allocation(inputs):
    cutoff = datetime.fromisoformat(inputs["asof"])
    if cutoff.utcoffset() is None:
        raise ValueError("Fecha de mercado sin zona")
    version=inputs.get("model_version",2)
    if version not in (1,2,3):raise ValueError("Versión de circuito no compatible")
    targets={1: LEGACY_TARGETS, 2: TARGETS, 3: AUTONOMOUS_TARGETS}[version]
    assets = {
        asset: assess(bars, cutoff.timestamp(),targets)
        for asset, bars in inputs["bars"].items()
    }
    for asset,source in inputs.get("sources",{}).items():
        if asset in assets:assets[asset]["history_source"]=source
    if not any(row["probabilities"] for row in assets.values()):
        raise ValueError("Sin cierres consecutivos recibidos antes de la decisión")
    return (
        "Techos de compra QAOA · "
        + ", ".join(f"{a} {v['max_buy_target_pct']} %" for a, v in assets.items()),
        {
            "allocation": dict(
                algorithm=ALGORITHM,
                backend=BACKEND,
                qubits=(len(targets)-1).bit_length(),
                depth=1,
                readout="exact_born_mode",
                model_version=version,
                **({"model_name":MODEL_NAME} if version>=2 else {}),
                targets_pct=list(targets),
                source=inputs["source"],
                asof=inputs["asof"],
                interval_s=BAR_SECONDS,
                assets=assets,
            )
        },
    )


def buy_cap(opinion, asset, now):
    """Recheck the candle at the execution timestamp; an old opinion cannot open risk."""
    row = opinion.get("assets", {}).get(asset, {})
    cap = row.get("max_buy_target_pct")
    targets = AUTONOMOUS_TARGETS if opinion.get("model_version") == 3 else TARGETS
    if cap not in targets or not row.get("last_close_utc"):
        return 0
    last = datetime.fromisoformat(row["last_close_utc"]).timestamp()
    return cap if 0 <= now - last < BAR_SECONDS + 30 else 0
