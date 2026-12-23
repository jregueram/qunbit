"""Small native GNOME/Windows status window. No access to pairing credentials."""
from pathlib import Path
import json
import os
import subprocess
import time
import tkinter as tk
from tkinter import ttk

root=Path(os.environ.get("QUNBIT_COMPUTE_HOME",Path.home()/".config"/"qunbit-compute"))
win=tk.Tk();win.title("Qunbit Compute - nodo auxiliar");win.geometry("550x485")
frame=ttk.Frame(win,padding=22);frame.pack(fill="both",expand=True)
ttk.Label(frame,text="QUNBIT COMPUTE",font=("Sans",20,"bold")).pack(anchor="w")
state=tk.StringVar(value="Esperando estado...")
details=tk.StringVar(value="")
ttk.Label(frame,textvariable=state,font=("Sans",13,"bold"),wraplength=500).pack(anchor="w",pady=(20,10))
ttk.Label(frame,textvariable=details,wraplength=500,justify="left").pack(anchor="w")
def command(action):
    try: subprocess.Popen(["systemctl","--user",action,"qunbit-compute.service"])
    except OSError:state.set("Usa el servicio de tu sistema operativo.")
bar=ttk.Frame(frame);bar.pack(side="bottom",fill="x")
if os.name!="nt":
    ttk.Button(bar,text="Iniciar",command=lambda:command("start")).pack(side="left")
    ttk.Button(bar,text="Detener",command=lambda:command("stop")).pack(side="left",padx=8)
ttk.Button(bar,text="Cerrar panel",command=win.destroy).pack(side="right")
def refresh():
    try:
        s=json.loads((root/"status.json").read_text(encoding="utf-8"))
        age=time.time()-s.get("last_seen",0)
        online=s.get("connected") and 0<=age<25
        state.set("Conectado con Qunbit" if online else "Sin conexion reciente")
        c=s.get("capacity",{})
        details.set("\n".join(["Servidor: "+str(s.get("server","—")),
             "Perfil: "+str(s.get("profile","—"))+" · "+str(s.get("state","—")),
             "Hilos disponibles para Qunbit: "+str(s.get("slots",0) if online else 0),
             "En curso: "+str(s.get("working",0) if online else 0)+" · procesos del último lote: "+
             str(s.get("processes_last","—"))+" · máximo: "+str(s.get("processes_peak","—")),
             "Pasarela "+str(s.get("version","—"))+" · cliente "+str(s.get("client","—")),
             "CPU: "+str(c.get("cpu_pct","—"))+" %  · RAM libre: "+str(c.get("free_mib","—"))+" MiB",
             "Temperatura CPU: "+str(c.get("temp_c","—"))+" °C",
             "Aceptados en sesión: "+str(s.get("accepted_session",0)),
             "Verificados en ZBook: "+str(s.get("counts",{}).get("accepted","—"))+
             " · utilizados: "+str(s.get("counts",{}).get("consumed","—")),
             "Fuente: "+("corriente" if c.get("plugged") else "batería o desconocida")+
             " · uso interactivo: "+("sí" if c.get("interactive") else "no"),
             "Ultimo contacto: "+str(round(max(0,age)))+" s",
             "Error: "+str(s.get("error","ninguno"))]))
    except (OSError,ValueError,TypeError):
        state.set("Sin datos del nodo");details.set("Instala y vincula el cliente primero.")
    win.after(2000,refresh)
refresh();win.mainloop()
