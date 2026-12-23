"""Read-only, CPU-bounded chronological replay. Run from the isolated study-ml venv.

Keep the original frozen decision time, not just the bar time. Use an economic label
only for the exact market/bar pair, never infer an executable exit from a close.
No model, threshold or order is exported to the server.
"""
import os
if __name__ == "__main__":
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[name] = "1"

from contextlib import closing
from dataclasses import dataclass, asdict
from hashlib import sha256
from importlib.metadata import version, PackageNotFoundError
from math import isfinite, sqrt
from pathlib import Path
from statistics import fmean, stdev
import argparse
import json
import sqlite3
import time

SEED = 1503
FEATURES = ("ridge", "short", "disagreement", "abs_ridge", "fee", "history", "age",
            "gate", "mexc", "kraken")
PACKAGES = ("numpy", "river", "optuna", "xgboost", "lightgbm", "catboost", "torch",
            "stable_baselines3", "gymnasium", "finrl")
PROTOCOL = dict(kind="replay_15m_net_v1", freeze_before_entry=True,
                features=FEATURES, seed=SEED, threshold=.5, exclusive_trade=True,
                boundary_fractions=[.55,.70,.85], final_test="last 15 percent",
                tuning="6 TPE trials on first temporal validation only",
                filters="USD and USDT, same market and bar, 15m executable paired exits only",
                missing="excluded without imputation; selection bias possible",
                accounting="independent ten-unit native probes, reject overlapping trades within each arm",
                friction="observed simulated entry and exit amounts include spot fees and slippage; no FX",
                ratios="unannualized per executed trade; zero rate; zero denominator is unreported",
                no_policy_selection=True, no_realtime_execution=True,
                activation=False, authority=False, after_compute=None)


def encode(x):
    return json.dumps(x, sort_keys=True, separators=(",",":"), allow_nan=False)


@dataclass(frozen=True)
class Pair:
    currency: str
    market: str
    bar: int
    frozen: float
    entered: float
    exited: float
    spent: float
    pnl: float
    features: tuple

    @property
    def won(self):
        return int(self.pnl > 0)


def example(row, cutoff):
    symbol, bar, t, pred, raw, entered, target, currency, spent, exited, proceeds = row
    r = json.loads(raw)
    short = r.get("prediction_40_bars")
    if short is None or target+120>cutoff:
        return None
    if (currency not in ("USD", "USDT") or currency != r["quote_currency"]
        or r.get("authority") is not False or r["kind"] != "mature_label_ridge_research_v95"
        or r["observed_at"] != t or r["training_through"] != bar
        or not bar <= t <= entered < bar+300 or target != entered+900
        or not target <= exited <= min(target+120, cutoff)):
        return None
    spent, proceeds, fee = float(spent), float(proceeds), float(r["fee_fraction"])
    if not (0 < spent <= 10 and 0 < proceeds and 0 <= fee < .1):
        return None
    venue = symbol.split(":",1)[0]
    x = (pred*100, short*100, (pred-short)*100, abs(pred)*100, fee*100,
         r["training_samples"]/150, (t-bar)/300, *(int(venue==k) for k in FEATURES[-3:]))
    if not all(isfinite(v) for v in (*x, proceeds)):
        return None
    return Pair(currency, symbol, bar, t, entered, exited, spent, proceeds-spent, x)


