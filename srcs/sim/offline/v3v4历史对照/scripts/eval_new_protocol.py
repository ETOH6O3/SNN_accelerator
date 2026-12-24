"""用新评分协议（三份互不重叠的样本编号）重评 v3/v4 检查点。
  - 权重更新图: 前 16896 个类别循环样本（已用于训练）
  - 定类图: v3v4历史对照/data/proto_assign.npy (256, 未用于训练)
  - 验证图: v3v4历史对照/data/proto_val.npy (2048, 未用于训练)
theta 用重放得到的，逐检查点冻结。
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
assign = np.load(WORK / "proto_assign.npy")
val = np.load(WORK / "proto_val.npy")

with h5py.File(mod.H5_TRAIN, "r") as f:
    for name, idx in (("assign", assign), ("val", val)):
        pass

pts = [256, 512, 2048, 3072, 5120, 6144, 7680, 8192]

for v in ("v3", "v4"):
    for n in pts:
        out = WORK / f"newproto_{v}_{n}.json"
        if out.exists():
            print("have", out.name); continue
        tp = WORK / f"{v}_theta_{n}.npy"
        wp = OUT / v / f"weights_ckpt_{n}.txt"
        if not (tp.exists() and wp.exists()):
            print("skip", v, n); continue
        W = w_from_txt(v, n)
        theta = np.load(tp).astype(np.float32)

        with h5py.File(mod.H5_TRAIN, "r") as f:
            cnt_a, lbl_a = mod.infer_counts_by_index(f, W, "train_spikes", assign, theta_np=theta)
        neuron_class, _ = mod.assign_neuron_classes(cnt_a, lbl_a)
        per_class = np.bincount(neuron_class, minlength=10)

        with h5py.File(mod.H5_TRAIN, "r") as f:
            cnt_v, lbl_v = mod.infer_counts_by_index(f, W, "train_spikes", val, theta_np=theta)
        pred = mod.predict(torch.from_numpy(cnt_v.numpy()), neuron_class).numpy()
        lbl = lbl_v.numpy()
        silent = cnt_v.numpy().sum(1) == 0
        acc = float((pred == lbl).mean())
        acc_sw = float(((pred == lbl) & ~silent).sum() / len(lbl))
        rec = dict(ver=v, n=n, acc=acc, acc_sw=acc_sw,
                   silent=int(silent.sum()), per_class=per_class.tolist(),
                   empty=int((per_class == 0).sum()))
        out.write_text(json.dumps(rec))
        print(v, n, "acc %.2f acc_sw %.2f silent %d empty %d" %
              (acc * 100, acc_sw * 100, silent.sum(), (per_class == 0).sum()), flush=True)
