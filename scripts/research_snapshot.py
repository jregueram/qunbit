"""Inventario público de repositorios oficiales, bajo demanda, sin autenticación."""

from datetime import datetime, timezone
import json
from urllib.request import Request, urlopen

repos = (
    "nautechsystems/nautilus_trader",
    "QuantConnect/Lean",
    "hummingbot/hummingbot",
    "hummingbot/condor",
    "freqtrade/freqtrade",
    "TauricResearch/TradingAgents",
    "online-ml/river",
    "qiskit/qiskit",
    "mlflow/mlflow",
    "polakowo/vectorbt",
    "optuna/optuna",
    "ggml-org/llama.cpp",
)
if __name__ == "__main__":
    print("# Inventario público de dependencias\n")
    print("Consulta UTC", datetime.now(timezone.utc).isoformat(), "\n")
    print(
        "| Repositorio oficial | Licencia declarada por GitHub | Último push UTC | Archivado |"
    )
    print("|---|---|---|---|")
    for repo in repos:
        try:
            with urlopen(
                Request(
                    "https://api.github.com/repos/" + repo,
                    headers={"User-Agent": "invest-ai-research"},
                ),
                timeout=12,
            ) as res:
                row = json.load(res)
            print(
                f"| [{repo}]({row['html_url']}) | {(row['license'] or {}).get('spdx_id', 'revisar')} | {row['pushed_at']} | {row['archived']} |"
            )
        except OSError as exc:
            print(f"| {repo} | Consulta pendiente ({type(exc).__name__}) | — | — |")
