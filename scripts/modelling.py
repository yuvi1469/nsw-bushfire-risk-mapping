"""Shared settings and helpers for the model-training stage (execution protocol)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score

from grid import OUTPUTS, PROCESSED, ROOT

SEED = 20261117
FEATURES = [
    "max_temp_prev", "min_temp_prev", "rain_prev", "rain_7d", "rain_30d", "dry_days", "vp_prev", "vpd_prev",
    "wind_prev",
    "pv", "npv", "bare_soil", "total_cover",
    "elevation", "slope_mean", "slope_p90", "aspect_sin", "aspect_cos",
]
TARGET = "burned"
SAMPLE = PROCESSED / "sample" / "sample_1000000.parquet"
MODEL_DATA = PROCESSED / "model"
VALIDATION_SUBSET = MODEL_DATA / "validation_2000000.parquet"
VALIDATION_ROWS = 2_000_000
MODELS_OUT = OUTPUTS / "models"


def load_training(rows=None, seed=SEED):
    """The training sample, or a seeded random subset of it (used by the pilot)."""
    sample = pd.read_parquet(SAMPLE, columns=["cell_id", "date", TARGET, *FEATURES])
    if rows and rows < len(sample):
        pick = np.sort(np.random.default_rng([seed, rows]).choice(len(sample), rows, replace=False))
        sample = sample.iloc[pick].reset_index(drop=True)
    return sample


def validation_subset():
    """A fixed random 2,000,000 rows of the validation partition (real fire rate), built once and cached."""
    if VALIDATION_SUBSET.exists():
        return pd.read_parquet(VALIDATION_SUBSET)
    period = json.loads((ROOT / "splits" / "periods.json").read_text())["validation"]
    start, end = pd.Timestamp(period["start"]), pd.Timestamp(period["end"])
    cells = pd.read_csv(ROOT / "splits" / "cells.csv", usecols=["cell_id", "spatial_holdout"])
    keep_cells = cells.loc[cells["spatial_holdout"] == 0, "cell_id"].to_numpy()
    columns = ["cell_id", "date", "block_id", TARGET, "burned_fraction", "burn_type", *FEATURES]
    years = range(start.year, end.year + 1)

    def rows_of(year, cols):
        frame = pd.read_parquet(PROCESSED / "pixel_day" / str(year) / "part-0.parquet", columns=cols)
        return frame[(frame["date"] >= start) & (frame["date"] <= end) & frame["cell_id"].isin(keep_cells)].reset_index(drop=True)

    # First pass counts rows per year (two columns only, to save memory); the second loads one year at a time.
    sizes = {year: len(rows_of(year, ["cell_id", "date"])) for year in years}
    total = sum(sizes.values())
    # Largest-remainder allocation of the 2,000,000 rows across years, in proportion to their size.
    exact = {y: VALIDATION_ROWS * n / total for y, n in sizes.items()}
    alloc = {y: int(np.floor(v)) for y, v in exact.items()}
    for y in sorted(exact, key=lambda y: exact[y] - alloc[y], reverse=True)[: VALIDATION_ROWS - sum(alloc.values())]:
        alloc[y] += 1
    chosen = []
    for year in years:
        frame = rows_of(year, columns)
        pick = np.sort(np.random.default_rng([SEED, year]).choice(len(frame), alloc[year], replace=False))
        chosen.append(frame.iloc[pick])
    subset = pd.concat(chosen, ignore_index=True)
    MODEL_DATA.mkdir(parents=True, exist_ok=True)
    subset.to_parquet(VALIDATION_SUBSET, compression="zstd", index=False)
    meta = {"rows": len(subset), "population_rows": total, "rows_by_year": alloc, "population_by_year": sizes,
            "fire_rows": int(subset[TARGET].sum()), "fire_rate": float(subset[TARGET].mean()),
            "population_fire_rate_note": "validation partition: 236,115 of 27,828,643 rows burned (0.848%)", "seed": SEED}
    (MODEL_DATA / "validation_2000000.json").write_text(json.dumps(meta, indent=2))
    return subset


class Standardiser:
    """Mean 0, SD 1 using statistics from the training rows only."""

    def __init__(self, frame):
        values = frame[FEATURES].to_numpy(np.float64)
        self.mean = values.mean(axis=0)
        self.sd = values.std(axis=0)
        self.sd[self.sd == 0] = 1.0

    def __call__(self, frame):
        return ((frame[FEATURES].to_numpy(np.float64) - self.mean) / self.sd).astype(np.float32)

    def as_dict(self):
        return {"features": FEATURES, "mean": self.mean.tolist(), "sd": self.sd.tolist()}


def evaluate(y, score, seed=SEED):
    """Ranking measures on raw scores; probability measures after Platt scaling, cross-fitted over two halves."""
    y = np.asarray(y).astype(int)
    score = np.asarray(score, dtype=np.float64)
    order = np.random.default_rng(seed).permutation(len(y))
    halves = np.array_split(order, 2)
    prob = np.empty(len(y))
    for fit, apply in ((halves[0], halves[1]), (halves[1], halves[0])):
        platt = LogisticRegression(alpha=1e-6, max_iter=1000).fit(score[fit, None], y[fit])
        prob[apply] = platt.predict_proba(score[apply, None])[:, 1]
    top = np.argsort(-score)[: int(round(0.05 * len(y)))]
    return {
        "rows": int(len(y)), "fire_rows": int(y.sum()), "fire_rate": float(y.mean()),
        "pr_auc": float(average_precision_score(y, score)),
        "roc_auc": float(roc_auc_score(y, score)),
        "brier_calibrated": float(brier_score_loss(y, prob)),
        "brier_no_skill": float(y.mean() * (1 - y.mean())),
        "log_loss_calibrated": float(log_loss(y, prob)),
        "top5pct_recall": float(y[top].sum() / y.sum()),
        "top5pct_precision": float(y[top].mean()),
    }
