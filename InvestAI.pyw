"""Compatibilidad con accesos directos de la Alpha."""
import runpy
from pathlib import Path
runpy.run_path(str(Path(__file__).with_name("Qunbit.pyw")),run_name="__main__")
