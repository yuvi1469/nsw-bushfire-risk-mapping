"""Baseline models on the same inputs and rows as the autoencoder (execution protocol).

Usage:
  python scripts/20_train_baselines.py --tag pilot --rows 100000 --models lr   (pilot)
  python scripts/20_train_baselines.py --tag main --models lr rf hgb
"""
import argparse
import json
import pickle
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression

from modelling import MODELS_OUT, SEED, TARGET, Standardiser, evaluate, load_training, validation_subset


def make(name):
    if name == "lr":
        return LogisticRegression(alpha=1.0, solver="lbfgs", max_iter=1000)  # alpha = 1/C; same as C = 1.0
    if name == "rf":
        return RandomForestClassifier(n_estimators=500, min_samples_leaf=50, max_features="sqrt", n_jobs=8, random_state=SEED)
    if name == "hgb":
        return HistGradientBoostingClassifier(learning_rate=0.05, max_leaf_nodes=63, max_iter=1000,
                                              early_stopping=True, n_iter_no_change=20, random_state=SEED)
    raise ValueError(name)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", required=True)
    parser.add_argument("--rows", type=int, default=None)
    parser.add_argument("--models", nargs="+", default=["lr"])
    args = parser.parse_args()
    out_dir = MODELS_OUT / args.tag
    out_dir.mkdir(parents=True, exist_ok=True)
    val = validation_subset()
    train = load_training(args.rows)
    scaler = Standardiser(train)
    x, y, vx = scaler(train), train[TARGET].to_numpy(), scaler(val)
    for name in args.models:
        t0 = time.time()
        model = make(name).fit(x, y)
        fit_minutes = round((time.time() - t0) / 60, 2)
        record = {"model": name, "params": model.get_params(), "rows": len(train), "fire_rows": int(y.sum()),
                  "fit_minutes": fit_minutes, "validation_subset": evaluate(val[TARGET].to_numpy(), model.predict_proba(vx)[:, 1])}
        if name == "lr":
            record["coefficients"] = dict(zip(scaler.as_dict()["features"], np.round(model.coef_[0], 4).tolist()))
        with open(out_dir / f"{name}.pkl", "wb") as f:
            pickle.dump({"model": model, "scaler": scaler.as_dict()}, f)
        (out_dir / f"{name}.json").write_text(json.dumps(record, indent=2, default=str))
        print(json.dumps({k: record[k] for k in ("model", "rows", "fit_minutes", "validation_subset")}, indent=2), flush=True)


if __name__ == "__main__":
    main()
