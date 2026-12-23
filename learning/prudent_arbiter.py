"""Independent USD shadow. There are no order, grant or wallet write capabilities here."""
from contextlib import closing
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3

from paper_trading import forward_protocol as plan
from paper_trading import model_arbiter as arbiter

POLICY = "usd-shadow-prudent-1"
METHOD = {"ridge": "ridge_cpu", "hybrid": "ridge_pqfm_cpu"}
FILE = "forward-model-native-v94.sqlite3"


def snapshot(review):
    """Seal only source identities already known to the signal, never an authority."""
    review = review or {}
    route = review.get("model_lifecycle") or {}
    return dict(scope=review.get("scope"), revision=review.get("revision"), method=review.get("winner"),
                status=review.get("status"), reason=review.get("reason_code"),
                sampled=review.get("measured_at"), expires=review.get("expires_at"),
                period=review.get("period_seconds"), action=route.get("action"),
                seq=route.get("version"), trial=route.get("trial"), effective=route.get("effective"),
                records=route.get("records_sha256"), policy=POLICY)


def authority_snapshot(directory, symbol, now):
    """Observer path only. No extra SQLite operation during the authorizer."""
    from paper_trading.forward_capture import cached_decision
    try:
        return snapshot(cached_decision(Path(directory)/FILE, symbol, now))
    except (ValueError, OSError, KeyError, TypeError, RuntimeError):
        return dict(status="unavailable", reason="technical_error", policy=POLICY)


def _assert(ok, reason="invalid_evidence"):
    if not ok:
        raise ValueError(reason)


def _check(source, symbol, time):
    _assert(source and source.get("policy")==POLICY, "missing_review")
    _assert(source.get("scope")==symbol, "instrument_changed")
    if source.get("reason") in ("clock","expired_or_changed","technical_error"):
        raise ValueError(source["reason"])
    _assert(not str(source["action"]).startswith("rollback"), "deterioration")
    _assert(source["revision"]==arbiter.revision(), "revision_changed")
    _assert(source["status"]=="selected" and source["method"] in METHOD, "no_validated_winner")
    _assert(0 <= time-source["sampled"] < plan.MAX_LAG, "clock" if source["sampled"]>time else "cache_expired")
    _assert(source["sampled"]>=source["effective"], "clock")
    _assert(time<source["expires"], "expired")
    _assert(source["period"]==300 and source["action"]=="promotion", "incompatible_study")


def _usd_signs(db, trial, protocol, winner, cutoff):
    """Independent terminal tests, USD only. No ancillary EUR or quote-only validations."""
    _assert(protocol["dependencies"]==plan.components(), "revision_changed")
    f = protocol["family"]
    _assert(f["eligible"] is True and f["id"]==plan.FAMILY and f["alpha"]==plan.ALPHA
            and 1 <= f["attempt"] <= plan.ATTEMPTS and 1 <= f["market_number"] <= plan.MARKETS,
            "budget_exhausted")
    _assert(len(protocol["blocks"])==arbiter.MIN_BLOCKS and protocol["period_seconds"]==300,
            "incompatible_study")
    differences = [[], [], [], []]
    peer = "hybrid" if winner=="ridge" else "ridge"
    for start,end in protocol["blocks"]:
        row = db.execute("""SELECT p.frozen,o.received,o.payload,p.payload FROM predictions p
            JOIN outcomes o USING(trial,slot) WHERE p.trial=? AND p.slot=?""", (trial,start)).fetchone()
        _assert(row and end-start==300 and start<=row[0]<=start+60
                and end<=row[1]<=min(end+60,cutoff), "incomplete_sample")
        opening = json.loads(row[3])["evidence"]
        detail = json.loads(row[2])["evidence"]["valuation"]
        _assert(detail["allow_usd_promotion"] is True and not detail["limitations"]
                and detail["currency"] in ("USD","USDT") and opening["reference"]==detail["currency"]
                and D(str(opening["native_cost"]["account_usd"]))==100, "unverified_usd")
        for j, key in enumerate(("net_profit_usd", "stressed_net_profit_usd")):
            a,b = (D(str(detail["methods"][m][key])) for m in (winner,peer))
            _assert(a.is_finite() and b.is_finite() and min(a,b)>-100, "invalid_usd_outcome")
            differences[j*2].append(a)
            differences[j*2+1].append(a-b)
    p = [arbiter.sign_p(group) for group in differences]
    _assert(max(p)<=plan.ALPHA and all(sum(v)>0 for v in differences), "model_rejected")
    return p


