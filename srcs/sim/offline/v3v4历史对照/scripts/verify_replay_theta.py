"""校验重放得到的 theta 与原 train_log 里的 θ均值/最大 是否逐点一致；顺带汇总零移位统计。"""
import json
import re
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[5]
OUT = ROOT / "srcs" / "sim" / "offline" / "output"
WORK = Path(__file__).resolve().parent.parent / "data"


def log_theta(v):
    t = (OUT / v / "train_log.txt").read_text(encoding="utf-8", errors="replace")
    d = {}
    for n, mean, mx in re.findall(r"\[ckpt\] 累计样本 (\d+)：.*?θ均值 (\d+) / 最大 (\d+)", t):
        d[int(n)] = (int(mean), int(mx))
    return d


def report():
    for v in ("v3", "v4"):
        lt = log_theta(v)
        bad = []
        n_ok = 0
        for f in sorted(WORK.glob(f"{v}_theta_*.npy")):
            n = int(f.name.split("_")[-1].split(".")[0])
            th = np.load(f)
            if n in lt:
                m, mx = lt[n]
                if abs(round(float(th.mean())) - m) <= 1 and abs(round(float(th.max())) - mx) <= 1:
                    n_ok += 1
                else:
                    bad.append((n, round(float(th.mean())), m, float(th.max()), mx))
        print(v, "theta match:", n_ok, "mismatch:", bad[:5], "count", len(bad))

    # zero-shift summary for v4
    rows = []
    for n in sorted(int(f.name.split("_")[-1].split(".")[0]) for f in WORK.glob("v4_stats_*.json")):
        d = json.loads((WORK / f"v4_stats_{n}.json").read_text())
        rows.append((n, d["ltp"], d["ltp_would"], d["ltp_zero"], d["ltd"], d["ltd_zero"]))
    print("v4 stats rows", len(rows), rows[0], rows[-1])
    for n, a, b, c, d2, e in rows:
        if n in (256, 512, 1024, 2048, 4096, 6144, 8192):
            print(n, "ltp", a, "would", b, "zero", c, "%.2f%%" % (100 * c / b), "ltd zero %.2f%%" % (100 * e / d2))


report()
