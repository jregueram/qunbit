"""Stdlib-only client for the original Python 3.14 Qunbit host.

Calls an independent Python 3.12 analytical process on loopback. It never opens
positions or overwrites the host's models. No call happens merely on import.
"""
import json
from urllib.request import Request, urlopen


def request_proposal(timestamps, symbols, prices, account, *, token, port=8877, quantum_enabled=True):
    if len(token) < 24 or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Private API token and valid local port required")
    payload = {"timestamps": timestamps, "symbols": symbols, "prices": prices,
               "account": account, "quantum_enabled": quantum_enabled}
    request = Request(f"http://127.0.0.1:{port}/v1/qunbit/propose",
                      data=json.dumps(payload, allow_nan=False).encode("utf-8"),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"}, method="POST")
    with urlopen(request, timeout=60) as response:
        result = json.loads(response.read(2_000_000))
    if result.get("schema") != "qunbit-extension/v1" or result.get("execution_authorized") is not False:
        raise ValueError("Unexpected analytical response contract")
    return result