def read(directory, cutoff, minutes=15):
    def uri(name):
        return (Path(directory)/name).resolve().as_uri()+"?mode=ro"
    with closing(sqlite3.connect(uri("native-horizons-v95.sqlite3"),uri=True,timeout=.5)) as db:
        db.execute("ATTACH DATABASE ? AS probes", (uri("hybrid-learning-v93.sqlite3"),))
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        metrics = {}
        # The pre-existing horizon estimates use closing prices, not trade labels.
        for h,n,k,mae,mse,direction,base_mae in db.execute("""
              SELECT horizon,count(*),count(y),avg(abs(predicted-y)),avg((predicted-y)*(predicted-y)),
                  avg(CASE WHEN y<>0 THEN predicted*y>0 END),avg(abs(y))
              FROM (SELECT horizon,predicted,CASE WHEN observed>=target AND observed<=? THEN realized END y
                    FROM forecasts WHERE frozen<=? AND frozen<target)
              GROUP BY horizon""",(cutoff,cutoff)):
            metrics[h//60] = dict(frozen=n, mature=k, coverage=k/n,
                mae_pp=100*mae if k else None, rmse_pp=100*sqrt(mse) if k else None,
                direction_accuracy_nonflat=direction,zero_mae_pp=100*base_mae if k else None)
        counts = {ccy: dict(tracked=n,priced=k) for ccy,n,k in db.execute("""
              SELECT currency,count(*),sum(exited<=? AND proceeds IS NOT NULL)
              FROM probes.timed_probes WHERE entered<=? AND horizon=? AND currency IN ('USD','USDT')
              GROUP BY currency""",(cutoff,cutoff,minutes))}
        query = """SELECT p.market,p.bar,f.frozen,f.predicted,f.receipt,p.entered,p.target,
                      p.currency,p.spent,p.exited,p.proceeds
              FROM probes.timed_probes p JOIN forecasts f ON (f.market,f.bar,f.horizon)=(p.market,p.bar,900)
              WHERE p.horizon=15 AND p.exited<=? AND p.proceeds IS NOT NULL AND f.frozen<=p.entered
              ORDER BY f.frozen,f.market,f.bar"""
        rows = [pair for row in db.execute(query,(cutoff,)) if (pair:=example(row,cutoff))]
    return rows,counts,metrics


def split(rows):
    if len(rows) < 300:
        raise ValueError("insufficient_pairs")
    cuts = [rows[int(len(rows)*f)].frozen for f in PROTOCOL["boundary_fractions"]]
    blocks = []
    for i,cut in enumerate(cuts):
        end = cuts[i+1] if i+1 < len(cuts) else float("inf")
        train = [r for r in rows if r.exited < cut]
        test = [r for r in rows if cut <= r.frozen < end]
        if not train or not test:
            raise ValueError("insufficient_folds")
        blocks.append((train,test))
    # Purge the tail of tuning/validation. Even a single late outcome must
    # not influence parameters used before that outcome became available.
    for i in range(len(blocks)-1):
        fit, valid = blocks[i]
        blocks[i] = (fit, [r for r in valid if r.exited < cuts[i+1]])
        if not blocks[i][1]:
            raise ValueError("empty_purged_fold")
    return blocks


def statistics(rows, probabilities=None, decisions=None):
    if probabilities is not None:
        if len(probabilities)!=len(rows) or any(not 0 <= x <= 1 for x in probabilities):
            raise ValueError("invalid_probabilities")
        decisions = [p>.5 for p in probabilities]
    if decisions is None or len(decisions)!=len(rows):
        raise ValueError("decisions")
    next_free = float("-inf")
    pnl, returns = [], []
    equity = peak = drawdown = 0.
    for r,long in zip(rows, decisions):
        if not long or r.frozen <= next_free:
            continue
        next_free = r.exited
        pnl.append(r.pnl)
        returns.append(r.pnl/r.spent)
        equity += r.pnl
        peak = max(peak,equity)
        drawdown = max(drawdown,peak-equity)
    gains, losses = sum(max(p,0) for p in pnl), -sum(min(p,0) for p in pnl)
    sd = stdev(returns) if len(returns)>1 else None
    downside = sqrt(fmean(min(v,0)**2 for v in returns)) if returns else None
    return dict(pairs=len(rows),positives=sum(r.won for r in rows),long_signals=sum(map(int,decisions)),
                trades=len(pnl),net=sum(pnl),expectancy=fmean(pnl) if pnl else None,
                gross_profit=gains,gross_loss=losses,profit_factor=gains/losses if losses else None,
                drawdown=drawdown, sharpe_per_trade=fmean(returns)/sd if sd else None,
                sortino_per_trade=fmean(returns)/downside if downside else None,
                brier=fmean((p-r.won)**2 for p,r in zip(probabilities,rows)) if probabilities else None,
                calibration_bias=fmean(probabilities)-fmean(r.won for r in rows) if probabilities else None)


