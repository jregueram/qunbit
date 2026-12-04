"""Consulta OSV para versiones instaladas en perfiles del proyecto. Solo nombre y versión de PyPI."""

import json
from pathlib import Path
import subprocess
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]


def main():
    profiles = [
        ".venv",
        ".tools/lab-env",
        ".tools/quant-env",
        ".tools/mlflow-env",
        ".tools/browser-test",
    ]
    seen = {}
    for profile in profiles:
        exe = ROOT / profile / "Scripts/python.exe"
        if not exe.exists():
            continue
        data = json.loads(
            subprocess.check_output(
                [
                    exe,
                    "-c",
                    "import json,importlib.metadata as m;print(json.dumps([(d.metadata['Name'],d.version) for d in m.distributions()]))",
                ]
            )
        )
        for name, version in data:
            seen.setdefault((name.lower(), version), []).append(profile)
    print("Paquetes y versiones distintos consultados:", len(seen))
    packages = sorted(seen)
    findings = 0
    for start in range(0, len(packages), 100):
        batch = packages[start : start + 100]
        query = {
            "queries": [
                {"package": {"ecosystem": "PyPI", "name": name}, "version": version}
                for name, version in batch
            ]
        }
        request = Request(
            "https://api.osv.dev/v1/querybatch",
            data=json.dumps(query).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=30) as reply:
            results = json.load(reply)["results"]
        if len(results) != len(batch):
            raise ValueError("Cobertura incompleta")
        for (name, version), record in zip(batch, results, strict=True):
            for vuln in record.get("vulns", []):
                findings += 1
                print(name, version, vuln["id"], ", ".join(seen[(name, version)]))
    print("Avisos encontrados:", findings)


if __name__ == "__main__":
    main()
