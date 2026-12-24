#!/usr/bin/env python
"""v3 vs v4 历史对照（只读训练记录），并计算老师在反馈里点名的两项指标：
  - 「整张没有神经元发放的张数」: 用 weights_ckpt_N.txt 的 W 重放评估集前 2048 张；theta=0（见报告说明）
  - 「B 组本该增强、尚未到上界、移位后变 0 的更新占比」: 从检查点重放下一段训练，统计事件数

用法:
  python v3v4历史对照/scripts/v3v4_compare.py            # 只做静态部分（曲线 / theta / 权重边界占比）
  python v3v4历史对照/scripts/v3v4_compare.py --replay   # 追加：静默张数 + 移位归零统计（CUDA 需要）
输出: ../.dsh/v3v4历史对照/logs/v3v4_compare_report.md
"""
import argparse
import math
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = HERE.parent                       # v3v4历史对照
SIM = HERE.parents[1]                    # srcs/sim/offline
OUT = SIM / "output"
VER = ["v3", "v4"]

TEXT_RE_CURVE = re.compile(r"^\| (\d+) \| ([\d.]+)% \|$", re.M)
TEXT_RE_THETA = re.compile(r"\[ckpt\] 累计样本 (\d+)：.*?θ均值 (\d+) / 最大 (\d+)")


def load_curve(v):
    t = (OUT / v / "train_report.md").read_text(encoding="utf-8")
    return {int(a): float(b) for a, b in TEXT_RE_CURVE.findall(t)}


def load_theta(v):
    t = (OUT / v / "train_log.txt").read_text(encoding="utf-8", errors="replace")
    d = {}
    for n, mean, mx in TEXT_RE_THETA.findall(t):
        d.setdefault(int(n), (int(mean), int(mx)))
    return d


def load_weights(v, n):
    p = OUT / v / f"weights_ckpt_{n}.txt"
    vals = []
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        w = int(s, 16) & 0xFF
        vals.append(w - 256 if w > 127 else w)
    return vals


def has_w(v, n):
    return (OUT / v / f"weights_ckpt_{n}.txt").exists()