def validated(path, symbol, signal, authorization, start, observed):
    """Verify route and immutable study at signal AND authorization, including rollback."""
    _assert(start<=observed, "clock")
    for review, t in ((signal,start), (authorization,observed)):
        _check(review,symbol,t)
    stable = ("revision","method","trial","records","seq","action","period","effective","expires")
    _assert(all(signal[k]==authorization[k] for k in stable), "review_changed")
    _assert(authorization["sampled"]>=signal["sampled"],"clock")
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=.3)) as db:
        db.execute("BEGIN")
        for t in (start, observed):
            record = db.execute("""SELECT seq,effective,trial,action,route,payload FROM model_routes
                WHERE symbol=? AND revision=? AND effective<=? ORDER BY effective DESC,seq DESC LIMIT 1""",
                (symbol,signal["revision"],t)).fetchone()
            _assert(record, "missing_route")
            _assert(not record[3].startswith("rollback"), "deterioration")
            _assert(tuple(record[:5])==(signal["seq"],signal["effective"],signal["trial"],
                                        signal["action"],signal["method"]), "review_changed")
            info = json.loads(record[5])
            _assert(info["records_sha256"]==signal["records"] and info["expires_at"]==signal["expires"],
                    "review_changed")
        trial=signal["trial"]
        protocol=arbiter.ForwardLedger._protocol(db,trial)
        _assert(arbiter.digest(protocol)==trial and protocol["instrument"]==symbol
                and protocol["expires_at"]==signal["expires"], "review_changed")
        report=arbiter.ForwardLedger._trial_report(db, trial, protocol, signal["effective"])
        _assert(report["winner"]==signal["method"] and report["records_sha256"]==signal["records"],
                "model_rejected")
        return _usd_signs(db,trial,protocol,signal["method"],signal["effective"])


def evaluate(path, *, symbol, side, start, observed, forecast=None, authorization=None, debit=None):
    """A filter on the original paper stream. Never increases a request or initiates one."""
    def answer(verdict, reason, **extra):
        return dict(policy=POLICY, authority=False, action=verdict, reason=reason, **extra)
    if side=="sell":
        return answer("preserve_exit","exit_independent")
    if side!="buy":
        return answer("abstain","not_an_entry")
    try:
        forecast = forecast or {}
        basis = forecast.get("learning_selection")
        signal = forecast.get("signal_review") or {}
        if basis=="paper_incumbent_unvalidated":
            return answer("abstain","experimental_policy", observation=signal.get("reason") or "no_validated_winner")
        _assert(basis=="paired_forward","no_validated_winner")
        ps = validated(path,symbol,signal,authorization,start,observed)
        _assert(forecast["model_method"]==METHOD[signal["method"]], "review_changed")
        _assert(forecast["market"]==symbol and forecast["currency"] in ("USD","USDT"), "instrument_changed")
        ceiling = ((forecast.get("allocation_trace") or {}).get("risk143") or {}).get("prudent_ceiling")
        if ceiling is not None:
            _assert(ceiling["currency"]==forecast["currency"] and debit is not None and
                    D(0)<D(str(debit))<=D(ceiling["maximum_addition_quote"]), "risk_ceiling")
        elif (forecast.get("allocation_trace") or {}).get("risk143"):
            return answer("abstain","missing_risk_ceiling")
        return answer("mirror","validated_winner",p_values=ps,alpha=plan.ALPHA)
    except ValueError as exc:
        code = str(exc)
        return answer("abstain",code if code.isidentifier() and code.isascii() else "technical_error")
    except (OSError, sqlite3.Error, ArithmeticError, TypeError, KeyError, AttributeError, IndexError):
        return answer("abstain","technical_error")
