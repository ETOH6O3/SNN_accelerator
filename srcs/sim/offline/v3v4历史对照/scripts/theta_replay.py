"""按原训练脚本确定性重放 v3/v4，补存每个检查点的 theta 向量 + 写回统计。

权重和 x_pre 从 weights_ckpt_N.txt 里恢复（高 4 位 x_pre、低 8 位权重），
theta 由重放得到并逐检查点存成 .npy。可断点续跑（发现已存的 theta 就从那里接着来）。

同时累计 STDP 事件统计（写回口径）:
  ltp           : x_pre > XTAR 的增强事件总数
  ltp_would     : 其中 w < W_MAX（「尚未到上界」）
  ltp_zero      : 其中 (x_pre-XTAR)*(W_MAX-w)>>SHIFT_LTP == 0（移位后变 0）
  ltd           : 减弱事件总数
  ltd_zero      : 其中移位后为 0 的次数
每个检查点把累计值写进 v3v4历史对照/data/{ver}_stats_{n}.json

用法: python v3v4历史对照/scripts/theta_replay.py --ver v4 --target 8192
输出: v3v4历史对照/data/{ver}_theta_{n}.npy, {ver}_stats_{n}.json
"""
import argparse
import importlib.util
import json
import time
from pathlib import Path

import numpy as np
import torch
import h5py

HERE = Path(__file__).resolve().parent
BASE = HERE.parent                       # v3v4历史对照
SIM = HERE.parents[1]                    # srcs/sim/offline
OUT = SIM / "output"
WORK = BASE / "data"
WORK.mkdir(exist_ok=True)

N = 256
P = 256


