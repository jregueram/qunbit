"""Write-once UTC partitions of the private 15-minute study. No portfolio writes.

Use --summary for a moving partial day. An archive is eligible only after the
whole UTC day, the final exit window and bounded ingestion delay have elapsed.
Keep the printed manifest digest independently to verify an untrusted copy.
"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal as D, ROUND_DOWN
from hashlib import sha256
import gzip
import json
import math
import os
from pathlib import Path
import sqlite3
from statistics import fmean, stdev
from tempfile import TemporaryDirectory
import time

from learning import paired15 as p
from learning.hybrid_tournament_v93 import enc, fee, top_ok

FORMAT = "paired-archive-v1"
LOCK_SECONDS = 900 + p.MAX_LAG
FINALITY = LOCK_SECONDS + 30
STREAM = "observations.jsonl.gz"
MANIFEST = "manifest.json"
DIGEST = "manifest.sha256"
DAY = 86400
UNIT = 1_000_000


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def period(day):
    d = date.fromisoformat(day)
    require(day == d.isoformat(), "utc_date_required")
    return datetime(d.year,d.month,d.day,tzinfo=timezone.utc).timestamp()


def line(data):
    return (enc(data)+"\n").encode()


def file_hash(path):
    h = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda:stream.read(65536),b""):
            h.update(block)
    return h.hexdigest()


def read_cases(directory, start, end):
    path = Path(directory)/p.FILE
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        require(p._installed(db), "paired15_missing")
        db.row_factory = sqlite3.Row
        for row in db.execute("""SELECT * FROM paired15 WHERE entered>=? AND entered<?
                 ORDER BY entered,market,bar,reread""", (start,end)):
            rec = dict(row)
            rec["entry"] = p.unpack(rec["entry"],rec["commitment"])
            if rec["outcome"] is not None:
                rec["outcome"] = p.unpack(rec["outcome"],rec["digest"])
            yield rec


def replay(case, start, end):
    e = case["entry"]
    require(p.pack(e)[1] == case["commitment"], "entry_hash")
    require(e["version"] == p.VERSION and e["currency"] in ("USD","USDT"), "unsupported_policy")
    require(start <= e["at"] < end and e["at"] == case["entered"]
            and e["at"]+900 == case["due"] and e["at"] <= e["frozen_at"] <= e["at"]+10,
            "entry_clock")
    require(all(e[k] == case[k] for k in ("currency","market","bar"))
            and str(e["signal_cycle"]) == case["cycle"], "entry_identity")
    require(case["reread"] in (0,1) and (not case["reread"] or e["physical"]), "unbound_repeat")
    require(all(x["received"] <= e["at"] < x["expires"] and 0 <= x["limit"] <= 100
                for x in e["physical"]), "late_readout")
    q = e["quote"]
    require(top_ok(q,e["at"]) and max(float(q[k]) for k in ("bid_at","ask_at")) <= float(q["received_at"]),
            "invalid_entry_book")
    qty,spent,step = D(e["quantity"]),D(e["spent"]),D(e["step"])
    slip,minimum,rate = (D(str(e[k])) for k in ("slippage","minimum_fee","fee_fraction"))
    ask = D(q["ask"])*(1+slip)
    units = ((D(10)-minimum)/(1+rate)/ask/step).to_integral_value(rounding=ROUND_DOWN)*step
    gross = qty*ask
    entry_fee = fee(gross,rate,minimum)
    require(units == qty and 0 < qty <= D(q["ask_size"]) and qty >= D(e["min_quantity"])
            and gross >= D(e["min_notional"]) and gross+entry_fee == spent <= 10, "invalid_entry_cost")
    decisions = p.decisions(e,qty,spent,e["physical"])
    require(all(e[k] == v for k,v in decisions.items()), "unreproducible_votes")
    out = case["outcome"]
    if out is None:
        require(case["measured"] is None and case["digest"] is None and case["pnl"] is None,
                "partial_exit")
        return None
    require(p.pack(out)[1] == case["digest"] and out["parent"] == case["commitment"]
            and out["at"] == case["measured"], "exit_hash")
    replayed = p.payoff(e,out["quote"],out["rules"],out["at"],out["source"])
    require(dict(replayed,parent=case["commitment"]) == out and enc(out["pnl"]) == case["pnl"],
            "invalid_exit_cost")
    # Fees, modeled slippage and cost of crossing both spreads versus midpoint.
    exit_q = out["quote"]
    fees = entry_fee + D(out["fee"])
    drag = qty*slip*(D(q["ask"])+D(exit_q["bid"]))
    spread = qty*(D(q["ask"])-D(q["bid"])+D(exit_q["ask"])-D(exit_q["bid"]))/2
    return float(fees),float(drag),float(spread)


def risk(samples):
    """Chronological, preselected non-overlapping cases only. No annualization."""
    if not samples or None in samples:
        return {"status":"incomplete_quotes" if samples else "no_cases"}
    capital = peak = 100.
    drawdown = 0.
    returns = []
    for pnl in samples:
        if capital < 10:
            return {"status":"insufficient_fixed_budget"}
        returns.append(pnl/capital)
        capital += pnl
        peak = max(peak,capital)
        drawdown = max(drawdown,1-capital/peak)
    avg = fmean(returns)
    sd = stdev(returns) if len(returns)>1 else 0
    downside = math.sqrt(fmean(min(r,0)**2 for r in returns))
    wins = math.fsum(max(v,0) for v in samples)
    loss = -math.fsum(min(v,0) for v in samples)
    return dict(status="observed",start=100,ending=round(capital,6),max_drawdown_pct=drawdown*100,
                profit_factor=wins/loss if loss else None,expectancy=fmean(samples),
                sharpe_per_case=avg/sd if sd else None,
                sortino_per_case=avg/downside if downside and len(returns)>1 else None)


class Cohort:
    def __init__(self, arms):
        self.arms = arms
        self.total = self.priced = self.selected = self.missing = 0
        self.next_free = 0
        self.paths = {k:[] for k in arms}
        self.totals = {k:Counter() for k in arms}

    def add(self, case, costs):
        self.total += 1
        # The first eligible entry reserves the whole observation window even if
        # its exit is never priced. Never replace missing outcomes with zero.
        first = case["entered"] >= self.next_free
        if first:
            self.next_free = case["entered"] + LOCK_SECONDS
            self.selected += 1
            self.missing += int(costs is None)
        if costs is not None:
            self.priced += 1
        for name in self.arms:
            i = p.NAMES.index(name)
            if first:
                self.paths[name].append(None if costs is None else case["outcome"]["pnl"][i]/UNIT)
            if costs is None:
                continue
            votes = case["entry"]["votes"]
            micro = case["outcome"]["pnl"][i]
            t = self.totals[name]
            t["pnl"] += micro
            if votes[i]:
                t["buys"] += 1
                t["wins"] += int(micro>0)
                for k,value in zip(("fees","slippage","spread"),costs):
                    t[k] += value

    def summary(self):
        models = {}
        for name in self.arms:
            t = self.totals[name]
            models[name] = dict(buys=t["buys"], wins=t["wins"],
                    fees=round(t["fees"],8),slippage=round(t["slippage"],8),spread=round(t["spread"],8),
                    mean_net=t["pnl"]/UNIT/self.priced if self.priced else None,
                    mean_delta_classic=(t["pnl"]-self.totals["classic"]["pnl"])/UNIT/self.priced if self.priced else None,
                    nonoverlap=risk(self.paths[name]))
        return dict(eligible=self.total,priced=self.priced,unpriced=self.total-self.priced,
                    nonoverlap_selected=self.selected,nonoverlap_missing=self.missing,models=models)


def aggregate(cases, day, end, sink=None):
    start = period(day)
    counts = {k:Counter() for k in ("USD","USDT")}
    groups = {}
    n = 0
    raw_hash = sha256()
    last = None
    for case in cases:
        order = tuple(case[k] for k in ("entered","market","bar","reread"))
        require(last is None or order>last, "out_of_order_or_duplicate")
        last = order
        costs = replay(case,start,end)
        raw = line(case)
        if sink is not None:
            sink.write(raw)
        raw_hash.update(raw)
        n += 1
        currency = case["currency"]
        c = counts[currency]
        if case["reread"]:
            c["extra_physical"] += 1
        else:
            c["tracked"] += 1
            c["priced"] += int(costs is not None)
        indexes = tuple(i for i,v in enumerate(case["entry"]["votes"]) if v is not None)
        names = tuple(p.NAMES[i] for i in indexes)
        if len(names)==6:
            key = "six_physical"
        elif len(names)==5 and "classic_qpu" not in names:
            key = "five_local"
        else:
            c["incomplete_votes"] += 1
            continue
        bucket = groups.setdefault(currency,{})
        if key not in bucket:
            bucket[key] = Cohort(names)
        bucket[key].add(case,costs)
    return dict(day_utc=day,exclusive_end=end,version=p.VERSION,format=FORMAT,
                rows=n,records_sha256=raw_hash.hexdigest(),execution_authority=False,
                unit="native_quote",settlement="independent_10_quote_tickets_no_fx",
                compute_cost=None,returns="net_of_fees_spread_slippage_before_compute",
                nonoverlap="first eligible in entry order, reserve 1020s, per-case risk ratios, zero benchmark",
                counts=counts,cohorts={cur:{k:v.summary() for k,v in values.items()}
                    for cur,values in groups.items()})

def summarize(directory,day,now):
    start = period(day)
    end = max(start,min(start+DAY,now-FINALITY))
    return aggregate(read_cases(directory,start,end),day,end)


def partition(output,day):
    period(day)
    return Path(output)/p.VERSION/("date="+day)


def _verify(path,day,expected=None):
    raw = (path/MANIFEST).read_bytes()
    digest = sha256(raw).hexdigest()
    require(digest == (path/DIGEST).read_text("ascii").strip(), "manifest_digest")
    if expected:
        require(expected == digest, "pinned_digest")
    report = json.loads(raw)
    require(report["compressed_sha256"] == file_hash(path/STREAM), "compressed_digest")
    with gzip.open(path/STREAM,"rb") as stream:
        metrics = aggregate((json.loads(s) for s in stream),day,period(day)+DAY)
    require(metrics["rows"] and line(dict(metrics,compressed_sha256=report["compressed_sha256"])) == raw,
            "archive_replay_mismatch")
    return dict(metrics,verified=True,manifest_sha256=digest)


def verify(output,day,expected=None):
    return _verify(partition(output,day),day,expected)


def export_day(directory,output,day,now):
    """Verify before publishing. Refuse replacement, even if the source changed."""
    start = period(day)
    end = start+DAY
    require(end+FINALITY <= now,"utc_day_not_final")
    target = partition(output,day)
    if target.exists():
        prior = verify(output,day)
        current = summarize(directory,day,now)
        require(prior["records_sha256"] == current["records_sha256"],"source_changed")
        return dict(prior,created=False)
    target.parent.mkdir(parents=True,exist_ok=True)
    # Same volume, no pathname reuse, no reader can see a partial partition.
    with TemporaryDirectory(dir=target.parent,prefix=".pending-") as tmp:
        work = Path(tmp)/"partition"
        work.mkdir()
        with (work/STREAM).open("xb") as stream:
            with gzip.GzipFile(fileobj=stream,filename="",mode="wb",mtime=0,compresslevel=6) as out:
                metrics = aggregate(read_cases(directory,start,end),day,end,out)
            stream.flush()
            os.fsync(stream.fileno())
        require(metrics["rows"]>0,"empty_day")
        raw = line(dict(metrics,compressed_sha256=file_hash(work/STREAM)))
        for name,data in ((MANIFEST,raw),(DIGEST,(sha256(raw).hexdigest()+"\n").encode())):
            with (work/name).open("xb") as dest:
                dest.write(data)
                dest.flush()
                os.fsync(dest.fileno())
        receipt = _verify(work,day)
        work.rename(target)
        return dict(receipt,created=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory",type=Path,default=Path("data/qunbit-v02"))
    parser.add_argument("--output",type=Path,help="Private local archive directory")
    parser.add_argument("--day",required=True,help="UTC YYYY-MM-DD")
    parser.add_argument("--expected",help="Previously saved SHA256 of this partition's manifest")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify",action="store_true")
    mode.add_argument("--summary",action="store_true")
    args = parser.parse_args()
    if not args.summary and not args.output:
        parser.error("--output required")
    if args.expected and not args.verify:
        parser.error("--expected requires --verify")
    if args.verify:
        result = verify(args.output,args.day,args.expected)
    elif args.summary:
        result = summarize(args.directory,args.day,time.time())
    else:
        result = export_day(args.directory,args.output,args.day,time.time())
    print(json.dumps(result,allow_nan=False,indent=2))


if __name__ == "__main__":
    main()
