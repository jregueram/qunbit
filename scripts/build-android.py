"""Build the HTTPS Android client with pinned command-line tools."""

from pathlib import Path
import argparse
import json
import ipaddress
import re
import shutil
import ssl
from urllib.parse import urlsplit
import os
import secrets
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(os.environ.get("QUNBIT_ANDROID_TOOLS", ROOT / ".tools" / "android"))
SOURCE = ROOT / "android"
TARGET = ROOT / "dist" / "qunbit-v1.1-beta-debug.apk"
LAN_TARGET = ROOT / ".tools" / "qunbit-lan" / "qunbit-v1.1-beta-lan.apk"


def verified_origin(value):
    if not value:
        return ""
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/?", value):
        raise ValueError(
            "Se requiere un origen HTTPS sin credenciales, rutas ni parámetros"
        )
    url = urlsplit(value)
    labels = url.hostname.split(".")
    if (
        len(labels) < 2
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in labels
        )
        or url.port == 0
    ):
        raise ValueError("El dominio de publicación es inválido")
    return (
        "https://"
        + url.hostname
        + (f":{url.port}" if url.port not in (443, None) else "")
    )


def resources_for(origin, ca_cert, out):
    if (SOURCE/"res/drawable-nodpi/qunbit.png").read_bytes() != (ROOT/"dashboard/qunbit-icon.png").read_bytes():
        raise ValueError("El icono Android debe coincidir con el favicon de Qunbit. Regenera ambos con scripts/brand-icon.py.")
    if ca_cert is None:
        return SOURCE / "res"
    host = urlsplit(origin).hostname
    address = ipaddress.ip_address(host or "")
    networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if not any(address in ipaddress.ip_network(n) for n in networks):
        raise ValueError("La CA local requiere una dirección IPv4 privada de la LAN")
    pem = Path(ca_cert).read_text(encoding="ascii").strip()
    if not re.fullmatch(
        r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----", pem
    ):
        raise ValueError("Se requiere solamente el certificado público PEM de la CA")
    der = ssl.PEM_cert_to_DER_cert(pem)
    target = out / "res"
    shutil.copytree(SOURCE / "res", target)
    raw = target / "raw"
    raw.mkdir()
    (raw / "qunbit_lan_ca.der").write_bytes(der)
    config = target / "xml" / "network_security.xml"
    policy = config.read_text(encoding="utf-8").replace(
        "</network-security-config>",
        '<domain-config cleartextTrafficPermitted="false"><domain includeSubdomains="false">'
        + str(address)
        + '</domain><trust-anchors><certificates src="@raw/qunbit_lan_ca"/></trust-anchors></domain-config></network-security-config>',
    )
    config.write_text(policy, encoding="utf-8")
    return target


