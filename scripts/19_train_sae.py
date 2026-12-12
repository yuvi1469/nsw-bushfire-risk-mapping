"""Stacked denoising autoencoder (18-32-16-8) with a classification layer, as set in the execution protocol.

Usage:
  python scripts/19_train_sae.py --tag pilot --rows 100000 --seeds 20261117   (pilot)
  python scripts/19_train_sae.py --tag main --seeds 20261117 20261118 20261119 20261120 20261121
  add --no-pretrain for the ablation (same network, random start)
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import torch
from torch import nn

from modelling import FEATURES, MODELS_OUT, SEED, TARGET, Standardiser, evaluate, load_training, validation_subset

LAYERS = [len(FEATURES), 32, 16, 8]
NOISE_SD = 0.1
BATCH = 1024
PRE_LR, PRE_EPOCHS, PRE_PATIENCE = 1e-3, 50, 5
FT_LR, FT_EPOCHS, FT_PATIENCE = 1e-4, 100, 10
DROPOUT, WEIGHT_DECAY = 0.2, 1e-5
HOLDOUT_SHARE = 0.10
SCORE_BATCH = 65536


def batches(n, generator):
    order = torch.randperm(n, generator=generator)
    for i in range(0, n, BATCH):
        yield order[i:i + BATCH]


def pretrain_layer(h_train, h_hold, n_in, n_out, generator, log):
    encoder, decoder = nn.Linear(n_in, n_out), nn.Linear(n_out, n_in)
    params = list(encoder.parameters()) + list(decoder.parameters())
    optimiser = torch.optim.Adam(params, lr=PRE_LR)
    loss_fn = nn.MSELoss()
    best, best_state, waited, history = np.inf, None, 0, []
    for epoch in range(1, PRE_EPOCHS + 1):
        total = 0.0
        for idx in batches(len(h_train), generator):
            x = h_train[idx]
            noisy = x + NOISE_SD * torch.randn(x.shape, generator=generator)
            loss = loss_fn(decoder(torch.relu(encoder(noisy))), x)
            optimiser.zero_grad()
            loss.backward()
            optimiser.step()
            total += loss.item() * len(idx)
        with torch.no_grad():
            hold = loss_fn(decoder(torch.relu(encoder(h_hold))), h_hold).item()
        history.append({"epoch": epoch, "train_mse": total / len(h_train), "holdout_mse": hold})
        log(f"  layer {n_in}->{n_out} epoch {epoch}: train {total / len(h_train):.4f}, holdout {hold:.4f}")
        if hold < best - 1e-6:
            best, waited = hold, 0
            best_state = {k: v.clone() for k, v in encoder.state_dict().items()}
        else:
            waited += 1
            if waited >= PRE_PATIENCE:
                break
    encoder.load_state_dict(best_state)
    return encoder, {"layer": f"{n_in}-{n_out}-{n_in}", "best_holdout_mse": best, "epochs_run": len(history), "history": history}


def build_classifier(encoders=None):
    blocks = []
    for i, (n_in, n_out) in enumerate(zip(LAYERS[:-1], LAYERS[1:])):
        linear = nn.Linear(n_in, n_out)
        if encoders is not None:
            linear.load_state_dict(encoders[i].state_dict())
        blocks += [linear, nn.ReLU(), nn.Dropout(DROPOUT)]
    return nn.Sequential(*blocks, nn.Linear(LAYERS[-1], 1))


def score(model, x):
    model.eval()
    with torch.no_grad():
        return torch.cat([model(x[i:i + SCORE_BATCH]).squeeze(1) for i in range(0, len(x), SCORE_BATCH)]).numpy()


def run(seed, rows, pretrain, out_dir, val_x, val_y, log):
    torch.manual_seed(seed)
    generator = torch.Generator().manual_seed(seed)
    started = time.time()
    train = load_training(rows)
    scaler = Standardiser(train)
    x = torch.from_numpy(scaler(train))
    y = torch.from_numpy(train[TARGET].to_numpy(np.float32))
    vx = torch.from_numpy(scaler(val_x))
    record = {"seed": seed, "rows": len(train), "fire_rows": int(train[TARGET].sum()), "pretrain": pretrain,
              "settings": {"layers": LAYERS, "noise_sd": NOISE_SD, "batch": BATCH, "pretrain_lr": PRE_LR,
                           "pretrain_max_epochs": PRE_EPOCHS, "pretrain_patience": PRE_PATIENCE,
                           "finetune_lr": FT_LR, "finetune_max_epochs": FT_EPOCHS, "finetune_patience": FT_PATIENCE,
                           "dropout": DROPOUT, "weight_decay": WEIGHT_DECAY, "holdout_share": HOLDOUT_SHARE},
              "threads": torch.get_num_threads()}

    encoders = None
    if pretrain:
        t0 = time.time()
        order = torch.randperm(len(x), generator=generator)
        n_hold = int(round(HOLDOUT_SHARE * len(x)))
        h_hold, h_train = x[order[:n_hold]], x[order[n_hold:]]
        encoders, layer_logs = [], []
        for n_in, n_out in zip(LAYERS[:-1], LAYERS[1:]):
            encoder, info = pretrain_layer(h_train, h_hold, n_in, n_out, generator, log)
            encoders.append(encoder)
            layer_logs.append(info)
            with torch.no_grad():
                h_train, h_hold = torch.relu(encoder(h_train)), torch.relu(encoder(h_hold))
        record["pretraining"] = {"minutes": round((time.time() - t0) / 60, 2), "layers": layer_logs}

    t0 = time.time()
    model = build_classifier(encoders)
    optimiser = torch.optim.Adam(model.parameters(), lr=FT_LR, weight_decay=WEIGHT_DECAY)
    loss_fn = nn.BCEWithLogitsLoss()
    best, best_state, waited, history = -1.0, None, 0, []
    for epoch in range(1, FT_EPOCHS + 1):
        model.train()
        total = 0.0
        for idx in batches(len(x), generator):
            loss = loss_fn(model(x[idx]).squeeze(1), y[idx])
            optimiser.zero_grad()
            loss.backward()
            optimiser.step()
            total += loss.item() * len(idx)
        from sklearn.metrics import average_precision_score
        val_ap = float(average_precision_score(val_y, score(model, vx)))
        history.append({"epoch": epoch, "train_bce": total / len(x), "validation_pr_auc": val_ap})
        log(f"  fine-tune epoch {epoch}: train BCE {total / len(x):.4f}, validation PR AUC {val_ap:.4f}")
        if val_ap > best + 1e-5:
            best, waited = val_ap, 0
            best_state = {k: v.clone() for k, v in model.state_dict().items()}
        else:
            waited += 1
            if waited >= FT_PATIENCE:
                break
    model.load_state_dict(best_state)
    record["finetuning"] = {"minutes": round((time.time() - t0) / 60, 2), "epochs_run": len(history),
                            "best_epoch": int(np.argmax([h["validation_pr_auc"] for h in history]) + 1), "history": history}
    record["validation_subset"] = evaluate(val_y, score(model, vx))
    record["minutes_total"] = round((time.time() - started) / 60, 2)
    name = f"sae{'' if pretrain else '_nopretrain'}_seed{seed}"
    torch.save({"state_dict": model.state_dict(), "scaler": scaler.as_dict(), "layers": LAYERS}, out_dir / f"{name}.pt")
    (out_dir / f"{name}.json").write_text(json.dumps(record, indent=2))
    return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", required=True)
    parser.add_argument("--rows", type=int, default=None)
    parser.add_argument("--seeds", type=int, nargs="+", default=[SEED])
    parser.add_argument("--no-pretrain", action="store_true")
    args = parser.parse_args()
    torch.set_num_threads(os.cpu_count() or 4)
    out_dir = MODELS_OUT / args.tag
    out_dir.mkdir(parents=True, exist_ok=True)
    log = lambda msg: print(msg, flush=True)
    val = validation_subset()
    log(f"validation subset: {len(val):,} rows, {int(val[TARGET].sum()):,} fire")
    for seed in args.seeds:
        log(f"seed {seed}: {'pretrain + fine-tune' if not args.no_pretrain else 'no pretraining'}")
        record = run(seed, args.rows, not args.no_pretrain, out_dir, val, val[TARGET].to_numpy(), log)
        log(json.dumps({k: record[k] for k in ("seed", "rows", "minutes_total", "validation_subset")}, indent=2))


if __name__ == "__main__":
    main()
