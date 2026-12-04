"""Prepare the signed public Android release served by the Render gateway."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import gettempdir, TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
ANDROID = ROOT / ".tools/android"
DIRECTORY = "infrastructure/render/gateway/android"
# Certificate of the public app installed on existing devices (versionCode 9).
SIGNER = "450586ba8429d7672ef7af70ab6fa3f7a552d3acbfb824a45a05caa242571ea7"


def describe(apk, origin):
    with ZipFile(apk) as archive:
        if (
            not origin.startswith("https://")
            or origin.encode("ascii") not in archive.read("classes.dex")
            or any("qunbit_lan_ca" in name.lower() for name in archive.namelist())
        ):
            raise ValueError("Se necesita el APK del servicio público.")
    java = ANDROID / "jdk/jdk-17.0.21.1+2/bin/java.exe"
    build = ANDROID / "build/android-15"
    verified = subprocess.check_output(
        [java, "-jar", build / "lib/apksigner.jar", "verify", "--print-certs", apk],
        text=True,
    )
    if re.findall(
        r"^Signer #\d+ certificate SHA-256 digest: ([0-9a-f]{64})$", verified, re.M
    ) != [SIGNER]:
        raise ValueError("La firma del APK no coincide con la app instalada.")
    info = subprocess.check_output(
        [build / "aapt2.exe", "dump", "badging", apk], text=True, encoding="utf-8"
    )
    match = re.search(
        r"^package: name='ch\.investai\.terminal' versionCode='([1-9][0-9]{0,9})' versionName='([A-Za-z0-9._+-]{1,60})'",
        info,
        re.M,
    )
    if not match or int(match[1]) > 2100000000:
        raise ValueError("El identificador o la versión del APK son incorrectos.")
    with apk.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "versionCode": int(match[1]),
        "versionName": match[2],
        "sha256": digest,
        "size": apk.stat().st_size,
    }


def filename(metadata):
    return f"qunbit-{metadata['versionCode']}.apk"


def encode(metadata):
    return (json.dumps(metadata, ensure_ascii=True) + "\n").encode("ascii")


def stage(apk, relay):
    from backend.authority import exclusive

    dest = relay.resolve() / DIRECTORY
    gateway = dest.parent / "server.mjs"
    if not gateway.is_file():
        raise ValueError("El destino debe ser la raíz del proyecto del relay.")
    origin = (ROOT / "config/public-origin.txt").read_text(encoding="ascii").strip()
    dest.mkdir(exist_ok=True)
    lock_id = hashlib.sha256(os.fsencode(os.path.normcase(dest))).hexdigest()
    with (
        exclusive(Path(gettempdir()) / "qunbit-android" / lock_id),
        TemporaryDirectory(dir=dest) as work,
    ):
        work = Path(work)
        candidate = work / "public.apk"
        candidate.write_bytes(apk.read_bytes())
        metadata = describe(candidate, origin)
        manifest = dest / "latest.json"
        if (
            manifest.exists()
            and json.loads(manifest.read_bytes())["versionCode"]
            > metadata["versionCode"]
        ):
            raise ValueError("La versión anunciada ya es superior.")
        final = dest / filename(metadata)
        if final.is_file():
            if final.read_bytes() != candidate.read_bytes():
                raise ValueError(
                    "Ese código de versión ya identifica otro APK. Increméntalo."
                )
        else:
            candidate.replace(final)
        pending = work / "latest.json"
        pending.write_bytes(encode(metadata))
        pending.replace(manifest)
    return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path)
    parser.add_argument("--relay", type=Path, required=True)
    args = parser.parse_args()
    print(encode(stage(args.apk, args.relay)).decode("ascii").strip())
