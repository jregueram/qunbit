"""Fixed-horizon economic review of independently sized physical decisions."""

import random
from collections import Counter
from datetime import datetime
from statistics import quantiles

START = datetime.fromisoformat("2026-12-03T16:30:00+00:00").timestamp()
END = datetime.fromisoformat("2027-03-08T00:00:00+00:00").timestamp()
DAY = 86400
FROZEN_SOURCE = "5338232ea4a1943d43f545759469806be91ee358518329c59363d2a98dd1f770"
FROZEN_POLICY = {"profile": "committee_async_qpu", "cost_guard": True, "venue_fee_reserve": True}


class RegisteredReview:
    def __init__(self):
        self.days = {}
        self.jobs = set()
        self.eligible = 0
        self.other_versions = 0

    def observe_decision(self, known_at, when, window_end, cutoff, facts):
        if START <= known_at <= when < window_end <= min(cutoff, END):
            if facts.get("study_source_hash") != FROZEN_SOURCE or facts.get("study_policy") != FROZEN_POLICY:
                self.other_versions += 1
                return False
            self.eligible += 1
            return True
        return False

    def record(self, job, known_at, when, window_end, result):
        if not START <= known_at <= when < window_end <= END:
            return
        capital, committee, physical, *_ = result
        day = int(known_at // DAY)
        total = self.days.setdefault(day, Counter())
        total.update(pairs=1, capital=capital, physical=physical, difference=physical - committee)
        self.jobs.add(job)

    def interval(self, length):
        dates = range(int(START // DAY), int(END // DAY))
        rng = random.Random(20261203)
        pairs = [(self.days[d]["difference"], self.days[d]["capital"]) if d in self.days else (0, 0)
                 for d in dates]
        # Circular moving blocks preserve the original number of calendar days.
        n = len(pairs)
        full, remainder = divmod(n, length)
        def windows(size):
            return [(sum(pairs[(offset+i) % n][0] for i in range(size)),
                     sum(pairs[(offset+i) % n][1] for i in range(size))) for offset in range(n)]
        blocks, tails = windows(length), windows(remainder)
        samples = []
        for _ in range(5000):
            draw = [rng.choice(blocks) for _ in range(full)]
            if remainder:
                draw.append(rng.choice(tails))
            capital = sum(entry[1] for entry in draw)
            if capital:
                samples.append(10000 * sum(entry[0] for entry in draw) / capital)
        if len(samples) < 4750:
            return None
        cut = quantiles(samples, n=40, method="inclusive")
        return [round(cut[0], 5), round(cut[-1], 5)]

    def result(self, cutoff):
        pairs = sum(d["pairs"] for d in self.days.values())
        data = {"inicio_utc": "2026-12-03T16:30:00Z", "corte_utc": "2027-03-08T00:00:00Z",
                "decisiones_independientes_maduras": self.eligible,
                "otras_versiones_o_configuraciones": self.other_versions,
                "pares": pairs, "sin_valoracion": self.eligible - pairs,
                "dias_por_recepcion": len(self.days), "trabajos": len(self.jobs)}
        if cutoff < END:
            return {**data, "estado": "observacion"}
        if len(self.days) < 20 or len(self.jobs) < 20:
            return {**data, "estado": "muestra_insuficiente"}
        intervals = {str(size): self.interval(size) for size in (7, 14)}
        capital = sum(row["capital"] for row in self.days.values())
        net = sum(row["physical"] for row in self.days.values())
        excess = sum(row["difference"] for row in self.days.values())
        passes = net > 0 and all(bounds and bounds[0] > 0 for bounds in intervals.values())
        return {**data, "estado": "revisar_cobertura_y_riesgo" if passes else "criterio_economico_no_superado",
                "exceso_ponderado_pb": round(10000 * excess / capital, 5),
                "resultado_fisico_medio_chf": round(net / (100 * data["pares"]), 4),
                "intervalos_95_pb_por_bloque_dias": intervals}
