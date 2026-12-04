"""Configuración privada de proveedores cuánticos desde el escritorio Windows."""

import hashlib
import json
import os
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, ttk
from uuid import UUID

from engines.quantum.setup_free import NAMES, account_path, write_account

ROOT = Path(__file__).resolve().parents[2]
STATUS = ROOT / "data/qunbit-v02/quantum-free-pool-status.json"
PROFILES = {
    "iqm": (
        "IQM Resonance",
        "https://resonance.iqm.tech/",
        "La cuenta es Starter, sólo dispone de crédito gratuito y seguirá sin medio de pago ni recarga.",
        ("Token API", "Procesador"),
    ),
    "openquantum": (
        "Open Quantum",
        "https://www.openquantum.com/settings/keys",
        (
            "La organización es exclusiva de Spark, sin saldo Full o Limited, tarjeta ni autorrecarga. "
            "Autorizo distribuir el circuito, sus parámetros y resultados a los operadores de Public Compute. "
            "Quantum Rings puede conservarlos, venderlos o usarlos para entrenar IA."
        ),
        ("UUID de la organización", "Client ID", "Client secret"),
    ),
    "quafu_classic": ("Quafu clásico", "https://quafu.baqis.ac.cn/", "Consultar los procesadores de esta cuenta.", ("Token API",)),
    "quafu": (
        "Quafu-SQC",
        "https://quafu-sqc.baqis.ac.cn/",
        "He comprobado que SQCLab admite este uso gratuito y autorizo el envío dlos circuitos de investigación y del motor paper.",
        ("Token API",),
    ),
    "quandela": (
        "Quandela Cloud",
        "https://cloud.quandela.com/",
        "Autorizo consultar la ficha del procesador.",
        ("Token API", "Plataforma qpu:"),
    ),
}


def settings(provider, fields, accepted):
    values = [item.strip() for item in fields]
    if not accepted or len(values) != len(PROFILES[provider][3]) or not all(values):
        raise ValueError("Completa los campos y confirma las condiciones de la cuenta.")
    if provider == "openquantum":
        try:
            org = str(UUID(values[0]))
        except ValueError:
            raise ValueError(
                "El UUID de la organización debe ser el que figura en el portal."
            ) from None
        values = [org, org, org, *values[1:]]
    elif provider in ("iqm", "quafu"):
        if provider == "iqm" and values[1] not in ("garnet", "emerald"):
            raise ValueError("Selecciona un procesador de tu cuenta.")
        values.insert(1, hashlib.sha256(values[0].encode()).hexdigest())
    elif provider == "quandela":
        from engines.quantum.quandela_cloud import PLATFORM

        if not PLATFORM.fullmatch(values[1]):
            raise ValueError("Usa el nombre qpu: de tu plataforma física.")
    return dict(zip(NAMES[provider], values, strict=True))


