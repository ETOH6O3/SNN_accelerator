"""用重放的 theta + 磁盘权重，算 256..8192 所有共同检查点的静默张数（一次前向，不做协议评估）。"""
import importlib.util
import json
from pathlib import Path

import numpy as np
import torch
import h5py

ROOT = Path(__file__).resolve().parents[5]
SIM = ROOT / "srcs" / "sim" / "offline"
OUT = SIM / "output"
WORK = Path(__file__).resolve().parent.parent / "data"
N = P = 256


def load_mod(name):
    spec = importlib.util.spec_from_file_location(f"{name}_offline_train_sim",
                                                  SIM / f"{name}_offline_train_sim.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def w_from_txt(v, n):
    p = OUT / v / f"weights_ckpt_{n}.txt"
    words = np.array([int(s, 16) for s in p.read_text(encoding="utf-8").splitlines() if s.strip()],
                     dtype=np.uint16)
    w = (words & 0xFF).astype(np.int16)
    w = np.where(w > 127, w - 256, w).astype(np.int16)
    return w.reshape(N, P).T.copy()


mod = load_mod("v4")
pool = mod.build_eval_pool()


def has(v, n):
    return (OUT / v / f"weights_ckpt_{n}.txt").exists() and (WORK / f"{v}_theta_{n}.npy").exists()


common = sorted(n for n in range(256, 8193, 256) if has("v3", n) and has("v4", n))
print("common", len(common), flush=True)

for v in ("v3", "v4"):
    for n in common:
        out = WORK / f"silent_{v}_{n}.json"
        if out.exists():
            continue
        W = w_from_txt(v, n)
        theta = np.load(WORK / f"{v}_theta_{n}.npy").astype(np.float32)
        with h5py.File(mod.H5_TEST, "r") as ft:
            cnt, lbl = mod.infer_counts_by_index(ft, W, "test_spikes", pool, theta_np=theta)
        cnt = cnt.numpy(); lbl = lbl.numpy()
        silent = int((cnt.sum(1) == 0).sum())
        d = dict(ver=v, n=n, silent=silent, theta_mean=float(theta.mean()), theta_max=float(theta.max()))
        # recorded acc
        rec = ""
        t = (OUT / v / "train_report.md").read_text(encoding="utf-8")
        for line in t.splitlines():
            if line.startswith(f"| {n} |") and "%" in line:
                rec = line.split("|")[2].strip()
        d["recorded"] = rec
        out.write_text(json.dumps(d))
        print(f"{v} {n} silent {silent} rec {rec}", flush=True)

print("done", flush=True)
