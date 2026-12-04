"""Puente TLS temporal y privado entre una tablet autorizada y Qunbit local."""

import argparse
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
from ipaddress import ip_address, ip_network
import json
import os
from pathlib import Path
import secrets
import ssl
from urllib.parse import urlsplit, urlunsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

PROFILE_DIR = Path(__file__).resolve().parents[1] / ".tools" / "qunbit-lan"
BIND: str
TABLET: str
PORT = 9443
AUTHORITY: str
ORIGIN: str
UPSTREAM = "127.0.0.1:8765"
LOCAL_ORIGIN = f"http://{UPSTREAM}"
DEVICE = "__Host-qunbit-device"
SESSIONS = {"qunbit-session", "qunbit-oidc", "qunbit-signup"}
RESPONSE_HEADERS = {
    "content-type",
    "content-security-policy",
    "permissions-policy",
    "referrer-policy",
    "x-content-type-options",
    "cache-control",
}


def provision(renew=False):
    PROFILE_DIR.mkdir(mode=0o700, exist_ok=True)
    names = ("ca.crt", "server.crt", "server.key", "device.token")
    exists = [(PROFILE_DIR / n).exists() for n in names]
    if all(exists) and not renew:
        return
    if any(exists) and not all(exists):
        raise SystemExit(
            "Material TLS incompleto. Revisa la carpeta privada antes de renovar la vinculación."
        )
    now = datetime.now(timezone.utc)
    ca_key, leaf_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Qunbit tablet LAN CA")]
    )
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, BIND)])

    def build(subject, key):
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=10))
            .not_valid_after(now + timedelta(days=30))
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
        )

    ca = (
        build(ca_name, ca_key)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    leaf = (
        build(leaf_name, leaf_key)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address(BIND))]),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, False, False, False, False),
            critical=True,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    for name, value in {
        "ca.crt": ca.public_bytes(serialization.Encoding.PEM),
        "server.crt": leaf.public_bytes(serialization.Encoding.PEM),
        "server.key": leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        "device.token": secrets.token_urlsafe(32).encode("ascii"),
    }.items():
        if renew and name == "device.token" and (PROFILE_DIR / name).exists():
            continue
        with (PROFILE_DIR / name).open("wb" if renew else "xb") as file:
            file.write(value)
        (PROFILE_DIR / name).chmod(0o600)


class Bridge(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self):
        sock, addr = super().get_request()
        if addr[0] != self.allowed:
            sock.close()
            raise OSError("Dispositivo ajeno")
        sock.settimeout(8)
        return self.tls.wrap_socket(
            sock, server_side=True, do_handshake_on_connect=False
        ), addr

    def handle_error(self, request, client_address):
        pass


