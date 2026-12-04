"""Read the central forward cohort independently of the extended market study."""

import argparse
import json
import time
from contextlib import closing
from pathlib import Path

from backend.verdicts import epoch, quantity, readonly
from market_replay.qpu_contribution import approvals, prospective
from paper_trading.v2_market import PAIRS, SCALE, stamp


def report(directory, cutoff):
    cutoff = min(cutoff, time.time())
    root = Path(directory)
    with closing(readonly(root/"paper_v2.sqlite3")) as wallet, closing(readonly(root/"qpu-evidence.sqlite3")) as qpu:
        _, known = approvals(qpu,cutoff)
        accepted = sum(record["core"] for record in known.values())
        has_cohort = wallet.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_qpu_decisions'").fetchone()
        reasons = {}
        matched = set()
        inconsistent = set()
        verified_decisions = set()
        if has_cohort:
            for entry in wallet.execute("""SELECT c.job,c.asset,c.side,c.horizon,c.cycle,c.facts,
                           f.facts paired,f.decision_at,f.close_at FROM core_qpu_decisions c
                    LEFT JOIN physical_forward f ON f.job=c.job AND f.market=json_extract(c.facts,'$.market_key')
                    AND f.side=c.side WHERE json_extract(c.facts,'$.decision_at')<=?""",(stamp(cutoff),)):
                facts = json.loads(entry["facts"])
                reason = facts["pair_status"]
                side_counts = reasons.setdefault(facts["side"],{})
                side_counts[reason] = side_counts.get(reason,0)+1
                key = "kraken:" + PAIRS[entry["asset"]]
                proof = known.get((entry["job"],key))
                decision_at = epoch(facts["decision_at"])
                actual = quantity(facts.get("quantity_after_qpu"))
                fills = wallet.execute("SELECT units FROM fills WHERE cycle=? AND asset=? AND side=?",
                                       (entry["cycle"], entry["asset"], entry["side"])).fetchall()
                if facts.get("engine_reason") == "filled":
                    receipt_matches = (len(fills) == 1 and actual is not None and actual > 0
                                       and actual * SCALE == fills[0]["units"]
                                       and facts.get("factual_fill_cycle") == entry["cycle"])
                else:
                    receipt_matches = not fills and actual == 0 and facts.get("factual_fill_cycle") is None
                agrees = (proof and proof["core"] and proof["backend"] == facts["backend"]
                        and receipt_matches and facts.get("job_id") == entry["job"]
                        and facts.get("market_key") == key and facts.get("side") == entry["side"]
                        and proof["known"] <= decision_at < proof["expires"]
                        and proof["target_pct"] == facts["target_pct"] and proof["hash"] == facts["input_hash"]
                        and abs(proof["known"]-epoch(facts["known_at"])) <= .001
                        and abs(proof["expires"]-epoch(facts["expires_at"])) <= .001)
                if entry["paired"]:
                    paired = json.loads(entry["paired"])
                    agrees = (agrees and reason == "control_congelado"
                              and abs(entry["decision_at"] - decision_at) <= .000001
                              and entry["close_at"] == entry["horizon"]
                              and quantity(paired.get("quantity_with_qpu")) == actual)
                    agrees = agrees and all(facts.get(field)==paired.get(field) for field in
                        ("input_hash","job_id","market_key","side","known_at","expires_at","decision_at",
                         "backend","target_pct","quantity_without_qpu","quantity_after_qpu"))
                    if agrees:
                        verified_decisions.add((entry["job"],key,entry["side"],entry["decision_at"]))
                if agrees:
                    matched.add((entry["job"],key))
                else:
                    inconsistent.add((entry["job"],key))
        matched -= inconsistent
        physical = {key: known[key] for key in matched}
        return dict(corte_utc=stamp(cutoff),lecturas_centrales_aceptadas_archivadas=accepted,
                    trabajos_mercado_con_decision_verificada=len(matched),primeras_decisiones_por_lado=reasons,
                    trabajos_mercado_sin_correspondencia=len(inconsistent),
                    estudio_prospectivo_central=prospective(wallet,wallet,physical,cutoff,
                        verified_decisions=verified_decisions) if has_cohort else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,required=True)
    parser.add_argument("--as-of")
    args = parser.parse_args()
    print(json.dumps(report(args.data,epoch(args.as_of) if args.as_of else time.time()),
                     ensure_ascii=False,indent=2,allow_nan=False))


if __name__ == "__main__":
    main()
