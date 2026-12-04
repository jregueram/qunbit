"""Observer of public mainnet addresses. Node access is opt-in and loopback-only."""

import base64
import hashlib
import json
import os
import re
from decimal import Decimal
from urllib.request import ProxyHandler, Request, build_opener

from paper_trading.v2_market import FixedEndpoint

BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _btc(address):
    if re.fullmatch(r"[13][1-9A-HJ-NP-Za-km-z]{25,34}", address):
        n = 0
        for c in address:
            n = n * 58 + BASE58.index(c)
        raw = b"\0" * (len(address) - len(address.lstrip("1"))) + n.to_bytes(
            (n.bit_length() + 7) // 8
        )
        return (
            len(raw) == 25
            and raw[0] in (0, 5)
            and raw[-4:]
            == hashlib.sha256(hashlib.sha256(raw[:-4]).digest()).digest()[:4]
        )
    if not address.startswith("bc1") or not 14 <= len(address) <= 90:
        return False
    if any(c not in BECH32 for c in address[3:]):
        return False
    values = [BECH32.index(c) for c in address[3:]]
    crc = 1
    for v in [3, 3, 0, 2, 3] + values:  # bech32_hrp_expand("bc")
        top = crc >> 25
        crc = ((crc & 0x1FFFFFF) << 5) ^ v
        for i, g in enumerate(
            [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
        ):
            if top >> i & 1:
                crc ^= g
    version = values[0]
    payload = values[1:-6]
    bits = len(payload) * 5
    remainder = bits % 8
    if remainder >= 5 or (remainder and payload[-1] & ((1 << remainder) - 1)):
        return False
    size = bits // 8
    if version == 0:
        return crc == 1 and size in (20, 32)
    return 1 <= version <= 16 and 2 <= size <= 40 and crc == 0x2BC830A3


def public_address(asset, address):
    if type(address) is not str:
        raise ValueError("Se requiere una dirección pública")
    if asset == "ETH" and re.fullmatch(r"0x[0-9a-f]{40}", address):
        return address
    if asset == "BTC" and _btc(address):
        return address
    raise ValueError(
        "Dirección pública mainnet inválida. ETH se introduce en minúsculas."
    )


def node(asset, method, args):
    if os.getenv("QUNBIT_WATCH_NODE") != "1":
        raise ValueError(
            "El operador debe habilitar su propio nodo local con QUNBIT_WATCH_NODE=1"
        )
    if asset == "ETH":
        url = "http://127.0.0.1:8545/"
        auth = {}
    else:
        url = "http://127.0.0.1:8332/wallet/qunbit-watchonly"
        user = os.environ.get("QUNBIT_BTC_RPC_USER", "")
        password = os.environ.get("QUNBIT_BTC_RPC_PASSWORD", "")
        if not user or not password:
            raise ValueError("Falta autenticación del nodo Bitcoin local")
        auth = {
            "Authorization": "Basic "
            + base64.b64encode(f"{user}:{password}".encode()).decode()
        }
    data = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": args}
    ).encode()
    opener = build_opener(ProxyHandler({}), FixedEndpoint())
    with opener.open(
        Request(url, data=data, headers={**auth, "Content-Type": "application/json"}),
        timeout=4,
    ) as response:
        payload = response.read(2_000_001)
    if len(payload) > 2_000_000:
        raise ValueError("Lectura demasiado grande")
    record = json.loads(payload, parse_float=Decimal)
    if record.get("error") or record.get("id") != 1:
        raise ValueError("El nodo no pudo verificar la consulta")
    return record["result"]


def observe(asset, address, reader=node):
    address = public_address(asset, address)

    def rpc(method, args=None):
        return reader(asset, method, args or [])

    if asset == "ETH":
        if int(rpc("eth_chainId"), 16) != 1:
            raise ValueError("Se requiere Ethereum mainnet")
        block = rpc("eth_getBlockByNumber", ["finalized", False])
        blockhash = block["hash"]
        if not re.fullmatch(r"0x[0-9a-fA-F]{64}", blockhash):
            raise ValueError("Identidad de bloque inválida")
        wei = int(
            rpc(
                "eth_getBalance",
                [address, {"blockHash": blockhash, "requireCanonical": True}],
            ),
            16,
        )
        if wei < 0 or wei.bit_length() > 256:
            raise ValueError("Saldo ETH inválido")
        quantity = f"{wei // 10**18}.{wei % 10**18:018d}".rstrip("0").rstrip(".")
        return {
            "quantity": quantity,
            "height": int(block["number"], 16),
            "block_hash": blockhash,
            "source": "Nodo Ethereum local · bloque finalizado",
        }
    chain = rpc("getblockchaininfo")
    wallet = rpc("getwalletinfo")
    if (
        chain["chain"] != "main"
        or chain["initialblockdownload"]
        or wallet["private_keys_enabled"] is not False
    ):
        raise ValueError(
            "Se requiere una cartera Bitcoin de observación sincronizada con mainnet"
        )
    blockhash = chain["bestblockhash"]
    if (
        wallet.get("scanning") is not False
        or wallet.get("lastprocessedblock", {}).get("hash") != blockhash
    ):
        raise ValueError("La cartera local aún no está sincronizada")
    info = rpc("getaddressinfo", [address])
    if not (info.get("ismine") or info.get("iswatchonly")):
        raise ValueError("Dirección ajena a la cartera de observación")
    outputs = rpc("listunspent", [1, 9999999, [address], True])
    if rpc("getbestblockhash") != blockhash:
        raise ValueError("Cambió la punta de la cadena; repita la lectura")
    total = Decimal(0)
    for o in outputs:
        n = Decimal(str(o["amount"]))
        if (
            o.get("address") != address
            or not n.is_finite()
            or n < 0
            or o["confirmations"] < 1
        ):
            raise ValueError("UTXO inválido")
        total += n
    return {
        "quantity": format(total, "f"),
        "height": chain["blocks"],
        "block_hash": blockhash,
        "source": "Bitcoin Core local · UTXO confirmados",
    }