class Request(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def reject(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def forward(self):
        if self.headers.get_all("Host") != [AUTHORITY]:
            return self.reject(403)
        origin = self.headers.get_all("Origin")
        if (self.command == "POST" or origin) and origin != [ORIGIN]:
            return self.reject(403)
        if (
            not self.path.startswith("/")
            or self.path.startswith("//")
            or "\\" in self.path
        ):
            return self.reject(400)
        url = urlsplit(self.path)
        if url.scheme or url.netloc or url.fragment:
            return self.reject(400)
        devices, forwarded = [], []
        for field in self.headers.get_all("Cookie", []):
            for pair in field.split(";"):
                name, sep, value = pair.strip().partition("=")
                if sep and name == DEVICE:
                    devices.append(value)
                if sep and name in SESSIONS:
                    forwarded.append(f"{name}={value}")
        if len(devices) != 1 or not hmac.compare_digest(
            devices[0].encode("latin-1"), self.server.token
        ):
            return self.reject(403)
        if (
            self.headers.get("Transfer-Encoding")
            or len(self.headers.get_all("Content-Length", [])) > 1
        ):
            return self.reject(400)
        raw_length = self.headers.get("Content-Length", "0")
        if not raw_length.isascii() or not raw_length.isdigit() or len(raw_length) > 5:
            return self.reject(400)
        length = int(raw_length)
        if length > 8192 or (self.command == "GET" and length):
            return self.reject(413)
        headers = {"Host": UPSTREAM, "Accept-Encoding": "identity"}
        if forwarded:
            headers["Cookie"] = "; ".join(forwarded)
        if self.command == "POST":
            headers.update(
                {
                    "Origin": LOCAL_ORIGIN,
                    "Content-Type": self.headers.get("Content-Type", ""),
                }
            )
        upstream = HTTPConnection("127.0.0.1", 8765, timeout=12)
        try:
            body = self.rfile.read(length) if length else None
            if length and len(body) != length:
                return self.reject(400)
            upstream.request(self.command, self.path, body, headers)
            reply = upstream.getresponse()
            data = reply.read(4_000_001)
            if len(data) > 4_000_000:
                return self.reject(502)
            out = []
            for name, value in reply.getheaders():
                key = name.lower()
                if key in RESPONSE_HEADERS:
                    out.append((name, value))
                if key == "set-cookie" and value.partition("=")[0] in SESSIONS:
                    if not any(
                        a.strip().lower() == "secure" for a in value.split(";")[1:]
                    ):
                        value += "; Secure"
                    out.append((name, value))
                if key == "location":
                    dest = urlsplit(value)
                    if dest.scheme or dest.netloc:
                        if (dest.scheme, dest.netloc) != ("http", UPSTREAM):
                            return self.reject(502)
                        value = urlunsplit(
                            ("https", AUTHORITY, dest.path, dest.query, dest.fragment)
                        )
                    if value.startswith("//") or "\\" in value:
                        return self.reject(502)
                    out.append((name, value))
            if url.path == "/api/config" and reply.status == 200:
                cfg = json.loads(data)
                cfg.update(origin=ORIGIN, google_available=False)
                data = json.dumps(cfg).encode()
            self.send_response(reply.status)
            for name, value in out:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except HTTPException, OSError, ValueError:
            return self.reject(502)
        finally:
            upstream.close()


def server(check=False):
    """El diagnóstico levanta otro listener en loopback, con idéntica validación TLS, Host y cookie."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(PROFILE_DIR / "server.crt", PROFILE_DIR / "server.key")
    http = Bridge(("127.0.0.1", 0) if check else (BIND, PORT), Request)
    http.tls = ctx
    http.allowed = "127.0.0.1" if check else TABLET
    http.token = (PROFILE_DIR / "device.token").read_bytes()
    return http


def verify():
    from http.client import HTTPResponse
    import socket
    import threading

    trust = ssl.create_default_context(cafile=str(PROFILE_DIR / "ca.crt"))
    with server(check=True) as http:
        t = threading.Thread(target=http.serve_forever)
        t.start()
        try:

            def test(path, method="GET", cookie=True, origin=None):
                with (
                    socket.create_connection(http.server_address, timeout=8) as tcp,
                    trust.wrap_socket(tcp, server_hostname=BIND) as tls,
                ):
                    hdr = [
                        f"{method} {path} HTTP/1.1",
                        f"Host: {AUTHORITY}",
                        "Connection: close",
                    ]
                    if cookie:
                        hdr.append(f"Cookie: {DEVICE}={http.token.decode('ascii')}")
                    if origin:
                        hdr.append(f"Origin: {origin}")
                    tls.sendall(("\r\n".join(hdr) + "\r\n\r\n").encode())
                    r = HTTPResponse(tls)
                    r.begin()
                    return r.status, r.read()

            ok, data = test("/api/config")
            assert ok == 200 and json.loads(data)["origin"] == ORIGIN
            assert test("/api/config", cookie=False)[0] == 403
            assert test("/api/me")[0] == 401
            assert (
                test("/api/control", "POST", origin="https://invalid.example")[0] == 403
            )
        finally:
            http.shutdown()
            t.join()
    print("TLS, procedencia, cookie de dispositivo y sesión comprobadas en loopback.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["provision", "renew", "run", "verify"])
    cli.add_argument("--pc", help="IPv4 del PC en su Wi-Fi privada")
    cli.add_argument("--tablet", help="IPv4 de la tablet autorizada")
    args = cli.parse_args()
    action = args.action
    profile = PROFILE_DIR / "network.json"
    if args.pc or args.tablet:
        if action != "provision" or not args.pc or not args.tablet or profile.exists():
            cli.error("Una vinculación nueva requiere provision --pc IP --tablet IP")
        selected = {"pc": args.pc, "tablet": args.tablet}
    elif profile.is_file():
        selected = json.loads(profile.read_text(encoding="utf-8"))
    else:
        cli.error("Primero vincula las dos direcciones privadas con provision")
    BIND, TABLET = (str(ip_address(selected[k])) for k in ("pc", "tablet"))
    private_networks = tuple(
        ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    )
    if BIND == TABLET or not all(
        any(ip_address(addr) in net for net in private_networks)
        for addr in (BIND, TABLET)
    ):
        cli.error("Se requieren dos IPv4 privadas distintas")
    AUTHORITY = f"{BIND}:{PORT}"
    ORIGIN = f"https://{AUTHORITY}"
    provision(renew=action == "renew")
    if not profile.exists():
        with profile.open("x", encoding="utf-8") as file:
            json.dump(selected, file)
    if action == "run":
        with server() as http:
            (PROFILE_DIR / "bridge.pid").write_text(str(os.getpid()), encoding="ascii")
            http.serve_forever()
    if action == "verify":
        verify()
