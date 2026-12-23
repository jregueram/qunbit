"""Read exact, currency-bound grants from the existing owner-scoped decision journal.

No grants are issued by this module. The trusted native decision producer must
seal native_authorization before await_pretrade, never after approval.
"""
from contextlib import closing
from decimal import Decimal
import json
import math
from pathlib import Path
import re
import sqlite3

from backend.qwen_peer import expiry, proposal_hash
from paper_trading.native_cutover_preflight import fingerprint
from paper_trading.native_currency import decimal

POLICY = "hp-specialists-on-demand-v1"
SCHEMA = "native-epoch-authority-v1"


def check(ok):
    if not ok:
        raise ValueError("native_authority_invalid")


def finite(x):
    return type(x) in (float, int) and math.isfinite(x)


class NativeGrantReader:
    """Fail closed on legacy, superseded, incomplete or expired decisions."""
    def __init__(self, directory, *, account_scope, clock):
        check(isinstance(account_scope, str) and 0 < len(account_scope) <= 160)
        check(callable(clock))
        self.path = Path(directory).resolve() / "qwen-final.sqlite3"
        self.account_scope = account_scope
        self.clock = clock

    def __call__(self, request_id):
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", request_id):
            return None
        try:
            now = self.clock()
            check(finite(now))
            with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, timeout=.5)) as db:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                row = db.execute("SELECT body FROM decisions WHERE id=?", (request_id,)).fetchone()
                check(row is not None)
                final = json.loads(row[0])
                proof = final["pretrade_consensus"]
                seq = proof["seq"]
                check(type(seq) is int and seq > 0)
                pending = db.execute("SELECT id,at,body FROM decision_history WHERE rowid=?", (seq,)).fetchone()
                check(pending is not None and pending[0] == request_id)
                check(db.execute("SELECT 1 FROM decision_history WHERE id=? AND rowid>? AND body=?",
                                 (request_id,seq,row[0])).fetchone() is not None)
            original = json.loads(pending[2])
            required = original.pop("pretrade_required")
            check(original["action"] == "pending" and original["at"] == pending[1])
            original["action"] = "pass"
            digest = proposal_hash(request_id,original)
            check(required["request_id"] == request_id and required["compute_policy"] == POLICY
                  and required["digest"] == digest)
            check(final["action"] == "pass" and final["authority"] == "native_paper_routing"
                  and proof["request_id"] == request_id and proof["policy"] == POLICY
                  and proof["status"] == "timely" and proof["proposal_hash"] == digest
                  and proof.get("hp_opinion") == "PASS")
            from agents.opportunity_routing import matches
            check(matches(self.path.parent,request_id,proof))
            check(final == dict(original,action="pass",authority="native_paper_routing",
                                reason=final.get("reason"),pretrade_consensus=proof))
            start,finish,end = (proof[k] for k in ("started","finished","expires"))
            check(all(finite(t) for t in (original["at"],start,finish,end))
                  and original["at"] <= start <= finish <= now < end and end == expiry(original))
            auth = original["native_authorization"]
            check(auth["kind"] == SCHEMA and auth["account_scope"] == self.account_scope)
            intent = auth["intent"]
            check(fingerprint(intent) == auth["intent_sha256"])
            check(re.fullmatch(r"[0-9a-f]{64}",intent["epoch_sha256"]) is not None)
            issued,expires = intent["issued"],intent["expires"]
            check(finite(issued) and finite(expires) and issued <= original["at"] <= finish < expires
                  and now < expires)
            fill = intent["fill"]
            check(fill["currency"] in ("USD","USDT","EUR") and fill["side"] in ("buy","sell")
                  and all(isinstance(fill[k],str) and fill[k] for k in ("venue","market","base"))
                  and fill["market"].startswith(fill["venue"]+":"))
            quantity = decimal(fill["quantity"],positive=True)
            check(original.get("market")==fill["market"] and original.get("side")==fill["side"]
                  and decimal(original.get("quantity"),positive=True)==quantity
                  and original["evidence"]["book"]==intent["book"])
            gross,fee = decimal(fill["gross"],positive=True),decimal(fill["fee"])
            check(fee < gross)
            edge = Decimal(str(auth["expected_net"]))
            check(edge.is_finite() and (fill["side"] != "buy" or edge > 0))
            return dict(approved=True,intent_sha256=auth["intent_sha256"],epoch_sha256=intent["epoch_sha256"],
                        currency=fill["currency"],venue=fill["venue"],market=fill["market"],side=fill["side"],
                        quantity=fill["quantity"],issued=finish,expires=min(end,expires),
                        max_gross=fill["gross"],max_fee=fill["fee"],expected_net=str(edge),
                        source_seq=seq,proposal_hash=digest,account_scope=self.account_scope)
        except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,AttributeError,ArithmeticError,OverflowError):
            return None