def tune(train, valid):
    """The first holdout is used only to tune. No access to the last two blocks."""
    import optuna
    import xgboost as xgb
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    def objective(trial):
        grid = dict(n_estimators=trial.suggest_int("n_estimators",12,60),
                    max_depth=trial.suggest_int("max_depth",1,4),
                    learning_rate=trial.suggest_float("learning_rate",.02,.25,log=True))
        p = tree(xgb.XGBClassifier(n_jobs=1,random_state=SEED,**grid),train,valid)
        s = statistics(valid,p)
        # Proper scoring + risk-adjusted native net on disjoint probes.
        return s["brier"] + (.5*s["drawdown"]-s["net"])/(len(valid)*10)
    study = optuna.create_study(sampler=optuna.samplers.TPESampler(seed=SEED,n_startup_trials=3))
    study.optimize(objective,n_trials=6)
    return study.best_params


def arrays(rows):
    import numpy as np
    return np.asarray([r.features for r in rows],dtype=np.float32), np.asarray([r.won for r in rows])


def tree(model, train, test):
    x,y = arrays(train)
    if len(set(y))<2:
        raise ValueError("single_class")
    model.fit(x,y)
    return model.predict_proba(arrays(test)[0])[:,1].tolist()


def river(train, test, log):
    from river import drift, linear_model, optim
    detector = drift.ADWIN(delta=.002)
    def create():
        return linear_model.LogisticRegression(optimizer=optim.SGD(.025))
    model = create()
    resets = 0
    def features(r):
        return {name:min(5.,max(-5.,value)) for name,value in zip(FEATURES,r.features)}
    for r in sorted(train,key=lambda v:v.exited):
        row = features(r)
        delta = model.predict_proba_one(row)[True]-r.won
        detector.update(delta**2)
        if detector.drift_detected:
            resets+=1
            model = create()
        model.learn_one(row,bool(r.won))
    log["drift_resets"] = resets
    return [model.predict_proba_one(features(r))[True] for r in test]


def lightgbm(train, test):
    import lightgbm as lgb
    x,y = arrays(train)
    model = lgb.train(dict(objective="binary",num_threads=1,learning_rate=.08,
                     num_leaves=7,verbosity=-1,seed=SEED,force_col_wise=True),
                     lgb.Dataset(x,label=y),num_boost_round=36)
    return model.predict(arrays(test)[0],num_threads=1).tolist()


def torch_mlp(train,test):
    import torch
    torch.manual_seed(SEED)
    torch.set_num_threads(1)
    x,y = map(torch.as_tensor, arrays(train))
    center, scale = x.mean(dim=0),x.std(dim=0).clamp(min=.01)
    model = torch.nn.Sequential(torch.nn.Linear(x.shape[1],16),torch.nn.Tanh(),torch.nn.Linear(16,1))
    optimizer = torch.optim.Adam(model.parameters(),lr=.03)
    for _ in range(36):
        optimizer.zero_grad()
        logits = model(((x-center)/scale).clamp(-6,6)).flatten()
        torch.nn.functional.binary_cross_entropy_with_logits(logits,y.float()).backward()
        optimizer.step()
    with torch.no_grad():
        tx = torch.as_tensor(arrays(test)[0])
        return model(((tx-center)/scale).clamp(-6,6)).flatten().sigmoid().tolist()


def ppo(train,test):
    """Isolated contextual bandit. State carries no symbol ID or target label."""
    import gymnasium as gym
    import numpy as np
    import torch
    from stable_baselines3 import PPO
    torch.set_num_threads(1)
    x,_ = arrays(train)
    def transform(batch):
        return ((batch-x.mean(axis=0))/x.std(axis=0).clip(.01)).clip(-6,6)
    states = transform(x)
    class Bandit(gym.Env):
        action_space = gym.spaces.Discrete(2)
        observation_space = gym.spaces.Box(-6.,6.,shape=(len(FEATURES),),dtype=np.float32)
        def reset(self,*,seed=None,options=None):
            super().reset(seed=seed)
            self.i = self.np_random.integers(len(train))
            return states[self.i],{}
        def step(self,action):
            r = train[self.i]
            reward = 100*r.pnl/r.spent if action else 0.
            return np.zeros(len(FEATURES),dtype=np.float32),reward,True,False,{}
    env = Bandit()
    try:
        agent = PPO("MlpPolicy",env,seed=SEED,n_steps=64,batch_size=64,n_epochs=3,gamma=0.,
                    policy_kwargs=dict(net_arch=[16]),device="cpu",verbose=0)
        agent.learn(total_timesteps=1024)
        return agent.predict(transform(arrays(test)[0]),deterministic=True)[0].tolist()
    finally:
        env.close()

