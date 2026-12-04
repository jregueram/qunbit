"""Comprueba el APK de prepublicación en una Xiaomi Pad 6 autorizada sin túnel ADB."""

from pathlib import Path
import argparse
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
ADB = ROOT / ".tools/android/usb/platform-tools/adb.exe"
PKG = "ch.investai.terminal"


def command(*args):
    return subprocess.check_output(
        [str(x) for x in args], encoding="utf-8", errors="replace"
    ).strip()


def verify(lan=False):
    artifact = (
        ".tools/qunbit-lan/qunbit-v1.1-beta-lan.apk" if lan else "dist/qunbit-v1.1-beta-debug.apk"
    )
    with ZipFile(ROOT / artifact) as apk:
        for path in (ROOT / "dashboard").rglob("*"):
            if path.is_file() and path.suffix in (
                ".html",
                ".css",
                ".js",
                ".png",
                ".svg",
                ".woff2",
                ".txt",
            ):
                assert (
                    apk.read(
                        "assets/terminal/"
                        + path.relative_to(ROOT / "dashboard").as_posix()
                    )
                    == path.read_bytes()
                ), path
    rows = [
        row.split() for row in command(ADB, "devices").splitlines()[1:] if row.strip()
    ]
    if len(rows) != 1 or rows[0][1] != "device":
        raise RuntimeError("Una tablet autorizada requerida")
    serial = rows[0][0]

    def adb(*args):
        return command(ADB, "-s", serial, *args)

    if adb("shell", "getprop", "ro.product.device") != "pipa":
        raise RuntimeError("Xiaomi Pad 6 requerida")
    print(adb("shell", "am", "start", "-W", "-n", PKG + "/.TerminalActivity"))
    filename = "/data/local/tmp/qunbit-v02-test.xml"
    try:
        # Leer exclusivamente la app identificada como ventana activa.
        focus = adb("shell", "dumpsys", "window")
        if not any(
            "mCurrentFocus" in line and PKG in line for line in focus.splitlines()
        ):
            raise RuntimeError("Desbloquee la Xiaomi y abra Qunbit")

        def find_screen(label):
            for attempt in range(6):
                adb("shell", "uiautomator", "dump", filename)
                raw = adb("exec-out", "cat", filename)
                nodes = [
                    n.attrib
                    for n in ET.fromstring(raw).iter("node")
                    if n.get("package") == PKG
                ]
                texts = " ".join(
                    n.get("text", "") + " " + n.get("content-desc", "") for n in nodes
                )
                if label in texts:
                    return texts, nodes
                time.sleep(0.5)
            raise RuntimeError("No apareció la pantalla de Qunbit esperada: " + label)

        texts, nodes = find_screen("Crear cuenta")
        for label in (
            "Qunbit",
            "Correo electrónico",
            "Contraseña de Qunbit",
            "Iniciar sesión",
            "Crear cuenta",
        ):
            assert label in texts, label
        assert "Dirección del servidor" not in texts
        assert "código de acceso" not in texts.lower()
        assert all(n.get("text") != "Simulación" for n in nodes)
        if lan:
            assert "Servicio pendiente de publicación" not in texts
        else:
            assert "Servicio pendiente de publicación" in texts

        def tap(nodes, label):
            link = next(
                n for n in nodes if label in (n.get("text"), n.get("content-desc"))
            )
            x1, y1, x2, y2 = map(int, re.findall(r"\d+", link["bounds"]))
            adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))

        tap(nodes, "Crear cuenta")
        texts, nodes = find_screen("Crear tu cuenta")
        assert "Correo electrónico" in texts and "Contraseña de Qunbit" in texts
        if lan:
            button = next(
                n
                for n in nodes
                if n.get("class") == "android.widget.Button"
                and n.get("text") == "Crear cuenta"
            )
            assert button["enabled"] == "true"
            print(
                "Xiaomi Pad 6: formulario de alta por Wi-Fi y HTTPS disponible, botón habilitado. Datos privados de cuenta sin introducir."
            )
        else:
            tap(nodes, "Entrar")
            find_screen("Iniciar sesión")
            print(
                "APK y PC: assets idénticos. En Xiaomi: acceso, alta y aviso de publicación, sin ajustes de URL."
            )
    finally:
        adb("shell", "rm", "-f", filename)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--lan", action="store_true")
    verify(cli.parse_args().lan)