def load_mod(v):
    spec = importlib.util.spec_from_file_location(f"{v}_offline_train_sim", SIM / f"{v}_offline_train_sim.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def read_words(v, n):
    p = OUT / v / f"weights_ckpt_{n}.txt"
    if not p.exists():
        return None
    return np.array([int(s, 16) for s in p.read_text(encoding="utf-8").splitlines() if s.strip()],
                    dtype=np.uint16)


def restore_wx(v, n):
    words = read_words(v, n)
    w = (words & 0xFF).astype(np.int16)
    w = np.where(w > 127, w - 256, w).astype(np.int16)
    W = w.reshape(N, P).T.copy()
    xpre = (words >> 8).astype(np.int16).reshape(N, P).T.copy()
    return W, xpre


class Counter:
    ltp = 0
    ltp_would = 0
    ltp_zero = 0
    ltd = 0
    ltd_zero = 0

    @classmethod
    def reset(cls):
        cls.ltp = cls.ltp_would = cls.ltp_zero = cls.ltd = cls.ltd_zero = 0

    @classmethod
    def as_dict(cls):
        return dict(ltp=int(cls.ltp), ltp_would=int(cls.ltp_would), ltp_zero=int(cls.ltp_zero),
                    ltd=int(cls.ltd), ltd_zero=int(cls.ltd_zero))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ver", required=True)
    ap.add_argument("--target", type=int, default=8192)
    ap.add_argument("--save-every", type=int, default=256)
    args = ap.parse_args()
    v = args.ver
    mod = load_mod(v)
    dev = torch.device(mod.DEVICE)

    # ---- 统计钩子：包住 stdp_update_rows_（仅 v4）；v3 没有该函数，直接算不了，
    #      v3 用等价的加法更新口径单独统计（w 不变即丢更新，理论上不会丢）
    if hasattr(mod, "stdp_update_rows_"):
        orig_update = mod.stdp_update_rows_

        def wrapped(Wm, xpm, rows):
            Wr = Wm.index_select(0, rows).to(torch.int32)
            Xr = xpm.index_select(0, rows).to(torch.int32)
            b = Xr - mod.XTAR
            pos = b > 0
            bp, wp = b[pos], Wr[pos]
            dwp = (bp * (mod.W_MAX - wp)) >> mod.SHIFT_LTP
            would = wp < mod.W_MAX
            Counter.ltp += int(pos.sum())
            Counter.ltp_would += int(would.sum())
            Counter.ltp_zero += int((would & (dwp == 0)).sum())
            neg = b < 0
            bn, wn = b[neg], Wr[neg]
            dwn = (bn * (wn - mod.W_MIN)) >> mod.SHIFT_LTD
            Counter.ltd += int(neg.sum())
            Counter.ltd_zero += int((dwn == 0).sum())
            return orig_update(Wm, xpm, rows)

        mod.stdp_update_rows_ = wrapped
    else:
        # v3: dw = x_pre - XTAR，加法更新，无移位 → 事件统计按「dw == 0」算
        orig_run = mod.run

        # v3 没有独立更新函数，改用 monkeypatch run 里无法插入；改成包装 W 的原地操作不现实。
        # 简化：v3 没有移位，不存在「移位后变 0」；只记录 ltp/ltd 事件（在 run 外用 x_pre 估计不精确）。
        # 这里只做 theta 重放，不做事件统计。
        pass

    # 累计统计要跨断点续跑：读最后一个已存 stats
    last_stats = None
    start = 0
    for n in range(args.save_every, args.target + 1, args.save_every):
        if (WORK / f"{v}_theta_{n}.npy").exists():
            start = n
            sp = WORK / f"{v}_stats_{n}.json"
            if sp.exists():
                last_stats = json.loads(sp.read_text())
    if last_stats:
        for k in ("ltp", "ltp_would", "ltp_zero", "ltd", "ltd_zero"):
            setattr(Counter, k, last_stats.get(k, 0))

    with h5py.File(mod.H5_TRAIN, "r") as f:
        labels = f["train_labels"][:].astype(np.int64)
    order = mod.class_cycled_order(labels, args.target, mod.INIT_LABEL)

    if start:
        W_np, xpre_np = restore_wx(v, start)
        W = torch.from_numpy(W_np).to(dev).to(torch.int16)
        xpre = torch.from_numpy(xpre_np).to(dev).to(torch.int16)
        theta = torch.from_numpy(np.load(WORK / f"{v}_theta_{start}.npy")).to(dev).float()
        print(f"[{v}] resume from {start}", flush=True)
    else:
        W = torch.from_numpy(mod.load_init_weights()).to(dev).to(torch.int16)
        xpre = torch.zeros(N, P, dtype=torch.int16, device=dev)
        theta = torch.zeros(N, dtype=torch.float32, device=dev)

    t0 = time.time()
    done0 = start
    with h5py.File(mod.H5_TRAIN, "r") as f:
        for k in range(start + 1, args.target + 1):
            i = int(order[k - 1])
            raw = f["train_spikes"][i, :, 0, :, :].reshape(1, mod.N_STEPS, mod.N_PIXELS)
            mod.run(torch.from_numpy(raw).to(dev), W, xpre, learn=True, theta=theta)
            if k % args.save_every == 0:
                np.save(WORK / f"{v}_theta_{k}.npy", theta.cpu().numpy().astype(np.float32))
                (WORK / f"{v}_stats_{k}.json").write_text(json.dumps(Counter.as_dict()))
                words = read_words(v, k)
                wok = None
                if words is not None:
                    wr = (words & 0xFF).astype(np.int16)
                    wr = np.where(wr > 127, wr - 256, wr).astype(np.int16).reshape(N, P).T
                    wok = bool((W.cpu().numpy() == wr).all())
                eps = (time.time() - t0) / max(1, k - done0)
                print(f"[{v}] {k}/{args.target} {time.time()-t0:.0f}s "
                      f"theta {float(theta.mean()):.0f}/{float(theta.max()):.0f} W==file {wok} "
                      f"ETA {(args.target-k)*eps/60:.0f}min", flush=True)

    print(f"[{v}] done {args.target} in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
