"""Preserve dated local cases, generate nine offline centre packages and verify their checksums."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile

from engines.quantum.expansion_europe import ROUTES
from engines.quantum.expansion_europe_centre import canonical, centre_package, sha, verify_package
from engines.quantum.expansion_europe_study import save_once, study
from engines.quantum.strategic import SYMBOL


def freeze_weekly(database, cutoff):
    with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        row = db.execute("""SELECT input_hash,week_end,known_at,recorded_at,specs FROM strategic_proposals
            WHERE week_end<=? AND known_at<=? AND recorded_at<=?
            ORDER BY week_end DESC,recorded_at DESC,input_hash LIMIT 1""",(cutoff,cutoff,cutoff)).fetchone()
    if row is None:
        raise ValueError("No existe una propuesta semanal registrada antes del corte")
    spec = json.loads(row[4])[SYMBOL]
    return dict(input_hash=row[0],week_end=row[1],known_at=row[2],recorded_at=row[3],
                spec={k:spec[k] for k in ("energies","beta","gamma","probabilities")})


def build(snapshot, split, weekly, output):
    result = study(snapshot, split)
    fit = result["fit"]
    if not fit["geometry"]["exact"]:
        raise ValueError("La geometría del estudio no preserva el grafo de pérdidas")
    if not weekly["week_end"]<=weekly["known_at"]<=weekly["recorded_at"]<=snapshot["through"]:
        raise ValueError("Propuesta semanal posterior a la instantánea")
    geometry = fit["geometry"]
    cases = {"selection.json":{"bqm":fit["bqm"]},
             "graph.json":{"graph":dict(labels=[f"s{i}" for i in range(len(result["rules"]))],
                    edges=geometry["original_edges"],positions_um=geometry["positions_um"],
                    interaction_radius_um=geometry["radius_um"])},
             "weekly.json":{"spec":weekly["spec"]}}
    files = {name:canonical(value) for name,value in cases.items()}
    files["weekly-source.json"] = canonical(weekly)
    docs = Path(__file__).resolve().parents[2] / "docs"
    for name in ("EXPANSION_QPU_EUROPA.md","ESTUDIO_QPU_REGLAS_CHF.md"):
        files[name] = (docs/name).read_text(encoding="utf-8-sig").encode("utf-8")
    records = []
    for route in sorted(ROUTES,key=lambda k:ROUTES[k]["priority"]):
        name = {"qgreen-bsc":"selection.json","ruby-pasqal":"graph.json"}.get(route,"weekly.json")
        package = centre_package(route,cases[name])
        prepared = verify_package(package)
        records.append(dict(route=route,case=name,case_sha256=sha(files[name]),package=route+".zip",
                            format=prepared["format"],hardware_executed=prepared["hardware_executed"]))
        files[route+".zip"] = package
    manifest = dict(version=1,action="local-offline-export",hardware_executed=False,
                    source={"market_snapshot_sha256":result["input_sha256"],"training_split":split,
                            "cutoff":snapshot["through"],"weekly_proposal_input_hash":weekly["input_hash"]},
                    packages=records,files_sha256={k:sha(v) for k,v in files.items()})
    files["manifest.json"] = canonical(manifest)
    output = Path(output)
    output.parent.mkdir(parents=True,exist_ok=True)
    if output.exists():
        if (not output.is_dir() or {p.name for p in output.iterdir()}!=set(files)
                or any((output/k).read_bytes()!=v for k,v in files.items())):
            raise FileExistsError("Ya existe un lote distinto en este directorio")
        return manifest
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp)/"bundle"
        stage.mkdir()
        for name,raw in files.items():
            (stage/name).write_bytes(raw)
        stage.rename(output)
    return manifest


def main():
    parser=argparse.ArgumentParser(description="Congelar y exportar casos privados de investigación sin contactar centros")
    cmds=parser.add_subparsers(dest="cmd",required=True)
    c=cmds.add_parser("freeze-weekly")
    c.add_argument("database",type=Path)
    c.add_argument("output",type=Path)
    c.add_argument("--through",required=True,type=int)
    c=cmds.add_parser("bundle")
    c.add_argument("snapshot",type=Path)
    c.add_argument("weekly",type=Path)
    c.add_argument("output",type=Path)
    c.add_argument("--split",required=True,type=int)
    args=parser.parse_args()
    if args.cmd=="freeze-weekly":
        result=freeze_weekly(args.database,args.through)
        save_once(args.output,result)
        print(sha(canonical(result)))
    else:
        result=build(json.loads(args.snapshot.read_bytes()),args.split,json.loads(args.weekly.read_bytes()),args.output)
        print(json.dumps(dict(routes=len(result["packages"]),manifest_sha256=sha(canonical(result)),hardware_executed=False)))


if __name__=="__main__":
    main()
