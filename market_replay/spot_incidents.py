"""Audita localmente los productos elegidos en diarios abiertos en solo lectura."""

import argparse
import json
import time
from collections import deque
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
from itertools import pairwise
from pathlib import Path
from urllib.request import Request, build_opener

from backend.verdicts import readonly
from paper_trading.market_orders import converted, fx_order_terms
from paper_trading.qpu_forward import depth
from paper_trading.v2_market import FixedEndpoint, stamp
from paper_trading.v2_sizing import amount

URL = "https://api.kraken.com/0/public/OHLC?pair=SCRTUSD&interval=5"


def public_activity(decision):
    with build_opener(FixedEndpoint()).open(
        Request(URL, headers={"User-Agent": "Qunbit/1.1 public candle audit"}),
        timeout=7,
    ) as res:
        body = res.read(850001)
        if len(body) > 850000:
            raise ValueError("Respuesta demasiado grande")
    data = json.loads(body)
    if data["error"]:
        raise ValueError("Kraken no entregó la serie")
    rows = [r for r in data["result"]["SCRTUSD"][:-1] if r[0] + 300 <= decision][-6:]
    last = int(decision // 300) * 300
    if [r[0] + 300 for r in rows] != list(range(last - 1500, last + 1, 300)):
        raise ValueError("El intervalo histórico ya queda fuera del archivo de Kraken")
    return {
        "fuente": URL,
        "descargado": stamp(time.time()),
        "intervalo_s": 300,
        "velas": [
            {
                "apertura": stamp(r[0]),
                "cierre": stamp(r[0] + 300),
                "precio_usd": r[4],
                "volumen_scrt": r[6],
                "operaciones": r[7],
            }
            for r in rows
        ],
    }


def audit(directory, cutoff, selected_markets, archived=None):
    markets = {}
    causal_sample = None
    with (
        closing(readonly(directory / "paper_v2.sqlite3")) as wallet,
        closing(readonly(directory / "universe-strategy.sqlite3")) as history,
    ):
        for key in dict.fromkeys(selected_markets):
            lots = deque()
            realized = basis = D(0)
            buys = sells = 0
            facts = []
            for entry in wallet.execute(
                "SELECT at,receipt,side,units,gross,fee FROM market_fills WHERE market_key=? AND at<=? ORDER BY at,rowid",
                (key, cutoff),
            ):
                qty = D(entry["units"])
                if entry["side"] == "buy":
                    lots.append([qty, (entry["gross"] + entry["fee"]) / qty])
                    buys += 1
                else:
                    prior = D(0)
                    while qty > 0:
                        matched = min(qty, lots[0][0])
                        prior += matched * lots[0][1]
                        lots[0][0] -= matched
                        qty -= matched
                        if lots[0][0] == 0:
                            lots.popleft()
                    realized += entry["gross"] - entry["fee"] - prior
                    basis += prior
                    sells += 1
                receipt = json.loads(entry["receipt"])
                bbo = converted(
                    depth(receipt["native_book"]),
                    depth(receipt["fx_book"]) if receipt.get("fx_book") else None,
                )
                archived_book = depth(receipt["book"])
                if any(
                    getattr(bbo, field) != getattr(archived_book, field)
                    for field in ("bid", "ask", "bid_at", "ask_at", "received_at")
                ):
                    raise ValueError(
                        "El cambio de divisa no reconcilia el libro archivado"
                    )
                conversion = receipt.get("fx_order")
                if conversion:
                    ccy = conversion["market_key"].removeprefix("kraken:").removesuffix("CHF")
                    recalculated = fx_order_terms(dict(native_depth=receipt["native_book"],fx_depth=receipt["fx_book"],
                                                       quote=ccy,fx_rules=conversion["rules"]),entry["side"],entry["units"])
                    if recalculated != conversion:
                        raise ValueError("La moneda intermediaria no concuerda con su recibo de conversión")
                _, gross, fee = amount(
                    bbo,
                    entry["side"],
                    entry["units"],
                    legs=receipt.get("execution_legs", 1),
                    settled_chf=D(conversion["settlement_chf"]) if conversion else None,
                )
                if (gross, fee) != (entry["gross"], entry["fee"]):
                    raise ValueError(
                        "El importe o la comisión no concuerdan con los tramos archivados"
                    )
                when = receipt["committee"]["decision_at"]
                bars = history.execute(
                    """SELECT close_at,close_price,known FROM bars WHERE market=? AND close_at<=? AND known<=?
                                      ORDER BY close_at DESC LIMIT 5""",
                    (key, when, when),
                ).fetchall()[::-1]
                if len(bars) != 5 or any(b[0] - a[0] != 300 for a, b in pairwise(bars)):
                    raise ValueError(
                        "Ventana de cierres no disponible para reconstrucción"
                    )
                native = receipt["native_book"]
                bid, ask = float(native["bid"]), float(native["ask"])
                market_mid = (bid + ask) / 2
                close = bars[-1][1]
                record = {
                    "decidido_utc": stamp(when),
                    "lado": entry["side"],
                    "ultimo_cierre_utc": stamp(bars[-1][0]),
                    "ultimo_cierre_conocido_utc": stamp(bars[-1][2]),
                    "cambio_ultima_vela_previa_pct": round(
                        (close / bars[-2][1] - 1) * 100, 4
                    ),
                    "cambio_cuatro_intervalos_previos_pct": round(
                        (close / bars[0][1] - 1) * 100, 4
                    ),
                    "recepcion_libro_ejecucion_menos_decision_s": round(
                        native["received_at"] - when, 4
                    ),
                    "cambio_mid_ejecucion_desde_ultimo_cierre_pct": round(
                        (market_mid / close - 1) * 100, 4
                    ),
                    "cambio_mid_ejecucion_desde_apertura_de_senal_pct": round(
                        (market_mid / bars[0][1] - 1) * 100, 4
                    ),
                    "diferencial_nativo_ejecucion_pct": round(
                        (ask - bid) * 100 / market_mid, 4
                    ),
                    "comision_efectiva_sobre_bruto_pct": round(
                        100 * entry["fee"] / entry["gross"], 4
                    ),
                    "tramos_del_modelo": receipt.get("execution_legs", 1),
                }
                facts.append(record)
                if (
                    key == "kraken:SCRTUSD"
                    and entry["side"] == "buy"
                    and causal_sample is None
                ):
                    causal_sample = when
            markets[key] = {
                "conversion_bbo_y_costes_reconciliados": len(facts),
                "compras": buys,
                "ventas": sells,
                "retorno_realizado_fifo_sobre_coste_vendido_pct": float(
                    round(realized / basis * 100, 4)
                )
                if basis
                else None,
                "saldo_abierto_al_corte": bool(lots),
                "recibos_normalizados": facts,
            }
    out = {
        "corte_utc": stamp(cutoff),
        "mercados": markets,
        "metodo": "Coste FIFO incluye la comisión compradora y venta al precio efectivo neto de su comisión. Los porcentajes de ejecución usan el libro de esa misma plaza y moneda. Se distinguen las cinco velas ya recibidas antes de decidir del libro conocido al ejecutar. Los mercados sin ventas sólo acumulan variaciones de valoración. Se omiten cantidades y patrimonio del titular.",
    }
    if causal_sample:
        if archived and archived["velas"][-1]["cierre"] != stamp(
            int(causal_sample // 300) * 300
        ):
            raise ValueError("El archivo público corresponde a otro horizonte")
        out["contraste_publico_SCRTUSD"] = archived or public_activity(causal_sample)
    return out


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data", type=Path, required=True)
    cli.add_argument("--as-of", required=True)
    cli.add_argument("--market", action="append", required=True, help="Clave plaza:producto, repetible")
    cli.add_argument("--output", type=Path, help="Por defecto se guarda junto a la base privada")
    cli.add_argument(
        "--public-archive",
        type=Path,
        help="Reutiliza el contraste público archivado y evita acceder a Kraken",
    )
    args = cli.parse_args()
    t = datetime.fromisoformat(args.as_of)
    if not t.tzinfo:
        cli.error("Se requiere huso horario")
    saved = json.loads(args.public_archive.read_bytes()) if args.public_archive else None
    if saved and "contraste_publico_SCRTUSD" in saved:
        saved = saved["contraste_publico_SCRTUSD"]
    output = args.output or args.data / "SPOT_SIGNAL_INCIDENTS.json"
    output.write_text(
        json.dumps(audit(args.data, t.timestamp(), args.market, saved), indent=2, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
