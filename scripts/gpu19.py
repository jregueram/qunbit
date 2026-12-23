"""Offline XGBoost benchmark on verified paired data. No order path."""
import json, time, argparse
from pathlib import Path
import numpy as np
import xgboost as xgb
from engines.inference.role_cuda import telemetry
from engines.inference.resource_manager import compute_slot


def run(path):
    data = json.loads(Path(path).read_text())
    result = {}
    for c in ("USD", "USDT"):
        pairs = [r for r in data if r["currency"] == c and r["net"] is not None]
        x = np.array([[r[k] for k in ("spread","cover","jump","momentum","cost","pred","guard")]
                      for r in pairs],dtype=np.float32)
        net = np.array([r["net"] for r in pairs])
        train = np.array([r["day"] == 20 for r in pairs])
        y = net > 0
        baseline = y[train].mean()
        out = result[c] = dict(training=int(train.sum()),evaluation=int((~train).sum()),
                 control_brier=float(((y[~train]-baseline)**2).mean()))
        for device in ("cpu","cuda"):
            if device == "cuda":
                hw = telemetry()
                if (hw.get("temp_c",99) >= 74 or hw.get("free_vram_mib",0)<4000
                        or (hw.get("gpu_pct") or 0)>50):
                    out["cuda"]="busy"
                    continue
            t = time.perf_counter()
            model=xgb.XGBClassifier(n_estimators=48,max_depth=3,learning_rate=.08,
                 tree_method="hist",device=device,random_state=1901,n_jobs=6)
            model.fit(x[train],y[train])
            actual=json.loads(model.get_booster().save_config())["learner"]["generic_param"]["device"]
            prob=model.predict_proba(x[~train])[:,1]
            selected=prob>.5
            out[device]=dict(device=actual,seconds=time.perf_counter()-t,
               brier=float(((y[~train]-prob)**2).mean()),selected=int(selected.sum()),
               ticket_net_before_fx=float(net[~train][selected].sum()),gpu=telemetry())
    return result


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("path")
    p.add_argument("out")
    args=p.parse_args()
    with compute_slot(timeout=45):
        result=run(args.path)
    Path(args.out).write_text(json.dumps(result,indent=2))
    print(result)
