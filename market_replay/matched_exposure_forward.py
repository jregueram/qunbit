"""Read-only, fixed-horizon evaluation of BTC/ETH/PAXG selection from the HP's weekly journal."""

import argparse
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal as D
import hashlib
import inspect
import json
import math
from pathlib import Path
import time

from backend.verdicts import readonly
from market_replay.diversified_robustness import bootstrap
from market_replay.diversified_study import PAIRS, index_rows, observed
from market_replay.matched_exposure import fixed_mix
from paper_trading.diversified_forward import (
    CADENCE, CENT, SESSION, monetary_weights, order_record, requested_units, trade_plan,
)
from paper_trading.qpu_forward import depth
from paper_trading.v2_market import Book, stamp
from strategies.diversified import ASSETS, BASE_FRICTION, LEGS, LIMITS, WEEK, WINDOW, allocation_problem

REGISTERED = datetime(2026, 12, 3, 17, 1, tzinfo=UTC).timestamp()
FIRST = int(datetime(2026, 12, 31, tzinfo=UTC).timestamp())
TERMINAL = FIRST + 13 * CADENCE
CUT = datetime(2028, 1, 14, tzinfo=UTC).timestamp()
FROZEN = "d8695f9a1b6b5e4b8e371c1d2c06458d307d16b72abbde97b4bac2f61c4175f7"


def frozen_policy():
    digest = hashlib.sha256()
    digest.update(json.dumps([LIMITS, ASSETS, BASE_FRICTION, LEGS, WINDOW], separators=(",", ":")).encode())
    for fn in (allocation_problem, trade_plan, requested_units, monetary_weights, order_record, fixed_mix, Book):
        digest.update(inspect.getsource(fn).replace("\r\n", "\n").encode())
        digest.update(b"\0")
    return digest.hexdigest()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def market_data(db, week):
    row = db.execute("SELECT observed,evidence FROM weekly_marks WHERE week_end=? AND observed<=?",
                     (week, CUT)).fetchone()
    require(row is not None, "marca_ausente")
    known, raw = row
    require(week <= known < week + WEEK, "marca_fuera_de_ventana")
    data = json.loads(raw)
    ends = list(range(week - WINDOW * WEEK, week, WEEK))
    require(data["weeks"] == ends, "cierres_fuera_de_ventana")
    series = {}
    for p in PAIRS:
        require(data["sources"][p] == f"https://api.kraken.com/0/public/OHLC?pair={p}&interval=10080",
                "fuente_no_reconocida")
        series[p] = index_rows(data["raw"][p])
        require(sorted(series[p]) == ends, "velas_ausentes")
        require(data["volumes"][p] == series[p][ends[-1]][2], "volumen_inconsistente")
    expected = dict(zip(ASSETS, map(list, zip(*(observed(series, t, 1) for t in ends))), strict=True))
    require(data["history"] == expected, "historia_inconsistente")
    return known, data


def marked(wallet, history):
    return monetary_weights(wallet, [history[a][-1] for a in ASSETS])[0]


def execution_inputs(db, week, plan, exact, target):
    when = plan["executed"]
    record = json.loads(plan["execution"])
    require(record["week_end"] == week and record["known"] == plan["known"]
            and record["executed_at"] == when, "recibo_inconsistente")
    due = plan["known"] + WEEK
    require(due <= when < due + SESSION and when <= CUT, "ejecucion_fuera_de_ventana")
    known, data = market_data(db, week + WEEK)
    require(known <= when, "volumen_conocido_despues_de_ejecutar")
    books = {p: depth(record["books"][p]) for p in PAIRS}
    require(all(b.current(when) and b.received_at >= due for b in books.values()), "libros_fuera_de_ventana")
    rules = {p: tuple(map(D, record["minimums"][p])) for p in PAIRS}
    require(all(len(r) == 3 and all(n.is_finite() and n > 0 for n in r) for r in rules.values()),
            "minimos_invalidos")
    signal_history = json.loads(plan["inputs"])
    marks = [signal_history[a][-1] for a in ASSETS]
    inputs = (books, rules, data["volumes"])
    state, fills = trade_plan(exact, marks, target, *inputs)
    require(record["targets"]["classical_exact"] == target and record["fills"]["classical_exact"] == fills
            and D(record["cash_chf"]["classical_exact"]) == D(state[0]), "ejecucion_exacta_no_reconciliada")
    return marks, inputs, state


def same_wallet(left, right):
    return D(left[0]) == D(right[0]) and list(map(D, left[1])) == list(map(D, right[1]))


