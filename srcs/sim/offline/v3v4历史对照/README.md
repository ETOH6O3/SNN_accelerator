# v3 与 v4 训练记录对照：文件说明

本目录是「v3 与 v4 历史对照」这项工作（重放补 θ、静默张数、移位归零占比、新评分协议重评、Pfeil 2012 对读）的复算材料。报告在上一级：`../v3v4历史对照报告.md`。

报告用到的数据与脚本保留在 `data/`、`scripts/`；过程性材料（探查脚本、重放日志、文献、文言底稿）放在 `../.dsh/v3v4历史对照/`。

## 目录

| 路径 | 内容 |
|---|---|
| `scripts/` | 六个脚本：θ 重放、静默统计、静默算错重评、新协议重评、θ 校验、总对比 |
| `data/` | 各检查点的 θ 向量、事件统计、静默/重评结果，以及新协议的样本编号 |
| `../.dsh/v3v4历史对照/probes/` | 过程中的探查脚本，只用于当时核对，不保证可重跑 |
| `../.dsh/v3v4历史对照/logs/` | 重放日志、旧版对比输出、v3/v4 文件差异 |
| `../.dsh/v3v4历史对照/papers/` | Pfeil 2012 的原文 PDF 与抽出文本、对读笔记 |
| `../.dsh/v3v4历史对照/v3v4报告_文言稿.md` | 报告的文言底稿 |

## scripts/

| 脚本 | 作用 | 输出 |
|---|---|---|
| `theta_replay.py` | 按原代码、原初重、原样本顺序重放 v3/v4 到 8192，补存每个检查点的 θ 向量，并累计移位归零事件统计 | `data/{ver}_theta_{N}.npy`、`data/{ver}_stats_{N}.json` |
| `verify_replay_theta.py` | 核对重放 θ 的均值/最大值与 train_log 逐点一致 | 打印 |
| `v3v4_compare.py` | 共同窗口静态对比（曲线、θ 是否触顶、权重边界占比） | `../.dsh/v3v4历史对照/logs/v3v4_compare_report.md` |
| `compute_silent_all.py` | 用重放 θ 算 256..8192 各检查点的静默张数 | `data/silent_{ver}_{N}.json` |
| `compute_acc_sw.py` | 静默张算未识别，按原评分协议重算准确率（八点） | `data/acc_sw_{ver}_{N}.json` |
| `eval_new_protocol.py` | 按新协议（三份互不重叠编号）重评 8 个检查点 | `data/newproto_{ver}_{N}.json` |

新协议的编号在 `data/proto_assign.npy`（定类，256）、`data/proto_val.npy`（验证，2048）；训练顺序在 `data/order_16896.txt`。三者与两版训练用图互不相交。

## 运行

所有脚本的路径都从自身位置推出来，直接在仓库根下运行即可：

```
C:\Python314\python.exe srcs/sim/offline/v3v4历史对照/scripts/theta_replay.py --ver v4 --target 8192
```

`theta_replay.py` 可断点续跑（发现已有 θ 就接着来）。`v3v4_compare.py --replay` 用 θ=0 粗算静默，已被后来补出 θ 的 `compute_silent_all.py` 取代，保留作对照。

## 环境

全局 Python 3.14（`C:\Python314\python.exe`），torch 2.13 + CUDA。重放需要 GPU。
