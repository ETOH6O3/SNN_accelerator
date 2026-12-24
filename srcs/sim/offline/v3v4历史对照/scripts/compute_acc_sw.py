"""按老师口径重算准确率：静默张（整张无神经元发放）记为「未识别」，留在分母里。
同时给出「静默张里真标签=0」的个数（现行 argmax 会把它当成预测 0，可能白捡分）。
选定检查点；输出 v3v4历史对照/data/acc_sw_{ver}_{n}.json
"""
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
    spec = importlib.util.spec_from_file_location(f"{name}_offline_train_sim", SIM / f"{name}_offline_train_sim.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def w_from_txt(v, n):
    p = OUT / v / f"weights_ckpt_{n}.txt"
    words = np.array([int(s, 16) for s in p.read_text(encoding="utf-8").splitlines() if s.strip()], dtype=np.uint16)
    w = (words & 0xFF).astype(np.int16)
    w = np.where(w > 127, w - 256, w).astype(np.int16)
    return w.reshape(N, P).T.copy()


mod = load_mod("v4")
pool = mod.build_eval_pool()
pts = [256, 512, 2048, 3072, 5120, 6144, 7680, 8192]

for v in ("v3", "v4"):
    for n in pts:
        out = WORK / f"acc_sw_{v}_{n}.json"
        if out.exists():
            print("have", out.name); continue
        W = w_from_txt(v, n)
        theta = np.load(WORK / f"{v}_theta_{n}.npy").astype(np.float32)
        with h5py.File(mod.H5_TEST, "r") as ft:
            cnt, lbl = mod.infer_counts_by_index(ft, W, "test_spikes", pool, theta_np=theta)
        cnt_np = cnt.numpy(); lbl_np = lbl.numpy()
        silent = cnt_np.sum(1) == 0
        acc, *_ = mod.protocol_evaluate(W, pool, theta_np=theta)
        # recompute predictions with protocol
        assign = mod.build_eval_assign(pool)
        with h5py.File(mod.H5_TEST, "r") as ft:
            c2, l2 = mod.infer_counts_by_index(ft, W, "test_spikes", assign, theta_np=theta)
        neuron_class, _ = mod.assign_neuron_classes(c2, l2)
        pred = mod.predict(torch.from_numpy(cnt_np), neuron_class).numpy()
        correct_old = int((pred == lbl_np).sum())
        sw_correct = int(((pred == lbl_np) & ~silent).sum())
        rec = dict(ver=v, n=n, acc=float(acc), correct_old=correct_old,
                   silent=int(silent.sum()), acc_sw=sw_correct / len(lbl_np),
                   silent_label0=int((silent & (lbl_np == 0)).sum()))
        out.write_text(json.dumps(rec))
        print(v, n, rec, flush=True)