def evaluate(db):
    require(time.time() >= CUT, "lectura_anticipada")
    require(frozen_policy() == FROZEN, "implementacion_distinta_del_registro")
    states = []
    initial = None
    completed = 0
    for week in range(FIRST, TERMINAL + 1, CADENCE):
        plan = db.execute("SELECT * FROM plans WHERE week_end=? AND known<=?", (week, CUT)).fetchone()
        require(plan is not None, "plan_ausente")
        known, data = market_data(db, week)
        history = json.loads(plan["inputs"])
        require(REGISTERED < known == plan["known"] and history == data["history"], "plan_y_marca_inconsistentes")
        marks = [history[a][-1] for a in ASSETS]
        archived = json.loads(plan["wallets"])["classical_exact"]
        if initial is None:
            require(len(archived[1]) == len(ASSETS) and all(D(q) >= 0 for q in archived[1]), "inventario_invalido")
            exact = mixed = archived
            initial = marked(archived, history)
            states.append((FIRST, exact, mixed))
        require(same_wallet(archived, exact), "discontinuidad_de_cartera")
        target = allocation_problem(history, monetary_weights(exact, marks)[1])["exact_weights"]
        require(json.loads(plan["problems"])["classical_exact"]["exact_weights"] == target, "objetivo_no_reconciliado")
        expired = db.execute("SELECT closed,outcome FROM execution_windows WHERE week_end=? AND closed<=?",
                             (week, CUT)).fetchone()
        if plan["executed"] is None or plan["executed"] > CUT:
            require(expired is not None, "ventana_sin_recibo")
            require(week < TERMINAL, "liquidacion_sin_libros")
            outcome = json.loads(expired["outcome"])
            require(outcome["status"] == "expired" and outcome["week_end"] == week and
                    outcome["window_end"] == known + WEEK + SESSION <= expired["closed"] and
                    D(outcome["cash_chf"]["classical_exact"]) == D(exact[0]), "vencimiento_inconsistente")
            continue
        require(expired is None, "ventana_ambigua")
        marks, inputs, next_exact = execution_inputs(db, week, plan, exact, target)
        if week < TERMINAL:
            exact = next_exact
            mixed, _ = trade_plan(mixed, marks, fixed_mix(target), *inputs)
            states.append((plan["executed"], exact, mixed))
            completed += 1
        else:
            exits = [trade_plan(w, marks, (0, 0, 0), *inputs)[0] for w in (exact, mixed)]

    paths = [[], []]
    for week in range(FIRST, TERMINAL + 1, WEEK):
        _, data = market_data(db, week)
        # Official close precedes a new fill stamped exactly on the boundary.
        prior = next((s for s in reversed(states[1:]) if s[0] < week), states[0])
        for path, wallet in zip(paths, prior[1:], strict=True):
            path.append(float(marked(wallet, data["history"])))
    residual = {arm: dict(zip(ASSETS, wallet[1], strict=True)) for arm, wallet in zip(("exacta", "mezcla"), exits)}
    if any(D(q) for side in residual.values() for q in side.values()):
        return dict(estado="liquidacion_parcial", unidades_restantes=residual, resultado_neto=None)
    final = [D(w[0]) for w in exits]
    relative = bootstrap(*paths)
    drawdowns = []
    for path in paths:
        peak, dd = path[0], 0.
        for point in path:
            peak = max(peak, point)
            dd = max(dd, 1 - point / peak)
        drawdowns.append(round(100 * dd, 4))
    excess = final[0] - final[1]
    merits_review = excess > 0 and final[0] > initial and relative["percentile_95_pct"][0] > 0
    return dict(estado="revisar_riesgo_y_costes" if merits_review else "criterio_no_superado",
                revisiones_con_libros=completed, valor_inicial_chf=str(initial.quantize(CENT)),
                neto_exacto_chf=str((final[0]-initial).quantize(CENT)), neto_mezcla_chf=str((final[1]-initial).quantize(CENT)),
                exceso_liquidado_chf=str(excess.quantize(CENT)), exceso_relativo_cierres=relative,
                caida_maxima_cierres_pct=dict(zip(("exacta", "mezcla"), drawdowns)),
                variacion_ultimo_cierre_a_liquidacion_chf=[str((v-D(str(path[-1]))).quantize(CENT))
                                                         for v, path in zip(final, paths)])


def report(path, *, as_of=None):
    now = time.time()
    require(as_of is None or (math.isfinite(as_of) and as_of <= now), "consulta_futura")
    cutoff = min(CUT, now if as_of is None else as_of)
    with closing(readonly(path)) as db:
        count = db.execute("""SELECT count(*), count(CASE WHEN p.executed<=? THEN 1 END),
                              count(CASE WHEN w.closed<=? THEN 1 END)
                              FROM plans p LEFT JOIN execution_windows w USING(week_end)
                              WHERE p.week_end>=? AND p.week_end<? AND (p.week_end-?)%?=0
                              AND p.week_end<=p.known AND p.known<p.week_end+? AND p.known<=?""",
                           (cutoff, cutoff, FIRST, TERMINAL, FIRST, CADENCE, WEEK, cutoff)).fetchone()
        status = dict(revisiones_previstas=13, planes_visibles=count[0], ventanas_ejecutadas=count[1],
                      ventanas_vencidas=count[2], consulta_utc=stamp(cutoff),
                      primera_revision_utc=stamp(FIRST), lectura_final_utc=stamp(CUT))
        if cutoff < CUT:
            return {**status, "estado": "observacion"}
        try:
            return {**status, **evaluate(db)}
        except (ValueError, KeyError, TypeError, ArithmeticError, IndexError) as error:
            reason = str(error) if isinstance(error, ValueError) and str(error).isidentifier() else "expediente_incompleto"
            return {**status, "estado": "evidencia_insuficiente", "motivo": reason}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, required=True)
    args = cli.parse_args()
    print(json.dumps(report(args.db), ensure_ascii=False, indent=2, allow_nan=False))
