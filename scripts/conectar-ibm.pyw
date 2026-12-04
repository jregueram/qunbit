"""Recibe la clave en una ventana local y la cifra para este usuario de Windows."""

from pathlib import Path
import sys
import tkinter as tk
from tkinter import ttk
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from security.ibm_local import save
from engines.quantum.setup_ibm import save_policy


def main():
    window = tk.Tk()
    window.title("Qunbit · Conectar IBM Quantum")
    window.resizable(False, False)
    window.attributes("-topmost", True)
    frame = ttk.Frame(window, padding=22)
    frame.pack()
    ttk.Label(
        frame, text="Conectar el procesador cuántico", font=("Segoe UI", 15, "bold")
    ).grid(row=0, column=0, sticky="w")
    ttk.Label(
        frame,
        text="En IBM Quantum abre API key y pulsa Copiar. Pégala aquí para que Qunbit pueda enviar circuitos a tu instancia gratuita.",
        wraplength=430,
    ).grid(row=1, column=0, sticky="w", pady=8)
    ttk.Button(
        frame,
        text="Abrir IBM Quantum",
        command=lambda: webbrowser.open("https://quantum.cloud.ibm.com/"),
    ).grid(row=2, column=0, sticky="w")
    ttk.Label(frame, text="Clave API de IBM Cloud").grid(
        row=3, column=0, sticky="w", pady=(15, 2)
    )
    token = ttk.Entry(frame, width=57, show="•")
    token.grid(row=4, column=0, sticky="ew")
    ttk.Label(
        frame, text="CRN de la instancia Open Plan (opcional si solo tienes una)"
    ).grid(row=5, column=0, sticky="w", pady=(12, 2))
    crn = ttk.Entry(frame, width=57)
    crn.grid(row=6, column=0, sticky="ew")
    status = ttk.Label(
        frame, text="La clave se cifra con tu usuario de Windows.", wraplength=425
    )
    status.grid(row=7, column=0, sticky="w", pady=10)

    def accept():
        try:
            save(token.get(), crn.get())
            token.delete(0, "end")
            save_policy(ROOT / "data/qunbit-v02", enable=True)
        except (ValueError, OSError) as exc:
            status.config(text=str(exc))
            return
        window.destroy()

    ttk.Button(frame, text="Guardar y conectar", command=accept).grid(
        row=8, column=0, sticky="e"
    )
    window.bind("<Return>", lambda _: accept())
    token.focus_set()
    window.mainloop()


if __name__ == "__main__":
    main()
