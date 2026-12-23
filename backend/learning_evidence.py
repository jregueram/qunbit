"""Read-only evidence for the authenticated paper learning dashboard."""
from contextlib import closing
import json
import re
import sqlite3


def read_tables(path, queries, now):
    result = dict.fromkeys(queries)
    if not path.is_file():
        return result, "missing"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            for key, query in queries.items():
                try:
                    result[key] = [dict(r) for r in db.execute(query, {"now": now})]
                except sqlite3.OperationalError as exc:
                    if not str(exc).startswith(("no such table:", "no such column:")):
                        raise
    except sqlite3.Error:
        return result, "unavailable"
    return result, "readable"


def report(directory, now):
    ledger, status = read_tables(directory / "forward-model-comparison.sqlite3", {
        "training": """SELECT source,count(*) samples,max(trained) latest FROM external_learning_samples
                       WHERE trained<=:now GROUP BY source ORDER BY samples DESC""",
        "calibration": """SELECT method,sum(samples) samples,max(last_label) latest FROM forecast_learning
                       WHERE last_label<=:now GROUP BY method""",
        "pending": """SELECT count(*) n FROM predictions p WHERE p.frozen<=:now AND NOT EXISTS
                      (SELECT 1 FROM outcomes o WHERE o.trial=p.trial AND o.slot=p.slot AND o.received<=:now)""",
        "rejects": """SELECT source,reason,count(*) samples FROM external_learning_rejects WHERE at<=:now
                      GROUP BY source,reason ORDER BY samples DESC LIMIT 50""",
        "quarantine": "SELECT source,reason,at FROM external_learning_quarantine WHERE at<=:now ORDER BY at DESC LIMIT 50",
        "routes": """WITH ranked AS (SELECT symbol,revision,route,action,effective,payload,
                   row_number() OVER(PARTITION BY symbol,revision ORDER BY effective DESC,seq DESC) rn
                   FROM model_routes WHERE effective<=:now) SELECT symbol,revision,route,action,effective,payload
                   FROM ranked WHERE rn=1 ORDER BY effective DESC LIMIT 25""",
        "promotion": "SELECT symbol,route,effective FROM model_routes WHERE action='promotion' AND effective<=:now ORDER BY effective DESC LIMIT 1",
        "deterioration": "SELECT symbol,action,effective FROM model_routes WHERE action LIKE 'rollback%' AND effective<=:now ORDER BY effective DESC LIMIT 10",
        "comparisons": "SELECT symbol,evaluated,payload FROM external_learning_comparisons WHERE evaluated<=:now ORDER BY evaluated DESC LIMIT 10",
    }, now)
    from paper_trading.model_arbiter import revision
    current_revision = revision()
    for r in ledger["routes"] or []:
        try:
            expiry = json.loads(r.pop("payload")).get("expires_at", 0)
            r["active"] = bool(r["route"] and r["revision"] == current_revision and expiry > now)
        except (ValueError,TypeError,AttributeError):
            r["active"] = None
    for r in ledger["comparisons"] or []:
        try:
            p = json.loads(r.pop("payload"))
            r["measures"] = {k:v for k,v in p.items() if k in ("reference","own","mixed","arms","uncertainty","net","costs","metrics","winner","samples","blocks","comparisons","windows")}
        except (ValueError,TypeError,AttributeError):
            r["measures"] = None
    discovery, public_status = read_tables(directory / "public-learning.sqlite3", {
        "public_journals": """SELECT source,status,detail,fetched FROM public_journal_status WHERE fetched<=:now
                             ORDER BY fetched DESC LIMIT 16""",
        "public_stages": """SELECT stage,count(*) samples FROM public_signals WHERE captured<=:now GROUP BY stage""",
        "public_signals": """SELECT source,id,market,side,stage,reason,captured FROM public_signals
                             WHERE captured<=:now ORDER BY captured DESC,source,id LIMIT 25""",
        "public_edits": """SELECT source,count(*) revisions,max(observed) latest FROM public_signal_revisions
                           WHERE observed<=:now GROUP BY source ORDER BY latest DESC LIMIT 16""",
        "verification": """SELECT classification,count(*) samples FROM external_disclosures WHERE first_seen<=:now GROUP BY classification""",
        "source_health":"SELECT last_success,error FROM discovery_state WHERE attempted<=:now LIMIT 1"
    }, now)
    recovery = None
    try:
        import datetime
        receipt = json.loads((directory / "learning-recovery.json").read_text(encoding="utf-8"))
        stamp = datetime.datetime.fromisoformat(receipt["verified_utc"]).timestamp()
        expected = {"forward-model-comparison.sqlite3", "public-learning.sqlite3"}
        databases = receipt["databases"]
        version = receipt.get("version", 1)
        valid = version == 1 and set(databases) == expected
        if version == 2 and receipt.get("scope") == "learning" and isinstance(databases, dict):
            captured = datetime.datetime.fromisoformat(receipt["captured_utc"]).timestamp()
            valid = (0 < captured <= stamp and expected.issubset(databases) and all(
                re.fullmatch("[a-f0-9]{64}", entry["sha256"]) and entry["bytes"] > 0
                and isinstance(entry["tables"], dict) and isinstance(entry["component_versions"], dict)
                for entry in databases.values()))
        if (valid and 0 < stamp <= now and re.fullmatch("[a-f0-9]{64}", receipt["archive_sha256"])):
            recovery = {"verified": stamp, "database_count": len(databases), "archive_sha256": receipt["archive_sha256"],
                        "version": version}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        pass
    from learning.autonomous_optimizer import status as optimizer_status
    try:
        optimizer = optimizer_status(directory)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        optimizer = {"phase": "unavailable", "history": [], "report": None}
    from learning.team_forward import report as specialist_report
    try:
        specialist_trial = specialist_report(directory, now)["postseal"]
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        specialist_trial = None
    return dict(as_of=now, specialist_trial=specialist_trial, recovery=recovery, optimizer=optimizer, ledger_status=status,
                discovery_status=public_status, **ledger, **discovery)
