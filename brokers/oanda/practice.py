"""GET de precios exclusivamente en fxPractice. Las pruebas usan transporte simulado."""

import json
import re
from urllib.request import build_opener, Request, HTTPRedirectHandler, ProxyHandler
from brokers.marketdata import tick


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        raise ValueError("Redirección prohibida")


def read_price(account, token, instrument="EUR_CHF", opener=None):
    if not re.fullmatch(r"[0-9]{3}-[0-9]{3}-[0-9]{7,9}-[0-9]{3}", account):
        raise ValueError("ID de práctica inválido")
    if instrument not in ("EUR_CHF", "USD_CHF", "EUR_USD"):
        raise ValueError("Instrumento no permitido")
    if not token or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("Clave de práctica inválida")
    url = f"https://api-fxpractice.oanda.com/v3/accounts/{account}/pricing?instruments={instrument}"
    fetch = opener or build_opener(ProxyHandler({}), NoRedirect()).open
    with fetch(
        Request(url, headers={"Authorization": "Bearer " + token}), timeout=8
    ) as response:
        raw = response.read(32769)
    if len(raw) > 32768:
        raise ValueError("Respuesta demasiado grande")
    prices = json.loads(raw)["prices"]
    if (
        len(prices) != 1
        or prices[0]["instrument"] != instrument
        or not prices[0].get("tradeable")
    ):
        raise ValueError("Sin cotización utilizable")
    row = prices[0]
    return tick(
        "OANDA practice",
        instrument,
        row["time"],
        max(float(p["price"]) for p in row["bids"]),
        min(float(p["price"]) for p in row["asks"]),
    )