def build(origin, ca_cert=None, device_token_file=None, manifest=None):
    origin = verified_origin(origin)
    if bool(ca_cert) != bool(device_token_file):
        raise ValueError(
            "El perfil LAN privado necesita su CA y el secreto de su dispositivo"
        )
    token = (
        device_token_file.read_text(encoding="ascii").strip()
        if device_token_file
        else ""
    )
    if device_token_file and not re.fullmatch(r"[a-zA-Z0-9_-]{32,160}", token):
        raise ValueError("Formato de secreto del dispositivo inválido")
    jdk = TOOLS / "jdk" / "jdk-17.0.21.1+2" / "bin"
    sdk = TOOLS / "sdk" / "android-35" / "android.jar"
    android = TOOLS / "build" / "android-15"
    java = jdk / "java.exe"
    signer = android / "lib" / "apksigner.jar"
    build_dir = Path(os.environ.get("QUNBIT_ANDROID_BUILD_DIR") or TOOLS)
    build_dir.mkdir(parents=True, exist_ok=True)
    keys = TOOLS / "keys"
    keys.mkdir(exist_ok=True)
    env = os.environ.copy()
    # Local Android debug identity. Never included in the exported ZIP or APK.
    password = keys / "debug.password"
    key = keys / "debug.p12"
    if not password.exists():
        with password.open("x", encoding="ascii") as output:
            output.write(secrets.token_urlsafe(32))
    env["INVESTAI_DEBUG_KEYPASS"] = password.read_text(encoding="ascii")

    def run(*args):
        subprocess.run([str(x) for x in args], check=True, env=env)

    if not key.exists():
        run(
            jdk / "keytool.exe",
            "-genkeypair",
            "-keystore",
            key,
            "-alias",
            "androiddebugkey",
            "-storepass:env",
            "INVESTAI_DEBUG_KEYPASS",
            "-keypass:env",
            "INVESTAI_DEBUG_KEYPASS",
            "-keyalg",
            "RSA",
            "-keysize",
            "2048",
            "-validity",
            "3650",
            "-dname",
            "CN=Invest AI local debug",
        )
    target = LAN_TARGET if ca_cert else TARGET
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=build_dir) as temp:
        out = Path(temp)
        classes = out / "classes"
        classes.mkdir()
        config = out / "ServiceConfig.java"
        config.write_text(
            "package ch.investai.terminal; final class ServiceConfig { static final String ORIGIN = "
            + json.dumps(origin)
            + "; static final String DEVICE_TOKEN = "
            + json.dumps(token)
            + "; }",
            encoding="ascii",
        )
        run(
            android / "aapt2.exe",
            "compile",
            "--dir",
            resources_for(origin, ca_cert, out),
            "-o",
            out / "compiled.zip",
        )
        run(
            android / "aapt2.exe",
            "link",
            "-I",
            sdk,
            "--manifest",
            manifest or SOURCE / "AndroidManifest.xml",
            "-o",
            out / "base.apk",
            out / "compiled.zip",
        )
        run(
            jdk / "javac.exe",
            "-encoding",
            "UTF-8",
            "--release",
            "8",
            "-classpath",
            sdk,
            "-d",
            classes,
            config,
            *SOURCE.glob("src/**/*.java"),
        )
        run(
            java,
            "-cp",
            android / "lib" / "d8.jar",
            "com.android.tools.r8.D8",
            "--min-api",
            "26",
            "--lib",
            sdk,
            "--output",
            out,
            *classes.glob("**/*.class"),
        )
        with ZipFile(out / "base.apk", "a", compression=ZIP_STORED) as apk:
            from android_qwen_runtime import package
            package(apk)
            apk.write(out / "classes.dex", "classes.dex")
            # The predeployment view shares its HTML, charts, styles and brand files with the PC.
            for path in sorted((ROOT / "dashboard").rglob("*")):
                if path.is_file() and path.suffix in (
                    ".html",
                    ".css",
                    ".js",
                    ".png",
                    ".svg",
                    ".woff2",
                    ".txt",
                ):
                    apk.write(
                        path,
                        "assets/terminal/"
                        + path.relative_to(ROOT / "dashboard").as_posix(),
                        compress_type=ZIP_DEFLATED,
                    )
        run(android / "zipalign.exe", "-f", "4", out / "base.apk", out / "aligned.apk")
        run(
            java,
            "-jar",
            signer,
            "sign",
            "--ks",
            key,
            "--ks-pass",
            "env:INVESTAI_DEBUG_KEYPASS",
            "--v4-signing-enabled",
            "false",
            "--out",
            out / "signed.apk",
            out / "aligned.apk",
        )
        run(java, "-jar", signer, "verify", "--verbose", out / "signed.apk")
        # Stage on the destination volume so publication stays atomic across drives.
        with TemporaryDirectory(dir=target.parent) as stage_dir:
            staged = Path(stage_dir) / target.name
            shutil.copyfile(out / "signed.apk", staged)
            staged.replace(target)
    print(target)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    origin_file = ROOT / "config" / "public-origin.txt"
    default = (
        origin_file.read_text(encoding="utf-8").strip() if origin_file.is_file() else ""
    )
    cli.add_argument(
        "--origin", default=os.environ.get("QUNBIT_PUBLIC_ORIGIN", default)
    )
    cli.add_argument(
        "--ca-cert",
        type=Path,
        help="Certificado público de esta instalación privada de la LAN (PEM)",
    )
    cli.add_argument(
        "--device-token-file",
        type=Path,
        help="Fichero privado de alta de este dispositivo LAN",
    )
    cli.add_argument("--manifest", type=Path, help="Manifiesto con la versión de entrega")
    args = cli.parse_args()
    build(args.origin, args.ca_cert, args.device_token_file, args.manifest)