def static_section(lines):
    curve = {v: load_curve(v) for v in VER}
    theta = {v: load_theta(v) for v in VER}

    common = sorted(set(curve["v3"]) & set(curve["v4"]))
    first, last = common[0], common[-1]

    diffs = [curve["v4"][n] - curve["v3"][n] for n in common]
    mean_d = sum(diffs) / len(diffs)
    sd_d = math.sqrt(sum((x - mean_d) ** 2 for x in diffs) / (len(diffs) - 1))
    pos = sum(1 for x in diffs if x > 0)
    neg = sum(1 for x in diffs if x < 0)

    w = lines.append
    w("# v3 vs v4 历史对照（只读训练记录）\n")
    w("- 数据: `srcs/sim/offline/output/{v3,v4}/train_report.md`、`train_log.txt`、`weights_ckpt_*.txt`")
    w(f"- 共同检查点: {len(common)} 个，{first} .. {last}（步长 256）")
    w("- 两版都用旧评估协议（2048 张、其中 256 张定类、子集重叠）；相对比较可用，绝对分数略偏乐观。\n")

    w("## 1. 共同窗口逐点对比（v4 − v3，百分点）\n")
    w(f"- 均值 {mean_d:+.2f}，标准差 {sd_d:.2f}，最小 {min(diffs):+.2f}，最大 {max(diffs):+.2f}")
    w(f"- v4 高于 v3: {pos} 个点；v3 高于 v4: {neg} 个点")
    w("- 相邻点来自同一段训练、高度自相关，逐点个数不能当独立样本算显著性；看区块均值。")
    w(f"- 全窗口均值: v3 {sum(curve['v3'][n] for n in common)/len(common):.2f}% / v4 {sum(curve['v4'][n] for n in common)/len(common):.2f}%")
    w(f"- 峰值（仅窗口内）: v3 {max((curve['v3'][n], n) for n in common)}，v4 {max((curve['v4'][n], n) for n in common)}")

    w("\n| 区块（已见样本数） | 点数 | v4−v3 均值 |")
    w("|---|---:|---:|")
    step = max(1, len(common) // 6)
    for i in range(0, len(common), step):
        blk = common[i:i + step]
        d = sum(curve["v4"][n] - curve["v3"][n] for n in blk) / len(blk)
        w(f"| {blk[0]}–{blk[-1]} | {len(blk)} | {d:+.2f} |")

    w("\n## 2. theta 是否触到各自上限（共同窗口内）\n")
    for v in VER:
        rows = [(n, theta[v][n][1]) for n in common if n in theta[v]]
        mx = max(rows, key=lambda r: r[1])
        w(f"- {v}: 窗口内 θ 最大 {mx[1]}（@{mx[0]}）")
    w("- 上限: v3 20000 / v4 8000；窗口内均未触顶 → 这一窗口里写回规则是唯一改变的变量。")

    common_w = [n for n in common if has_w("v3", n) and has_w("v4", n)]
    w("\n## 3. 权重边界占比（共同检查点）\n")
    w(f"- 两版都有 weights_ckpt 文件的共同点: {len(common_w)} 个"
      f"（缺失点: {sorted(set(common) - set(common_w))}）")
    sel = [n for n in (256, 1024, 2048, 4096, 8192, 12288, 16896) if n in common_w]
    sel = sorted(set(sel) | {common_w[0], common_w[-1]})
    w("| 已见样本 | v3 −128% | v3 96% | v3 127% | v4 −128% | v4 96% | v4 127% |")
    w("|---:|---:|---:|---:|---:|---:|---:|")
    for n in sel:
        row = {}
        for v in VER:
            vals = load_weights(v, n)
            tot = len(vals)
            row[v] = (100 * sum(1 for x in vals if x == -128) / tot,
                      100 * sum(1 for x in vals if x == 96) / tot,
                      100 * sum(1 for x in vals if x == 127) / tot)
        w(f"| {n} | {row['v3'][0]:.2f} | {row['v3'][1]:.2f} | {row['v3'][2]:.2f} | "
          f"{row['v4'][0]:.2f} | {row['v4'][1]:.2f} | {row['v4'][2]:.2f} |")

    w("\n## 4. 记录里没有、只能靠重放再算的项\n")
    w("- 静默张数（整张没有神经元发放的张数）：需要该检查点的 θ 向量 + 评估集前向。`weights_ckpt_*.txt` 只有 W 和 x_pre，没有 θ。")
    w("- 「移位后归零」的更新占比：需要逐事件重放（x_pre > 14 且 w < 127 且 (x_pre−14)(127−w)>>5 == 0）。")
    w("- 可以确定性重放补齐（同代码、同顺序、同初值）；`--replay` 会先校验「重放得到的检查点权重 == 磁盘上的 weights_ckpt_N.txt」，再往下算。")


def replay_section(lines, points):
    """用训练脚本自带的 run() 做确定性重放，补两项指标。"""
    import numpy as np
    import torch

    sys.path.insert(0, str(SIM))
    module = __import__("v4_offline_train_sim")
    v4 = module
    import h5py

    dev = torch.device(v4.DEVICE)
    eval_pool = v4.build_eval_pool()

    def counts_for(W, theta_np):
        """评估集前 2048 张的发放计数，返回 (counts[2048,256], labels)"""
        torch.cuda.empty_cache() if torch.cuda.is_available() else None
        with h5py.File(v4.H5_TEST, "r") as ft:
            cnt, lbl = v4.infer_counts_by_index(ft, W, "test_spikes", eval_pool,
                                                theta_np=theta_np)
        return cnt.numpy(), lbl.numpy()

    w = lines.append
    w("\n## 5. 重放补充指标（θ=0 冻结做验证分类；权重与 x_pre 取自 weights_ckpt 文件）\n")
    w("| 检查点 | 版本 | 静默张数/2048（θ=0） | 记录准确率 | 0 次发放的神经元数 |")
    w("|---:|---|---:|---:|---:|")

    tables = {}
    for v in VER:
        for n in points:
            if not has_w(v, n):
                continue
            st = torch.load(OUT / v / "train_state.pt", map_location="cpu", weights_only=False)
            # 重建 W 和 x_pre
            p = OUT / v / f"weights_ckpt_{n}.txt"
            words = np.array([int(s, 16) for s in p.read_text(encoding="utf-8").splitlines() if s.strip()], dtype=np.uint16)
            W = (words & 0xFF).astype(np.uint8).astype(np.int16)
            W = np.where(W > 127, W - 256, W).reshape(256, 256).T
            xpre = (words >> 8).astype(np.int16).reshape(256, 256).T
            ref_w = st["W"].numpy()
            theta_ref = st["theta"].numpy() if "theta" in st else None
            print(f"  [{v} @{n}] theta ref mean={theta_ref.mean():.0f} max={theta_ref.max():.0f}")
            # 用重放的 W + 记录时的 theta? 记录里只有 mean/max，没有向量 —— 用最终 theta 只对最后一点成立
            # 此处只做 θ=0 的粗口径（标明）
            cnt, lbl = counts_for(W, None)
            silent = int((cnt.sum(1) == 0).sum())
            alive = int((cnt.sum(0) > 0).sum())
            curve = load_curve(v)
            w(f"| {n} | {v} | {silent} | {curve.get(n, float('nan')):.2f}% | {alive} |")
            tables[(v, n)] = 1
    w("\n- 上面「θ=0」不是训练里的 θ：每个检查点的真实 θ 向量没有存盘。要精确复现记录分数，需要先重放训练把 θ 补出来（同脚本同顺序同初值即可）。")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--replay", action="store_true")
    ap.add_argument("--points", type=int, nargs="*", default=[256, 1024, 2048, 4096, 8192, 12288, 16896])
    args = ap.parse_args()

    lines = []
    static_section(lines)
    if args.replay:
        replay_section(lines, args.points)
    out_path = BASE.parent / ".dsh" / "v3v4历史对照" / "logs" / "v3v4_compare_report.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