def build(window):
    window.title("Qunbit · Configurar QPU")
    window.geometry("660x500")
    window.minsize(580, 465)
    tabs = ttk.Notebook(window)
    tabs.pack(fill="both", expand=True, padx=14, pady=14)
    states = {}
    receipt_dir = STATUS.parent / "qpu-multiproveedor"
    latest = max(
        receipt_dir.glob("verificacion-hardware-????-??-??.json"), default=None
    )
    receipts = {}
    if latest:
        try:
            report = json.loads(latest.read_text(encoding="utf-8"))
            verified_at = report["verified_at"][:10]
            for entry in report["results"]:
                if (
                    entry["job_id"]
                    and entry["shots"] > 0
                    and sum(entry["counts"].values()) == entry["shots"]
                ):
                    receipts[entry["provider"]] = (
                        f"Prueba física del {verified_at} · {entry['device']} · {entry['shots']} mediciones"
                    )
        except OSError, KeyError, TypeError, ValueError:
            receipts.clear()

    def add(provider, profile):
        name, url, consent, fields = profile
        tab = ttk.Frame(tabs, padding=16)
        tabs.add(tab, text=name)
        saved = tk.BooleanVar(
            value=account_path(provider).is_file() if os.name == "nt" else False
        )
        banner = tk.StringVar()
        ttk.Label(tab, textvariable=banner, wraplength=525).pack(anchor="w", pady=5)
        actions = ttk.Frame(tab)
        actions.pack(fill="x")
        slot = ttk.Frame(tab)
        slot.pack(fill="x")
        form = ttk.Frame(slot)

        def display(editing):
            banner.set(
                "Credencial guardada en este HP. Qunbit la carga al confirmar el arranque."
                if saved.get()
                else "Pendiente de vincular a este HP."
            )
            if editing:
                form.pack(fill="x")
            else:
                form.pack_forget()
            if saved.get():
                toggle.config(
                    text="Cancelar cambio" if editing else "Cambiar credencial",
                    command=lambda: display(not editing),
                )
                toggle.pack(anchor="w")

        toggle = ttk.Button(actions)
        display(not saved.get())
        ttk.Button(
            form,
            text="Abrir el portal de " + name,
            command=lambda: webbrowser.open(url),
        ).pack(anchor="w", pady=(0, 8))
        entries = []
        for field in fields:
            ttk.Label(form, text=field).pack(anchor="w")
            var = tk.StringVar()
            entries.append(var)
            if field == "Procesador":
                entry = ttk.Combobox(
                    form,
                    textvariable=var,
                    values=("garnet", "emerald"),
                    state="readonly",
                )
                entry.current(0)
            else:
                entry = ttk.Entry(
                    form,
                    textvariable=var,
                    show="*" if field in ("Token API", "Client secret") else "",
                )
            entry.pack(fill="x", pady=(1, 5))
        notice = tk.StringVar()
        if provider == "openquantum":

            def import_key():
                path = filedialog.askopenfilename(
                    parent=window, filetypes=[("Clave SDK JSON", "*.json")]
                )
                if not path:
                    return
                try:
                    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
                    vals = [data[k] for k in ("client_id", "client_secret")]
                    if not all(isinstance(v, str) and v.strip() for v in vals):
                        raise ValueError
                    for var, v in zip(entries[1:], vals, strict=True):
                        var.set(v)
                    if data.get("organization_id"):
                        entries[0].set(str(data["organization_id"]))
                    notice.set("Clave importada. Comprueba el UUID de tu organización.")
                except OSError, ValueError, TypeError, KeyError:
                    notice.set("El archivo debe contener client_id y client_secret.")

            ttk.Button(
                form, text="Importar clave SDK en JSON", command=import_key
            ).pack(anchor="w")
        consent_var = tk.BooleanVar()
        tk.Checkbutton(
            form,
            text=consent,
            variable=consent_var,
            wraplength=510,
            justify="left",
            anchor="w",
        ).pack(fill="x", pady=6)

        def save():
            try:
                values = settings(
                    provider, [v.get() for v in entries], consent_var.get()
                )
                write_account(provider, values)
            except ValueError as error:
                notice.set(str(error))
                return
            except OSError, RuntimeError:
                notice.set(
                    "Windows no pudo guardar la credencial cifrada para este usuario."
                )
                return
            for label, var in zip(fields, entries, strict=True):
                if label in ("Token API", "Client secret"):
                    var.set("")
            saved.set(True)
            display(False)
            notice.set(
                "Credencial cifrada en el HP. El observador comprobará el acceso en su próxima consulta."
            )

        ttk.Button(form, text="Guardar en este HP", command=save).pack(anchor="w")
        ttk.Label(tab, textvariable=notice, wraplength=525).pack(anchor="w", pady=5)
        states[name] = tk.StringVar()
        ttk.Label(tab, textvariable=states[name], wraplength=525).pack(anchor="w")
        if name in receipts:
            ttk.Label(tab, text=receipts[name], wraplength=525).pack(anchor="w", pady=6)

    for key, profile in PROFILES.items():
        add(key, profile)

    def refresh():
        try:
            data = json.loads(STATUS.read_text(encoding="utf-8"))
            timestamp = str(data["updated_at"])[:19].replace("T", " ")
            rows = {
                r["provider"]: r
                for r in data["providers"]
                if isinstance(r, dict) and r.get("state")
            }
        except OSError, ValueError, KeyError, TypeError:
            rows = {}
        for name, state in states.items():
            row = rows.get(name)
            state.set(
                f"Último informe del HP ({timestamp} UTC) · {row['state']}\n{row.get('reason', '')}"
                if row
                else "A la espera del informe del HP."
            )
        window.after(3000, refresh)

    refresh()
    return tabs


if __name__ == "__main__":
    root = tk.Tk()
    build(root)
    root.mainloop()
