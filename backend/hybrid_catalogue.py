"""Read the build's analytical capability contract without loading scientific SDKs."""
import json
from functools import lru_cache
from pathlib import Path

CATALOG = Path(__file__).resolve().parents[1] / "extensions/hybrid/qunbit_extension/resources/capabilities.json"
STATUS = {
    "experimental_simulator": "Simulación experimental",
    "local_implementation": "Implementación local",
    "requires_dataset_and_training": "Requiere datos y entrenamiento",
    "partial_requires_integration": "Integración parcial",
    "original_preserved": "Función original conservada",
    "partial_requires_formulation": "Formulación parcial",
    "optional_unverified": "Opcional, pendiente de verificar",
    "historical_reference_not_default": "Referencia histórica",
    "metadata_valuation_original_preserved": "Metadatos y valoración original",
    "partial_requires_external_evidence": "Requiere evidencia externa",
    "original_or_contract_unverified": "Contrato pendiente de verificar",
    "partial_local_and_original": "Implementación local y original parcial",
}


@lru_cache(maxsize=1)
def catalogue():
    data = json.loads(CATALOG.read_bytes())
    return {
        "version": data["version"],
        "items": [dict(id=row["id"], area=row["area"], name=row["function"],
                       status=STATUS.get(row["status"], row["status"]), limitation=row["limitation"])
                  for row in data["capabilities"]],
    }
