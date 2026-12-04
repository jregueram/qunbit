"""Optional local MLflow tracking. Credentials and remote URIs are never inputs."""

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from learning.lab import DIGEST, run_lab
from learning.online import OnlineModel


EXPERIMENT = "invest-ai-historico"


def _client(directory):
    os.environ["MLFLOW_DISABLE_TELEMETRY"] = "true"
    os.environ["DO_NOT_TRACK"] = "true"
    os.environ["MLFLOW_DISABLE_AGENT_HINT"] = "1"
    from mlflow.tracking import MlflowClient

    directory = Path(directory).resolve()
    if str(directory).startswith(("\\\\", "//")):
        raise ValueError("Se requiere una ruta local del equipo")
    directory.mkdir(parents=True, exist_ok=True)
    uri = "sqlite:///" + (directory / "tracking.sqlite3").as_posix()
    client = MlflowClient(tracking_uri=uri, registry_uri=uri)
    artifacts = directory / "artifacts"
    return client, artifacts


def _local_folder(uri, artifacts):
    parts = urlsplit(uri)
    if parts.scheme != "file" or parts.netloc:
        raise ValueError("Ubicación de artefacto externa")
    path = Path(url2pathname(parts.path)).resolve()
    if not path.is_relative_to(artifacts.resolve()):
        raise ValueError("Ubicación de artefacto fuera del directorio del experimento")
    return path


def _canonical(obj):
    return json.dumps(
        obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode()


def _weights(result):
    model = result["learning"]["active_model"]
    return {
        "schema": 1,
        "type": "logistic-sgd-eur-chf-v1",
        "source_sha256": result["sha256"],
        "version": model["version"],
        "bias": model["bias"],
        "weight": model["weight"],
        "last_observation": result["learning"]["last_observation"],
    }


def track(directory):
    client, artifacts = _client(directory)
    result = run_lab(artifacts.parent / "lab.sqlite3")
    experiment = client.get_experiment_by_name(EXPERIMENT)
    if not experiment:
        try:
            eid = client.create_experiment(
                EXPERIMENT, artifact_location=artifacts.as_uri()
            )
        except Exception:
            experiment = client.get_experiment_by_name(EXPERIMENT)
            if not experiment:
                raise
        else:
            experiment = client.get_experiment(eid)
    _local_folder(experiment.artifact_location, artifacts)
    model = _weights(result)
    digest = hashlib.sha256(_canonical(model)).hexdigest()
    run = client.create_run(
        experiment.experiment_id,
        tags={
            "invest.role": "candidato",
            "invest.model_sha256": digest,
            "invest.data_sha256": DIGEST,
        },
    )
    key = run.info.run_id
    try:
        _local_folder(run.info.artifact_uri, artifacts)
        settings = {
            "model": model["type"],
            "version": model["version"],
            "learning_rate": 0.05,
            "feature_clip_pct": 3.0,
            "direction_horizon": "next_published_fixing",
            "strategy_experiment": result["league"]["experiment_id"],
            "dataset": "EXR.D.CHF.EUR.SP00.A",
        }
        metrics = {
            "prequential_brier": result["learning"]["mean_brier"],
            "n_scored": result["learning"]["scored"],
            "brier_neutral": 0.25,
            "micro_momentum_net": result["backtest"]["accounts"][0]["momentum"][
                "net_return"
            ],
            "rl_holdout_fills": result["league"]["holdout_result"]["fills"],
        }
        for field, value in settings.items():
            client.log_param(key, field, value)
        for field, value in metrics.items():
            client.log_metric(key, field, value)
        client.log_dict(key, model, "weights.json")
        client.log_dict(key, result, "research-report.json")
        client.set_terminated(key, status="FINISHED")
    except Exception:
        client.set_terminated(key, status="FAILED")
        raise
    return inspect_run(directory, key)


def inspect_run(directory, run_id):
    client, artifacts = _client(directory)
    run = client.get_run(run_id)
    if run.info.status != "FINISHED":
        raise ValueError("Expediente sin finalizar")
    path = _local_folder(run.info.artifact_uri, artifacts)
    weights = json.loads((path / "weights.json").read_text(encoding="utf-8"))
    digest = hashlib.sha256(_canonical(weights)).hexdigest()
    if (
        digest != run.data.tags.get("invest.model_sha256")
        or weights["source_sha256"] != DIGEST
    ):
        raise ValueError("Huella del modelo incorrecta")
    return {
        "run_id": run_id,
        "status": run.info.status,
        "model_sha256": digest,
        "model": weights,
        "metrics": run.data.metrics,
        "params": run.data.params,
    }


def restore(directory, run_id):
    """Restore locally retained weights only after validating their MLflow identity."""
    snapshot = inspect_run(directory, run_id)["model"]
    db_path = Path(directory) / "lab.sqlite3"
    with closing(sqlite3.connect(db_path)) as db:
        row = db.execute(
            "SELECT bias,weight FROM lab_model WHERE version=?", (snapshot["version"],)
        ).fetchone()
    if row != (snapshot["bias"], snapshot["weight"]):
        raise ValueError("La base de aprendizaje no conserva esta versión exacta")
    return OnlineModel(db_path).rollback(snapshot["version"])


def main():
    parser = argparse.ArgumentParser(description="Seguimiento MLflow privado en SQLite")
    parser.add_argument("--directory", default="data/mlflow")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--inspect")
    action.add_argument("--restore")
    args = parser.parse_args()
    if args.restore:
        result = restore(args.directory, args.restore)
    elif args.inspect:
        result = inspect_run(args.directory, args.inspect)
    else:
        result = track(args.directory)
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
