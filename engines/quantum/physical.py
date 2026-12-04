"""Durable, asynchronous evidence for mandatory physical-QPU paper decisions."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time

from engines.quantum.ibm_provider import (
    IBMOpen,
    BudgetUnavailable,
    OpenPlanUnavailable,
    MAX_SECONDS,
    SHOTS,
)
from engines.quantum.decision_quality import evaluate_readout
from engines.quantum import strategic
from agents.quantum_allocation import MODEL_NAME, TARGETS, LEGACY_TARGETS, AUTONOMOUS_TARGETS
from paper_trading.v2_market import BAR_SECONDS, stamp

REQUIRED = "hardware_required"
LAB = "local_research"
ASYNC_PAPER = "committee_async_qpu"
QUOTA_WINDOW = 28 * 86400
POLICY_FILE = "quantum-policy.json"
WEEKLY_REASON = "El siguiente turno ordinario corresponde al plan semanal. La cuota y la vigencia se verifican antes del envío."
DEFERRED_REASON = "Turno ordinario reservado al plan semanal tras un adelanto intradía. Las nuevas urgencias esperan ese turno."


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def bar_hash(asset, source, bars, *, autonomous=False):
    version, targets = (3, AUTONOMOUS_TARGETS) if autonomous else (2, TARGETS)
    return digest([MODEL_NAME, version, list(targets), asset, source, bars])


def initial(status="unconfigured"):
    return dict(
        status=status,
        provider="IBM Quantum",
        backend=None,
        job_id=None,
        shots=None,
        completed_at=None,
        error=None,
        physical=False,
        input_hash=None,
        source="ninguna",
        applicable=False,
        counts={},
        next_eligible_at=None,
        quota_remaining_s=None,
        reason=None,
    )


def hardware_permission(op, asset, now, live_hash):
    evidence = op.get("hardware", {})
    row = op.get("assets", {}).get(asset, {})
    return bool(
        (
            row.get("physical_job_id")
            or (evidence.get("physical") and evidence.get("job_id"))
        )
        and row.get("exposure_source") == "qpu"
        and row.get("input_hash") == live_hash
        and row.get("physical_known_at", math.inf)
        <= now
        < row.get("physical_expires_at", -math.inf)
    )


class Physical:
    def __init__(
        self,
        directory,
        *,
        default=REQUIRED,
        force_required=False,
        factory=IBMOpen,
        clock=time.time,
    ):
        self.dir = Path(directory)
        path = self.dir / POLICY_FILE
        self.cfg = (
            json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        )
        self.profile = REQUIRED if force_required else self.cfg.get("profile", default)
        if self.profile not in (LAB, REQUIRED, ASYNC_PAPER):
            raise ValueError("Perfil cuántico inválido")
        self.enabled = self.profile in (REQUIRED, ASYNC_PAPER) and bool(
            self.cfg.get("ibm_open") or os.getenv("QUNBIT_IBM_TOKEN")
        )
        self.factory = factory
        self.clock = clock
        self.db = self.dir / "qpu-evidence.sqlite3"
        self.provider = None
        self.worker = None
        self.stop = threading.Event()
        self.event = threading.Event()
        self.latest = None
        self.offered = None
        self.offers = {}
        self.requests = {}
        self.results = {}
        self.offers_lock = threading.Lock()
        self.listeners = set()
        self.quota = (0, None)
        self.last_probe = None
        self.reserve_check = None
        self.retry_after = 0
        self.health = dict(
            status="connecting" if self.enabled else "unconfigured",
            connected=False,
            available=False,
            last_contact_at=None,
            last_attempt_at=None,
            next_retry_at=None,
            consecutive_failures=0,
            quota_remaining_s=None,
            backend=None,
            active_job_id=None,
            provider_status=None,
            reason=None,
        )
        self.last = initial("pending" if self.enabled else "unconfigured")
        if self.enabled:
            with closing(self.connect()) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS jobs(input_hash TEXT PRIMARY KEY, created REAL NOT NULL,
                    expires REAL NOT NULL,status TEXT NOT NULL,specs TEXT NOT NULL,job_id TEXT,backend TEXT,
                    completed REAL,counts TEXT,error TEXT)""")
                if "provider_finished" not in {
                    r[1] for r in db.execute("PRAGMA table_info(jobs)")
                }:
                    db.execute("ALTER TABLE jobs ADD COLUMN provider_finished TEXT")
                if "used_seconds" not in {
                    r[1] for r in db.execute("PRAGMA table_info(jobs)")
                }:
                    db.execute("ALTER TABLE jobs ADD COLUMN used_seconds REAL")
                db.execute(strategic.SCHEMA)
                last = db.execute(
                    f"SELECT * FROM jobs WHERE {strategic.INTRADAY} ORDER BY created DESC LIMIT 1"
                ).fetchone()
                if last:
                    self.last = self._view(last)
                self.results = {
                    r["input_hash"]: self._view(r)
                    for r in db.execute(
                        f"SELECT * FROM jobs WHERE {strategic.INTRADAY} AND status='completed' AND expires>? ORDER BY created DESC LIMIT 60",
                        (self.clock(),),
                    )
                }

    def connect(self):
        db = sqlite3.connect(self.db, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def propose_strategic(self, *, week_end, known_at, history, current_weights, problem, source):
        return strategic.propose(self, week_end=week_end, known_at=known_at, history=history,
                                 current_weights=current_weights, problem=problem, source=source)

    def strategic_status(self, input_hash, now=None):
        return strategic.status(self, input_hash, now)

    def start(self):
        if self.enabled and not self.worker:
            self.worker = threading.Thread(
                target=self._run, name="qunbit-ibm-open", daemon=True
            )
            self.worker.start()

    def close(self):
        self.stop.set()
        self.event.set()
        if self.worker:
            self.worker.join(timeout=3)

    def subscribe(self, event):
        with self.offers_lock:
            self.listeners.add(event)

    def unsubscribe(self, event):
        with self.offers_lock:
            self.listeners.discard(event)

    def accepted_job(self, asset, fingerprint, now):
        """Fast last-moment check of received, statistically accepted evidence for this input."""
        if not fingerprint:
            return None
        rows = sorted(
            self.results.copy().values(),
            key=lambda r: r.get("known_at") or 0,
            reverse=True,
        )
        for r in rows:
            facts = r.get("valid_assets", {}).get(asset)
            if (
                r.get("status") == "completed"
                and facts
                and facts["hash"] == fingerprint
                and r["known_at"] <= now < facts["expires"]
            ):
                return r["job_id"]
        return None

    def recent_markets(self, now):
        """Only observed, unexpired receipts, indexed by exchange-qualified instrument."""
        found = {}
        for r in sorted(
            self.results.copy().values(),
            key=lambda r: r.get("known_at") or 0,
            reverse=True,
        ):
            if (
                r["status"] != "completed"
                or not r.get("known_at")
                or r["known_at"] > now
            ):
                continue
            for key, decision in r.get("market_outcomes", {}).items():
                if ":" in key and now < decision["expires"]:
                    found.setdefault(
                        key,
                        dict(
                            decision,
                            job_id=r["job_id"],
                            backend=r["backend"],
                            known_at=r["known_at"],
                        ),
                    )
        return found

    def _run(self):
        while not self.stop.is_set():
            delay = self.supervised_tick()
            self.event.wait(delay)
            self.event.clear()

    def supervised_tick(self):
        """Transient failures reopen the SDK client, leaving the durable job reservation untouched."""
        now = self.clock()
        if now < self.retry_after:
            return self.retry_after - now
        try:
            self.tick()
        except Exception as exc:
            cause = exc
            status = "reconnecting"
            for _ in range(6):
                if isinstance(cause, OpenPlanUnavailable):
                    status = "open_plan_required"
                    break
                if isinstance(cause, BudgetUnavailable):
                    status = "quota_unverified"
                    break
                if type(cause).__name__ in (
                    "AccountNotFoundError",
                    "InvalidAccountError",
                    "IBMNotAuthorizedError",
                    "AuthenticationLicenseError",
                ) or getattr(cause, "status_code", None) in (401, 403):
                    status = "credentials_required"
                    break
                cause = cause.__cause__ or cause.__context__
                if cause is None:
                    break
            failures = self.health["consecutive_failures"] + 1
            delay = (
                300
                if status in ("open_plan_required", "credentials_required")
                else 60
                if status == "quota_unverified"
                else min(60, 2 ** min(6, failures))
            )
            self.retry_after = self.clock() + delay
            reasons = {
                "reconnecting": "Se volverá a consultar IBM. El trabajo enviado conserva su identificador.",
                "credentials_required": "IBM no ha aceptado la identidad configurada.",
                "open_plan_required": "IBM no ha confirmado una instancia Open Plan.",
                "quota_unverified": "La cuota gratuita no se ha podido verificar.",
            }
            self.health = {
                **self.health,
                "status": status,
                "connected": False,
                "available": False,
                "last_attempt_at": stamp(now),
                "consecutive_failures": failures,
                "next_retry_at": stamp(self.retry_after),
                "reason": reasons[status],
            }
            self.provider = None
            self.quota = (0, None)
            self.last_probe = self.reserve_check = None
            return delay
        return 2 if self.health["status"] in ("queued", "running", "submitting") else 12

    def _attempt(self, **changes):
        self.health = {**self.health, "last_attempt_at": stamp(self.clock()), **changes}

    def _schedule(self, stage, *, next_at=None, markets=None, turn=None, weekly_reserved=False, deferred=False):
        state = {
            "stage": stage, "next_at": stamp(next_at) if next_at is not None else None,
            "markets": markets,
        }
        if turn:
            state.update(turn=turn, weekly_regular_reserved=weekly_reserved,
                         intraday_preemption_used=deferred)
        health = {**self.health, "schedule": state}
        # Control already renders the connection reason. Retain any provider error.
        if health.get("connected") and health.get("reason") in (None, WEEKLY_REASON, DEFERRED_REASON):
            health["reason"] = (DEFERRED_REASON if deferred else WEEKLY_REASON) if (
                stage == "quota_reserve" and weekly_reserved
            ) else None
        self.health = health

    def _contact(
        self,
        status="available",
        *,
        backend=None,
        job=None,
        provider_status=None,
        quota=None,
    ):
        available_quota = self.health["quota_remaining_s"] if quota is None else quota
        if available_quota == 0 and status == "available":
            status = "quota_exhausted"
        self.retry_after = 0
        self.health = {
            **self.health,
            "status": status,
            "connected": True,
            "available": bool(available_quota and available_quota > 0),
            "last_contact_at": stamp(self.clock()),
            "next_retry_at": None,
            "consecutive_failures": 0,
            "quota_remaining_s": available_quota,
            "backend": backend
            or getattr(getattr(self.provider, "backend", None), "name", None),
            "active_job_id": job,
            "provider_status": provider_status,
            "reason": None,
        }

    def prepare(self, opinion, bars):
        out = deepcopy(opinion)
        out["profile"] = self.profile
        specs = {}
        for asset, r in out["assets"].items():
            if not r.get("probabilities"):
                continue
            specs[asset] = {
                k: r[k]
                for k in (
                    "energies",
                    "gamma",
                    "beta",
                    "probabilities",
                    "last_close_utc",
                )
            }
            specs[asset]["hash"] = bar_hash(
                asset, r.get("history_source", out["source"]), bars[asset], autonomous=out["model_version"] == 3
            )
            specs[asset].update(
                model_version=out["model_version"],
                model_name=out.get("model_name"),
                targets_pct=out["targets_pct"],
            )
            r["proposal_hash"] = specs[asset]["hash"]
        at = datetime.fromisoformat(out["asof"]).timestamp()
        recent = list(self.results.copy().values())
        matches = {}
        for asset, spec in specs.items():
            fingerprint = digest(spec)
            match = next(
                (
                    r
                    for r in sorted(
                        recent, key=lambda r: r.get("known_at") or 0, reverse=True
                    )
                    if r.get("physical")
                    and r["status"] == "completed"
                    and r["known_at"] <= at
                    and r.get("asset_spec_hashes", {}).get(asset) == fingerprint
                ),
                None,
            )
            if match:
                matches[asset] = match
        pending = {a: s for a, s in specs.items() if a not in matches}
        request_hash = digest(pending or specs)
        out["proposal_batch_hash"] = request_hash
        if self.enabled and pending:
            deadline = (
                min(
                    datetime.fromisoformat(s["last_close_utc"]).timestamp()
                    for s in pending.values()
                )
                + BAR_SECONDS
                + 30
            )
            self.offered = (request_hash, deadline, pending)
            with self.offers_lock:
                self.offers = {k: v for k, v in self.offers.items() if v[1] >= at}
                self.offers[request_hash] = (request_hash, deadline, pending)
        evidence = dict(
            max(matches.values(), key=lambda m: m["known_at"], default=self.last),
            applicable=False,
            source="statevector_cpu" if self.profile == LAB else "ninguna",
        )
        for asset, row in out["assets"].items():
            row["local_buy_target_pct"] = row["max_buy_target_pct"]
            row["exposure_source"] = (
                "statevector_cpu" if self.profile == LAB else "ninguna"
            )
            if self.profile in (REQUIRED, ASYNC_PAPER):
                row.update(
                    max_buy_target_pct=0 if self.profile == REQUIRED else max(out["targets_pct"]),
                    direction="esperando_qpu"
                    if self.profile == REQUIRED
                    else "solo_comite",
                    physical_state="sin_dictamen_qpu",
                )
            measured = matches.get(asset)
            if measured is None:
                continue
            expires = (
                datetime.fromisoformat(row["last_close_utc"]).timestamp()
                + BAR_SECONDS
                + 30
            )
            if at >= expires:
                continue
            counts = measured["counts"][asset]
            quality = evaluate_readout(
                row["energies"],
                row["probabilities"],
                counts,
                SHOTS,
                batch_assets=measured["batch_assets"],
                targets=tuple(out["targets_pct"]), model_version=out.get("model_version"),
            )
            row.update(
                physical_quality=quality,
                physical_probabilities=quality.get("probabilities", []),
                physical_tv_distance=quality.get("tv_distance"),
                physical_margin=quality.get("mode_gap"),
                physical_job_id=measured["job_id"],
                physical_backend=measured["backend"],
                physical_batch_hash=measured["input_hash"],
                physical_known_at=measured["known_at"],
                physical_expires_at=expires,
            )
            if not quality["accepted"]:
                row["physical_reason"] = quality["reason"]
                row["physical_state"] = "inconcluso"
                continue
            cap = quality["target_pct"]
            row.update(
                max_buy_target_pct=min(row["local_buy_target_pct"], cap),
                physical_target_pct=cap,
                direction="physical_target",
                exposure_source="qpu",
                input_hash=specs[asset]["hash"],
                physical_state="objetivo_cero" if cap == 0 else "objetivo_fisico",
                physical_known_at=measured["known_at"],
                physical_expires_at=expires,
            )
            evidence.update(applicable=True, source="qpu")
        if (
            evidence["physical"]
            and not matches
            and evidence["input_hash"] != request_hash
            and evidence["status"] == "completed"
        ):
            evidence["status"] = "expired"
        out["hardware"] = evidence
        if self.quota[1] is not None:
            evidence["quota_remaining_s"] = self.quota[1]
        evidence["connection"] = self.health.copy()
        if self.enabled and not self.latest and not evidence["applicable"]:
            evidence["reason"] = (
                "Esperando una señal técnica viable tras costes, saldo, profundidad y riesgo."
            )
        return out

    def request(self, batch_hash, asset, side, edge, cost, *, speculative=False):
        now = self.clock()
        with self.offers_lock:
            offer = self.offers.get(batch_hash)
            if (
                not self.enabled
                or not offer
                or asset not in offer[2]
                or offer[1] <= now
                or side not in ("buy", "sell")
            ):
                return False
            prior = self.requests.get(batch_hash)
            # A possible future order can use a regular slot, never the urgent allowance.
            urgent = bool(prior and prior[4]) or (
                not speculative and (side == "sell" or abs(edge) >= 3 * max(cost, 0.0001))
            )
            self.latest = self.requests[batch_hash] = (*offer, now, urgent)
        if self.profile == ASYNC_PAPER:
            from engines.quantum.belenos_decision import offer as offer_belenos
            spec = offer[2][asset]
            close = datetime.fromisoformat(spec["last_close_utc"]).timestamp()
            key = digest([asset, side, spec])
            offer_belenos(self.dir, (key, close + BAR_SECONDS + 30, spec), asset, side, now,
                          speculative, edge, cost)
        if not prior or now - prior[3] > 15:
            self.event.set()
        return True

    def tick(self):
        if not self.enabled:
            return
        now = self.clock()
        with closing(self.connect()) as db:
            active = db.execute(
                "SELECT * FROM jobs WHERE status IN ('submitting','pending') ORDER BY created LIMIT 1"
            ).fetchone()
            if active:
                self._schedule("submitted")
                self._attempt(active_job_id=active["job_id"], backend=active["backend"])
                self.provider = self.provider or self.factory()
                tag = "qunbit-" + active["input_hash"][:40]
                job_id, backend = active["job_id"], active["backend"]
                if not job_id:
                    found = self.provider.find(tag)
                    self._contact("submitting")
                    if not found:
                        if now > active["expires"]:
                            with db:
                                db.execute(
                                    "UPDATE jobs SET status='expired' WHERE input_hash=?",
                                    (active["input_hash"],),
                                )
                        return
                    job_id, backend = found
                    with db:
                        db.execute(
                            "UPDATE jobs SET job_id=?,backend=?,status='pending' WHERE input_hash=?",
                            (job_id, backend, active["input_hash"]),
                        )
                response = self.provider.poll(job_id, backend, tag)
                status, batch = response[:2]
                remote = getattr(self.provider, "remote_status", None)
                self._contact(
                    ("running" if remote == "RUNNING" else "queued")
                    if status == "pending"
                    else "available",
                    backend=backend,
                    job=job_id if status == "pending" else None,
                    provider_status=remote,
                )
                finished = response[2] if len(response) > 2 else None
                used = response[3] if len(response) > 3 else None
                counts = {}
                if status == "completed":
                    frozen = json.loads(active["specs"])
                    names = sorted(frozen)
                    if len(batch) != len(names) or any(
                        set(c)
                        - {
                            format(
                                i, f"0{(len(frozen[a]['energies']) - 1).bit_length()}b"
                            )
                            for i in range(len(frozen[a]["energies"]))
                        }
                        or any(type(v) is not int or v < 0 for v in c.values())
                        or sum(c.values()) != SHOTS
                        for a, c in zip(names, batch, strict=True)
                    ):
                        status = "failed"
                    else:
                        counts = dict(zip(names, batch, strict=True))
                completed = self.clock() if status == "completed" else None
                if completed and completed >= active["expires"]:
                    status = "expired"
                with db:
                    db.execute(
                        "UPDATE jobs SET status=?,completed=?,counts=?,provider_finished=?,used_seconds=? WHERE input_hash=?",
                        (
                            status,
                            completed,
                            json.dumps(counts),
                            finished,
                            used,
                            active["input_hash"],
                        ),
                    )
                row = db.execute(
                    "SELECT * FROM jobs WHERE input_hash=?", (active["input_hash"],)
                ).fetchone()
                if status in ("completed", "expired", "failed"):
                    self._schedule("readout_" + status, markets=len(json.loads(active["specs"])))
                if strategic.SYMBOL not in json.loads(active["specs"]):
                    self.last = self._view(row)
                    self.results[active["input_hash"]] = self.last
                    self.results = {
                        k: v
                        for k, v in self.results.items()
                        if v.get("known_at") and now - v["known_at"] < 3600
                    }
                if status in ("completed", "expired", "failed"):
                    with self.offers_lock:
                        for listener in self.listeners:
                            listener.set()
                return
            if self.provider is None:
                self._attempt()
                self.provider = self.factory()
            if self.last_probe is None or not 0 <= now - self.last_probe < 300:
                self._attempt()
                self.quota = (
                    now,
                    getattr(
                        self.provider, "connection_probe", self.provider.remaining
                    )(),
                )
                self.last_probe = now
                self._contact(quota=self.quota[1])
                old = db.execute(
                    "SELECT job_id FROM jobs WHERE completed IS NOT NULL AND used_seconds IS NULL ORDER BY created DESC LIMIT 1"
                ).fetchone()
                if old:
                    try:
                        seconds = self.provider.usage_of(old[0])
                    except Exception:
                        seconds = None
                    if (
                        isinstance(seconds, (int, float))
                        and math.isfinite(seconds)
                        and seconds >= 0
                    ):
                        with db:
                            db.execute(
                                "UPDATE jobs SET used_seconds=? WHERE job_id=?",
                                (seconds, old[0]),
                            )
            with self.offers_lock:
                self.requests = {
                    k: v
                    for k, v in self.requests.items()
                    if now < v[1] and now - v[3] <= 60
                }
                candidates = sorted(
                    self.requests.values(), key=lambda x: (not x[4], x[3])
                )
            if self.cfg.get("decision_quorum") == "all_four":
                from engines.quantum.provider_worker import shared_ibm_offers
                candidates = shared_ibm_offers(self.dir, candidates, now)
            weekly = strategic.pending_offer(db, now)
            preempted = False
            if weekly:
                recorded, preempted = strategic.weekly_priority(db, weekly[0])
                # Once an urgent submission has deferred the study, later bursts
                # cannot reset its ordinary spacing, even after an HP restart.
                position = 0 if preempted else next(
                    (i for i, offer in enumerate(candidates) if not offer[4]), len(candidates))
                candidates.insert(position, weekly)
            unsubmitted = [
                v
                for v in candidates
                if not db.execute(
                    """SELECT 1 FROM jobs WHERE input_hash=? AND
                       (status!='budget_limit' OR job_id IS NOT NULL OR created>?)""",
                    (v[0], now - 300),
                ).fetchone()
            ]
            if not unsubmitted:
                self._schedule("awaiting_candidate")
                return
            recent_times = sorted(
                r[0]
                for r in db.execute(
                    "SELECT completed-created FROM jobs WHERE completed>=created ORDER BY created DESC LIMIT 20"
                )
            )
            latency = (
                recent_times[min(len(recent_times) - 1, int(0.9 * len(recent_times)))]
                if recent_times
                else 20
            )
            margin = max(22, min(90, latency + 8))
            from learning.qwen_rules import margin as validated_margin
            margin = max(margin, validated_margin('ibm','IBM Quantum',now))
            latest = next(
                (v for v in unsubmitted if v[1] - now >= margin), unsubmitted[0]
            )
            key, expires, specs, demanded_at, urgent = latest
            prior = db.execute(
                "SELECT * FROM jobs WHERE input_hash=?", (key,)
            ).fetchone()
            if prior and (prior["status"] != "budget_limit" or prior["job_id"] is not None):
                if strategic.SYMBOL not in specs:
                    self.last = self._view(prior)
                return
            if now >= expires or now - demanded_at > 60:
                return
            if expires - now < margin:
                self._schedule("awaiting_close", next_at=max(now + 2, expires - 29), markets=len(specs))
                if strategic.SYMBOL in specs:
                    return
                self.last = {
                    **self.last,
                    "status": "awaiting_fresh_bar",
                    "applicable": False,
                    "reason": "Los cierres deben renovarse para dejar tiempo al procesador y a la verificación de precios.",
                    "next_eligible_at": stamp(max(now + 2, expires - 30 + 1)),
                    "required_remaining_s": round(margin, 2),
                }
                return
            # A market wake-up during a reserved slot does not imply another
            # network read. Changed urgency, quota, or eligibility reopens it.
            reserved = self.reserve_check
            cached = bool(
                reserved and 0 <= now - reserved[0] < reserved[4] and now < reserved[1]
                and urgent == reserved[2] and self.quota[1] == reserved[3]
            )
            if cached:
                remaining = self.quota[1]
            else:
                self._attempt()
                remaining = self.provider.remaining()
                self.quota = (now, remaining)
                self._contact(quota=remaining)
            rows = db.execute(
                "SELECT created,used_seconds FROM jobs WHERE job_id IS NOT NULL AND created>=? ORDER BY created",
                (now - QUOTA_WINDOW,),
            ).fetchall()
            known = [r[1] for r in rows if r[1] is not None][-12:]
            typical = (
                min(MAX_SECONDS, max(1, 1.25 * sum(known) / len(known)))
                if known
                else MAX_SECONDS
            )
            next_at = now
            ordinary_at = now
            if rows and remaining >= typical:
                horizon = max(86400, rows[0][0] + QUOTA_WINDOW - now)
                spacing = horizon * typical / remaining
                spent = sum(
                    r[1] if r[1] is not None else typical
                    for r in rows
                    if r[0] >= now - 86400
                )
                burst = urgent and spent + typical <= max(
                    2 * typical, 2 * remaining / 28
                )
                ordinary_at = rows[-1][0] + spacing
                next_at = rows[-1][0] + BAR_SECONDS if burst else ordinary_at
            viable_weekly = weekly is not None and weekly in unsubmitted and weekly[1] - now >= margin
            weekly_reserved = viable_weekly and (preempted or now - recorded >= BAR_SECONDS)
            if urgent and weekly_reserved and remaining >= typical and now >= ordinary_at:
                # A mature study wins an available ordinary slot. A just-arrived
                # weekly offer can still give way to a lower-latency emergency.
                key, expires, specs, demanded_at, urgent = weekly
                next_at = ordinary_at
            turn = ("weekly_regular" if strategic.SYMBOL in specs else
                    "intraday_urgent" if urgent else "intraday_regular")
            if remaining < typical or now < next_at:
                insufficient = remaining < typical
                if insufficient:
                    next_at = (reserved[0] if cached else now) + 300
                if not cached:
                    self.reserve_check = (now, next_at, urgent, remaining, 300 if insufficient else 60)
                self._schedule("insufficient_quota" if insufficient else "quota_reserve",
                               next_at=next_at,
                               markets=len(specs), turn=turn, weekly_reserved=weekly_reserved,
                               deferred=preempted and viable_weekly)
                if strategic.SYMBOL in specs:
                    return
                self.last = {
                    **self.last,
                    "status": "budget_limit",
                    "applicable": False,
                    "reason": "Saldo insuficiente para el coste estimado."
                    if remaining < typical
                    else "Reserva de cuota basada en consumo y demanda recientes.",
                    "next_eligible_at": stamp(next_at),
                    "quota_remaining_s": remaining,
                    "estimated_job_seconds": typical,
                }
                return
            if cached:
                # New usage data can open the slot earlier than its last estimate.
                # Re-enter with a verified quota before reserving any job.
                self.reserve_check = None
                self.event.set()
                return
            self.reserve_check = None
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM jobs WHERE status IN ('submitting','pending') LIMIT 1").fetchone():
                db.rollback()
                return
            if urgent and viable_weekly and strategic.weekly_priority(db, weekly[0])[1]:
                db.rollback()
                self.event.set()
                return
            inserted = db.execute(
                """INSERT INTO jobs(input_hash,created,expires,status,specs)
                   VALUES(?,?,?,'submitting',?) ON CONFLICT(input_hash) DO UPDATE SET
                   created=excluded.created,status='submitting'
                   WHERE jobs.status='budget_limit' AND jobs.job_id IS NULL AND jobs.created<=?""",
                (key, now, expires, json.dumps(specs), now-300),
            ).rowcount
            db.commit()
            if not inserted:
                return
            self._schedule("submitted", markets=len(specs), turn=turn, weekly_reserved=weekly_reserved,
                           deferred=preempted and viable_weekly)
            # A crash or uncertain provider response leaves 'submitting'. Find
            # the deterministic tag on IBM instead of resubmitting this input.
            try:
                self._attempt()
                job_id, backend = self.provider.submit(
                    "qunbit-" + key[:40], [specs[a] for a in sorted(specs)]
                )
            except BudgetUnavailable:
                with db:
                    db.execute(
                        "UPDATE jobs SET status='budget_limit' WHERE input_hash=?",
                        (key,),
                    )
            else:
                self._contact(
                    "queued", backend=backend, job=job_id, provider_status="SUBMITTED"
                )
                with db:
                    db.execute(
                        "UPDATE jobs SET status='pending',job_id=?,backend=? WHERE input_hash=?",
                        (job_id, backend, key),
                    )
            if strategic.SYMBOL not in specs:
                self.last = self._view(
                    db.execute("SELECT * FROM jobs WHERE input_hash=?", (key,)).fetchone()
                )
            self.quota = (0, None)

    @staticmethod
    def _view(row):
        counts = json.loads(row["counts"] or "{}")
        specs = json.loads(row["specs"])
        if strategic.SYMBOL in specs:
            # Intraday dashboard and offline contribution audit both consume this view.
            return initial("strategic_study")
        spec = next(iter(specs.values()))
        accepted = {}
        outcomes = {}
        if row["status"] == "completed" and row["completed"]:
            for asset, s in specs.items():
                quality = evaluate_readout(
                    s["energies"],
                    s["probabilities"],
                    counts.get(asset, {}),
                    SHOTS,
                    batch_assets=len(specs),
                    targets=s.get("targets_pct"), model_version=s.get("model_version"),
                )
                outcomes[asset] = dict(
                    hash=s["hash"],
                    expires=datetime.fromisoformat(s["last_close_utc"]).timestamp()
                    + BAR_SECONDS
                    + 30,
                    reason=quality["reason"],
                    target_pct=quality.get("target_pct"),
                    accepted=quality["accepted"],
                )
                if quality["accepted"]:
                    accepted[asset] = outcomes[asset]
        return dict(
            initial(row["status"]),
            backend=row["backend"],
            job_id=row["job_id"],
            shots=SHOTS if row["job_id"] else None,
            completed_at=row["provider_finished"],
            received_at=stamp(row["completed"]) if row["completed"] else None,
            known_at=row["completed"],
            physical=bool(row["job_id"] and counts and row["completed"]),
            input_hash=row["input_hash"],
            counts=counts,
            asset_spec_hashes={a: digest(s) for a, s in specs.items()},
            valid_assets=accepted,
            market_outcomes=outcomes,
            batch_assets=len(specs),
            error=row["error"],
            model_version=spec.get("model_version", 1),
            qubits=(len(spec["energies"]) - 1).bit_length(),
            targets_pct=spec.get("targets_pct", list(LEGACY_TARGETS)),
            used_seconds=row["used_seconds"],
        )