def compare(train,test,params,extended):
    import xgboost as xgb
    from catboost import CatBoostClassifier
    alarms = {}
    candidates = {
        "empirical": lambda:[(1+sum(r.won for r in train))/(2+len(train))]*len(test),
        "river": lambda:river(train,test,alarms),
        "xgb_tpe": lambda:tree(xgb.XGBClassifier(n_jobs=1,random_state=SEED,**params),train,test),
        "lightgbm": lambda:lightgbm(train,test),
        "catboost": lambda:tree(CatBoostClassifier(iterations=36,depth=3,logging_level="Silent",
                     allow_writing_files=False,thread_count=1,random_seed=SEED),train,test),
    }
    if extended:
        candidates["torch_mlp"] = lambda:torch_mlp(train,test)
    results = {
        "cash":statistics(test,decisions=[False]*len(test)),
        "always_long":statistics(test,decisions=[True]*len(test)),
        "ridge_fee_filter":statistics(test,decisions=[r.features[0]>2*r.features[4]+.1 for r in test]),
    }
    vectors = {}
    def timed(f):
        t = time.perf_counter()
        output = f()
        return output,time.perf_counter()-t
    for name, fn in candidates.items():
        p,elapsed = timed(fn)
        results[name] = dict(statistics(test,p),fit_and_predict_s=elapsed)
        if name in ("xgb_tpe","lightgbm","river","catboost"):
            vectors[name] = p
    results["ensemble"] = statistics(test,[fmean(row) for row in zip(*vectors.values())])
    if extended:
        policy,elapsed = timed(lambda:ppo(train,test))
        results["ppo"] = dict(statistics(test,decisions=policy),fit_and_predict_s=elapsed)
    return dict(train=len(train),train_last_exit=max(r.exited for r in train),test=len(test),
                test_first_freeze=test[0].frozen,test_last_freeze=test[-1].frozen,models=results,**alarms)


def tournament(directory,cutoff,extended=True):
    started = time.time()
    rows,coverage,horizons = read(directory,cutoff)
    packages = {}
    for package in PACKAGES:
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = None
    report = dict(protocol=PROTOCOL,as_of=cutoff,coverage=coverage,horizons=horizons,
                  code=sha256(Path(__file__).read_bytes()).hexdigest(),started=started,
                  package_versions=packages,extended=extended,by_currency={})
    for currency in ("USD","USDT"):
        data = [r for r in rows if r.currency==currency]
        identity = sha256(encode([asdict(r) for r in data]).encode()).hexdigest()
        try:
            tuning, validation, final = split(data)
            params = tune(*tuning)
            report["by_currency"][currency] = dict(paired=len(data),input_sha256=identity,
                tuning=dict(n_train=len(tuning[0]),n_valid=len(tuning[1]),best_params=params,
                            last_exit=max(r.exited for r in tuning[1])),
                validation=compare(*validation,params,extended),final=compare(*final,params,extended))
        except ValueError as exc:
            report["by_currency"][currency] = dict(paired=len(data),input_sha256=identity,
                                                     skipped=str(exc)[:80])
    report["elapsed_s"] = time.time()-started
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory",type=Path,default=Path("data/qunbit-v02"))
    parser.add_argument("--cutoff",type=float)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--no-rl",action="store_true",help="Skip PPO and Torch")
    a = parser.parse_args()
    result = tournament(a.directory,min(a.cutoff or time.time(),time.time()),not a.no_rl)
    # Avoid clobbering any historical result.
    with a.output.open("x",encoding="utf-8") as handle:
        json.dump(result,handle,indent=2,allow_nan=False)
    print("Finished read-only shadow benchmark",round(result["elapsed_s"],2))

