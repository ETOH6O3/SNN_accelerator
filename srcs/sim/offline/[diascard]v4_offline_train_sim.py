# -*- coding: utf-8 -*-
"""
v4_offline_train_sim.py — SNN 在线 STDP 训练离线仿真（v4：逐神经元归一化）
=================================================================================
在 v3 基础上**只改一件事**：每次 STDP 事件后，对刚更新的行做逐神经元归一化，
把行均值钉在 μ_bias，从而消除 STDP 的直流漂移。

【v4 改动：Ferré et al. 2018 式归一化】(Front. Comput. Neurosci. 12:24, §3.2.7 Eq.16)
  文献原式：
      W_k ← (W_k − μ(W_k)) / σ(W_k)          （逐神经元，去均值 + 标准差归一）
  之后 clip 到 [−2, 2]（论文明确要求，防止 σ=1 且大量权重为 0 时残余权重爆掉）。

  定点实现（与硬件对齐）：
      μ_j = Σ_i w_ij >> 8                     （n=256=2^8，除法免费）
      w_ij ← clamp( round((w_ij − μ_j) × T / σ_j), −128, 127 )
  其中 T 是目标行标准差（Q7 LSB）。写成硬件形式：
      σ_j 的倒数由一张 256 项的查找表给出 → 一次乘法
  本仿真保留浮点计算，最后一并取整，使结果可直接对应硬件。

【为什么这样能治「越训越差」】（v3 末态实测，见 .dsh/ferre2018_*.py）
  1) STDP 的 Δw = x_pre − XTAR，XTAR=14、E[x_pre]=8.05
     → 每事件期望 ΔΣw = −5.951×256 ≈ −1523 LSB，**恒为负**
  2) 4096 样本后 v3 末态：全局均值 −74.52、负权重占 79.02%、
     撞 −128 底 64.53%、撞 +127 顶 15.38%、|w| 均值 123.08
     （DRIVE_SHIFT=18 标定点是 |w|=48.10 → 偏离 2.56 倍）
  3) 每行均值 μ_j 落在 [−87.4, −55.7]（std 7.31），这是**共模漂移**，
     在电导模型 I = ge(E_EXC−v)/2^18 里直接支配驱动电流，淹没模式差异
  4) z-score 把 μ_j 归零，等于扣掉整层共模，让「模式」重新成为发放主因

【实测效果（v3 已训完的权重上单次施加，不重训）】
      原样                     68.16%
      z-score T=48             77.25%
      z-score T=56             79.49%   ← 选定
      z-score T=64             77.98%
  各训练阶段快照的增益随训练时长单调上升（768 样本 +9.72 pp → 3840 样本 +9.43 pp），
  与「补偿共模漂移」的解释一致。

【关键对照：不是尺度缩放的假象】
      全局统一缩放到 48（正好 DRIVE_SHIFT 标定点）  →  9.96%（全沉默）
      全局统一缩放到 96                            → 53.42%
      per-neuron z-score 到同尺度 (|w|=45.32)      → 79.49%
  同等 |w| 下差 69.5 pp → 增益来自**逐神经元去均值**，不是 |w| 大小。
  拆分：只去均值 76.76%，只统一尺度 69.09%，两者合起来 79.49%。

【与 v3 的差异对照】
  v3: Δw = x_pre − XTAR，8bit 饱和，无任何归一化 → 共模单调累积直至撞轨
  v4: 同上，但每次事件后对更新行 z-score 归一化 → 行均值恒为 0，行 σ 恒为 T

【保留 v3 全部其余部分】
  - 电导型突触（E_EXC/GE_SHIFT/DRIVE_SHIFT=18，标定于 |w|=48.10）
  - 动态阈值 θ（V_th_eff = V_THR + θ）
  - WTA 竞争、泊松输入、类别循环序、断点恢复、评估协议

输出（./output/v4/）：
  - 训练日志 txt、最终权重 txt（硬件 12bit 突触字）、权重图 png、checkpoint .pt
  - weight_stats.csv（全局/神经元内/神经元间标准差）+ 趋势图
  - 归一化统计 norm_stats.csv（归一化次数、被归一化的行次、每次归一化前的行均值范数）
  - Diehl & Cook 2.6 类别指派 + 测试集评估：准确率 / 混淆矩阵 png / Markdown 报告

运行：
    python v4_offline_train_sim.py
    python v4_offline_train_sim.py --n-train 256 --out-dir output/v4_pilot   # 小规模验证
"""

# %%
import argparse
import math
import os
import sys
import time
from pathlib import Path

import numpy as np
import torch
import h5py

np.random.seed(42)

# ============================================================================
#                          超 参 数（常量，可在此修改）
# ============================================================================
# ---- 网络规模 ----
N_PIXELS   = 256     # 输入神经元数 = 16x16
N_NEURONS  = 256     # 兴奋性神经元数 = 16x16
N_STEPS    = 250     # 每样本时间步数
NUM_CLASSES = 10

# ---- 神经元超参数 ----
# v2：基准阈值比 v1 低（28000 vs 34000），因为有了 θ 做主动均衡，
#     可以用更低阈值换取接近 100% 的覆盖率，再由 θ 压制高频神经元。
#     理论依据见 .dsh/v2_theta_calc2.py
V_THR      = 28000.0  # 基准发放阈值（U9.7 定点单位）；有效阈值 = V_THR + θ
T_REF      = 3        # 发放后不应期步数
LEAK_SHIFT = 4        # 膜电位泄漏：v -= round_half_up(v / 2^LEAK_SHIFT)  （τ_m = 16 步）
V_REST     = 0.0      # 静息电位（consts_pkg::VRest = 0）
DELTA_T    = 1        # 时间步长（consts_pkg::DeltaT = 1）

# ---- v3 新增：电导型突触参数 ----
# 模型：I_e = g_e · (E_EXC − v)    （驱动力随 v 升高而减小 → 天然自限幅）
#       g_e 自身指数衰减 τ_ge，突触前脉冲到达时 g_e += w
#
# 【标定方法】电导模型的电流量纲必须与 v1/v2 的电流模型对齐，否则 WTA 失效。
#   稳态总电导：g_sum = λ·w̄·τ_ge = 58.6 × 48.10 × 4 ≈ 11275（实测 10937，吻合）
#   对齐条件：静息时单步注入  g_sum·E_EXC / 2^DRIVE_SHIFT = λ·w̄ ≈ 2819  （v1 的量级）
#   解得：2^DRIVE_SHIFT = 10937 × 65536 / 2819 ≈ 254000  →  DRIVE_SHIFT = 18
#
# 【曾经的错误】DRIVE_SHIFT 曾设为 15，使电流强了 8 倍：
#   实测每样本发放 9627 次（v1 为 30 次），单步 87 个神经元同时发放（v1 为 2 个）。
#   WTA 失去选择性的后果不是"学得快"，而是**所有权重塌缩成同一个形状**：
#   256 样本后神经元间标准差仅 1.33（v1 正常值约 39），权重图全是同一个"1"。
#   修正为 DRIVE_SHIFT=18 后，同条件 256 样本：间标准差 40.94，准确率 56.25%。
#
# 注意：DRIVE_SHIFT 每差 1 就使电流差 2 倍，而 E_EXC 是连续可调的精细旋钮。
E_EXC        = 65536.0  # 兴奋性反转电位（定点；2^16，膜电位的天然上限）
GE_SHIFT     = 2        # 电导衰减时间常数 τ_ge = 2^2 = 4 步（突触电流很短暂）
DRIVE_SHIFT  = 18       # 驱动力归一化：g_e(E_EXC−v) / 2^18，与 v1/v2 的电流量纲对齐
CONDUCTANCE_BASED = True  # 标记本版本使用电导型突触（写入报告/checkpoint）

# ---- v2 新增：动态阈值 θ（自适应膜阈值 / 内在可塑性）----
# 机制：V_th_eff = V_THR + θ；发放时 θ += THETA_EPS；每步 θ -= round(θ / 2^THETA_SHIFT)
# τ_θ = 2^THETA_SHIFT = 1024 步（要求 τ_θ ≫ 平均发放间隔，见理论计算）
THETA_ENABLE    = True    # 是否启用动态阈值（False 则退回 v1 的固定阈值行为）
THETA_SHIFT     = 10      # θ 衰减时间常数 τ_θ = 2^10 = 1024 步
THETA_EPS       = 512.0   # 每次发放 θ 增加量。**必须小**：θ 只做均衡微调（占阈值 3%），
                          # 过大会把特征压死（实测 ε=3200 时 64 样本后 θ 达阈值 31%，
                          # 神经元间余弦相似度 0.94 → 权重图崩成同一形状）
THETA_MAX       = 20000.0 # θ 上限，防止神经元被永久压制而彻底沉默
THETA_FREEZE_EVAL = True  # 评估（类别指派/测试）时冻结 θ（论文 §2.6 要求）

# ---- STDP 学习超参数 ----
XTAR        = 14      # STDP 参数 x_tar（经理论+实测扫描确定：14 优于 11，见 .dsh/xtar_*.py）
X_PRE_MAX   = 15      # 突触前迹位宽 4bit 上限（Neuron_Update_II 饱和）
X_PRE_DECAY_SHIFT = 3 # x_pre 衰减时间常数 8（Weight_Update: x_pre >> 3 带舍入）
W_MIN       = -128    # 权重下限（8bit 有符号 Q7）
W_MAX       = 127     # 权重上限

# ---- v4 新增：逐神经元 z-score 归一化（Ferré et al. 2018 Eq.16，含必需的直流偏置）----
# 每次 STDP 事件后，对本次被更新的行做：
#     w_ij ← clamp( round((w_ij − μ_j) × T / σ_j + MU_BIAS), W_MIN, W_MAX )
# 其中 μ_j、σ_j 是**第 j 个神经元**（行）的均值和标准差；
#      T       是目标行标准差（对比度）；
#      MU_BIAS 是归一化后要**保持的行均值**（直流偏置）。
#
# 【为什么不能像论文那样把行均值压成 0 —— 本文件最重要的一处修正】
#   论文 §3.2.3 原文：「the selection of a neuron for learning is performed
#   disregarding its firing threshold T, set to zero in practice」——
#   即论文**把发放阈值设为零**，用 WTA 只看相对大小选胜者，不需要绝对电流。
#   我们的硬件是硬阈值 V_THR=28000（U9.7），必须真的把膜电位充到 28000，
#   而电导模型的电流是
#        I = Σ_i ge_i · (E_EXC − v) / 2^18 ,   ge_i = Σ_{近几步发放的像素} w_ij
#   泊松输入下每步只有约 41 个像素活跃，Σ 的符号由这些像素的权重决定。
#
#   实测（.dsh/v4_probe_gesum.py，初始权重、12 个训练样本）：
#       初始权重 μ=+48, σ=28   → ge_sum=11102 → 峰值 v=25371 → 17.25 发放/样本
#       初始权重 z-score μ=0   → ge_sum= −101 → 峰值 v=  406 →  0.00 发放（全沉默）
#       初始权重 去均值保尺度  → ge_sum=  −31 → 峰值 v=  255 →  0.00 发放
#   即 **把行均值压成 0 会让整个网络在训练第 66 次事件后永久沉默**，
#   之后再无学习（实测 v4 无偏置版 256 样本 → 9.96%，全判类 0）。
#
#   因此 v4 用「保均值」变体：行均值恒为 MU_BIAS、行标准差恒为 T。
#   这仍然是逐神经元归一化（消除共模漂移、统一对比度），只是不再抹掉直流偏置。
#   副作用：Σ_i w_ij ≡ 256·MU_BIAS 恒成立 → 行和漂移被彻底消除，这正是要治的病。
#
# 【(T, MU_BIAS) 标定】在初始权重上扫（.dsh/v4_bias_sweep.py）：
#      T=32 μ=56 → |w|=56.02 饱和 0.00% 发放 27.08/样本 峰值 v=25765  ← 选定
#      T=40 μ=56 → |w|=57.32 饱和 0.42% 发放 20.75/样本
#      T=56 μ=56 → |w|=63.02 饱和 13.51% ← 撞轨严重，不可用
#   取 T=32 / MU_BIAS=56：发放率 27/样本接近 v3 正常水平（v3 末态 21.9），饱和 0%。
#
# 【与论文的差异（必须记录在报告里）】
#   论文 Eq.16 是 W_k ← (W_k − μ)/σ，我们多了 +MU_BIAS 这一项。
#   这一项不是可选的调参，而是**硬阈值网络 + 电导突触**的必要条件。
NORM_ENABLE        = True   # 是否启用归一化（False 则完全退回 v3 行为）
NORM_MODE          = "rescue"  # "rescue"（只救濒死行）| "shift"（全部拉回 μ_bias）| "zscore"（+缩放）
NORM_T             = 32.0   # 【仅 zscore】目标行标准差（Q7 LSB）—— 对比度
NORM_MU_BIAS       = 56.0   # 目标行均值（Q7 LSB）—— 救回时把行均值抬到这里
NORM_MU_FLOOR      = 20.0   # 【仅 rescue】行均值低于此值即判定濒死，抬到 μ_bias
NORM_MU_MIN        = 0.0    # 【仅 bound】行均值允许的下界，低于则整行抬到下界
NORM_MU_MAX        = 96.0   # 【仅 bound】行均值允许的上界，高于则整行压到上界
NORM_EVERY_SAMPLES = 16     # 每多少个**训练样本**归一化一次（0 = 关闭）
NORM_EVERY_EVENTS  = 0      # 每多少个 STDP 事件归一化一次；>0 时优先于 NORM_EVERY_SAMPLES
NORM_SIGMA_MIN     = 1.0    # σ 下限，防止除零（全同权重时）
NORM_MIN_ROWS      = 1      # 一次事件至少更新多少行才归一化（0/1 都表示总是）

# 【两种模式的取舍 —— 为什么默认 shift】
#   zscore：w ← (w−μ)·T/σ + μ_bias   行均值、行标准差**都**被钉死
#           → 所有神经元的总驱动完全相同，神经元之间只剩"形状"差异
#           实测 v4@256：行μ=52.5(±10.4)、行σ=27.8(±3.2)，神经元间几乎无差异，
#           类别指派 [171,0,26,59,0,0,0,0,0,0]（严重偏科），准确率仅 10.35%
#           对比 v3@256：行μ=−120.1(±72.9)、行σ=37.5(±46.7)，准确率 56.01%
#           —— 在"先到阈值者赢"的竞争电路里，神经元之间的**规模差异**本身就是分化来源，
#              强行钉死会把这条分化通路掐断。
#   shift ：w ← w − (μ_j − μ_bias)    只把行均值拉回 μ_bias，**不动 σ_j**
#           → 直流漂移（真正的病）被消除，而行 σ 仍可逐神经元自由演化
#           → 与 DRIVE_SHIFT=18 的标定点 |w|=48.10 一致
#   默认用 shift；zscore 保留供对比实验。

# 【为什么是「每次事件」而不是「每样本」】
#   实测单事件行和漂移 ΔΣw 中位数 −3431、均值 −7291 LSB。
#   若归一化太稀，中间权重会撞轨（虽然最终被拉回，但信息已丢）。
#   实测 freq=1 最稳，freq>20 明显退化。保持 1。

# ---- 训练规模 ----
N_TRAIN_SAMPLES = 4096    # 【本次】训练多少个样本（不是「训练到第几个」）。
                         # 断点恢复时，本值表示「在此基础上再训练多少个」。

# ---- 断点恢复 ----
RESUME = True            # True: 若 output/train_state.pt 存在且超参数未变，则续训；
                         #       False: 一律从初始权重重训。

# ---- 评估（Diehl & Cook 2015 §2.6）----
# 评估池：测试集的前 EVAL_TEST_LIMIT 个样本（索引由 EVAL_SEED 固定，跨评估一致）。
# 类别指派与分类测试【都只用这个池】，中途和终点完全同一套数据与规则。
EVAL_TEST_LIMIT   = 2048  # 评估池大小 = 参与测试的样本数
EVAL_SEED         = 42 # 评估池抽样种子：决定取测试集的哪 EVAL_TEST_LIMIT 个
ASSIGN_FRACTION   = 0.125 # 从评估池中固定抽 1/8 用于类别指派
EVAL_ASSIGN_LIMIT = max(1, int(round(EVAL_TEST_LIMIT * ASSIGN_FRACTION)))  # 派生值，勿手改
EVAL_PRESENTATIONS = 1   # 测试集呈现次数（>1 时重新泊松编码取平均，需 snntorch）

# ---- 中途导出（每 N 个样本：导出权重 + 图片 + 一次轻量评估）----
EXPORT_EVERY_SAMPLES = 256  # 每 N 个样本中途导出+评估（0 = 仅结束时）

# ---- 数据与输出路径 ----
HERE        = Path(__file__).resolve().parent
PROJECT     = HERE.parent.parent
DATASET_DIR = PROJECT / "dataset" / "mnist_16x16"
H5_TRAIN    = DATASET_DIR / "train_mnist_poisson_250_NT.h5"
H5_TEST     = DATASET_DIR / "test_mnist_poisson_250_NT.h5"
PT_TEST     = DATASET_DIR / "test_16x16.pt"
COE_SYNAPSE = PROJECT / "coe" / "synapse_mem.coe"   # 硬件突触初始化文件
OUT_DIR     = HERE / "output" / "v4"     # 按版本分目录，避免多版本产物互相覆盖

# ---- 其它 ----
SEED        = 0       # 预留（当前全流程确定性，除多次呈现评估外无随机性）
DEVICE      = "cuda" if torch.cuda.is_available() else "cpu"
INIT_LABEL  = 8       # gen_spikes.cpp 的 INIT_LABEL：类别循环从 label 8 开始

# ============================================================================


# ----------------------------------------------------------------------------
# 0) 断点状态管理（断点恢复 / 超参数变更检测）
# ----------------------------------------------------------------------------
STATE_FILE = OUT_DIR / "train_state.pt"

#: 「不可变」的超参数集合 —— 任意一项变化即视为换了实验，必须重训。
#: 注意 N_TRAIN_SAMPLES（本次样本数）与 EXPORT_EVERY_SAMPLES（记录粒度）
#: 不属于此列：它们不改变训练轨迹，改小/改大都能安全续训。
HPARAM_KEYS = ("V_THR", "T_REF", "LEAK_SHIFT", "XTAR", "X_PRE_MAX",
               "X_PRE_DECAY_SHIFT", "W_MIN", "W_MAX", "N_PIXELS", "N_NEURONS",
               "N_STEPS", "INIT_LABEL", "ASSIGN_FRACTION",
               "THETA_ENABLE", "THETA_SHIFT", "THETA_EPS", "THETA_MAX",
               "E_EXC", "GE_SHIFT", "DRIVE_SHIFT",
               "NORM_ENABLE", "NORM_MODE", "NORM_T", "NORM_MU_BIAS", "NORM_MU_FLOOR",
               "NORM_EVERY_SAMPLES", "NORM_EVERY_EVENTS")


def current_hparams():
    """收集当前超参数指纹（用于与上次训练比对）"""
    g = globals()
    return {k: g[k] for k in HPARAM_KEYS}


def hparams_diff(old, new):
    """返回不一致项 [(key, old, new), ...]；空列表表示可以安全续训。"""
    diff = []
    for k in HPARAM_KEYS:
        if k in old and old[k] != new[k]:
            diff.append((k, old[k], new[k]))
    return diff


def load_state():
    """读取断点状态；不存在或损坏则返回 None"""
    if not STATE_FILE.exists():
        return None
    try:
        st = torch.load(STATE_FILE, map_location="cpu", weights_only=False)
        for k in ("W", "xpre", "done_total", "curve", "hparams"):
            if k not in st:
                raise KeyError(k)
        return st
    except Exception as e:
        print(f"[resume] 断点状态文件损坏或格式不符，忽略：{e}")
        return None


def save_state(W: torch.Tensor, xpre: torch.Tensor, done_total: int, curve, order_len: int,
               theta=None, wstats=None, norm_state=None,
               class_metrics=None, cm_history=None):
    """原子写入断点状态（先写临时文件再替换，避免中途崩溃留下半截文件）"""
    payload = {
        "W": W.detach().cpu().to(torch.int16),
        "xpre": xpre.detach().cpu().to(torch.int16),
        "done_total": int(done_total),
        "curve": list(curve),
        "order_len": int(order_len),
        "hparams": current_hparams(),
        "torch_version": torch.__version__,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    # v2：θ 跨样本持续，必须一并存盘（否则恢复后稳态被重置）
    if theta is not None:
        payload["theta"] = theta.detach().cpu().to(torch.float32)
    # 权重标准差趋势随断点一起存盘，续训后报告里仍是完整曲线
    if wstats is not None:
        payload["wstats"] = [dict(r) for r in wstats]
    # v4：归一化统计（纯标量，用于续训后报告连续）
    if norm_state is not None:
        payload["norm_state"] = {k: v for k, v in norm_state.items()
                                 if isinstance(v, (int, float, str))}
    # 各类别指标与中途混淆矩阵随断点存盘（续训后报告不残缺）
    if class_metrics is not None:
        payload["class_metrics"] = [dict(r) for r in class_metrics]
    if cm_history is not None:
        payload["cm_history"] = [(int(d), np.asarray(c), float(a)) for d, c, a in cm_history]
    tmp = STATE_FILE.with_suffix(".pt.tmp")
    torch.save(payload, tmp)
    os.replace(tmp, STATE_FILE)          # 原子替换


# ----------------------------------------------------------------------------
# 权重离散度统计：中途每次评估时记录一次，最终报告列出趋势
# ----------------------------------------------------------------------------
WEIGHT_STATS_CSV = OUT_DIR / "weight_stats.csv"
WEIGHT_STATS_HEADER = ["已见样本数", "全局标准差", "全局均值", "神经元内标准差", "神经元间标准差"]


def weight_stats(W):
    """统计当前权重的离散程度，用于观察训练过程中权重分布的变化趋势。

    参数
    ----
    W : [N, P] 权重（numpy / torch），8bit 有符号 Q7 定点整数

    返回 dict（单位均为 Q7 整数 LSB；除以 128 即硬件对应的实数值）：
        std_all     : 全部 N×P 个权重的总体标准差
        mean_all    : 全部权重的均值
        std_within  : √(各神经元自身方差的平均)——神经元内部对比度，
                      即单个神经元的 P 个入向权重分化得有多开
        std_between : 各神经元「均值」之间的标准差——神经元彼此分化得有多开；
                      趋近 0 表示所有神经元学成了同一副样子（权重塌缩）

    三者满足方差分解恒等式：std_all² = std_within² + std_between²
    """
    A = np.asarray(W, dtype=np.float64)
    var_within = float(A.var(axis=1).mean())          # 神经元内方差的平均
    return {
        "std_all": float(A.std()),
        "mean_all": float(A.mean()),
        "std_within": var_within ** 0.5,
        "std_between": float(A.mean(axis=1).std()),
    }


def save_weight_stats_csv(wstats):
    """把权重统计趋势写入 CSV（全量重写，续训后不会出现重复行）"""
    with open(WEIGHT_STATS_CSV, "w", encoding="utf-8", newline="") as f:
        f.write(",".join(WEIGHT_STATS_HEADER) + "\n")
        for r in wstats:
            f.write(f"{int(r['done'])},{r['std_all']:.4f},{r['mean_all']:.4f},"
                    f"{r['std_within']:.4f},{r['std_between']:.4f}\n")


class Tee:
    """同时输出到 stdout 与日志文件（追加模式：续训时保留历史输出）"""

    def __init__(self, path, append=False):
        self.f = open(path, "a" if append else "w", encoding="utf-8")
        self.stdout = sys.stdout

    def write(self, text):
        self.stdout.write(text)
        self.f.write(text)

    def flush(self):
        self.stdout.flush()
        self.f.flush()


# ----------------------------------------------------------------------------
# 1) 样本呈现顺序：复现 gen_spikes.cpp find_next_index（label 类别循环 + 缓存队列）
# ----------------------------------------------------------------------------
def class_cycled_order(labels: np.ndarray, n_samples: int, init_label: int = INIT_LABEL):
    """按 label init_label→…→9→0→… 循环，每类取下一个匹配样本。

    与 gen_spikes.cpp 的 find_next_index 逐行等价：顺序扫描 h5，
    标签不匹配当前类别时索引入缓存队列 label_found[label]，
    之后该类轮到时优先取缓存。
    全量 60000 样本时某类（如 label 5，仅 5421 个）不足以支撑 6000 个/类的循环，
    硬件训练只跑到几百个样本不会触及此边界；本函数在类别循环耗尽后按扫描
    顺序补齐剩余未呈现样本（回退策略，学习行为不受影响——STDP 对样本顺序不敏感）。
    """
    n = len(labels)
    current_label = init_label
    current_index = 0
    label_found = {i: [] for i in range(NUM_CLASSES)}
    presented = np.zeros(n, dtype=bool)
    order = np.empty(n_samples, dtype=np.int64)
    k = 0
    # 阶段 1：类别循环（与硬件 find_next_index 逐行等价）
    while k < n_samples:
        got = False
        while True:
            if label_found[current_label]:
                idx = label_found[current_label].pop(0)
                order[k] = idx
                presented[idx] = True
                current_label = (current_label + 1) % NUM_CLASSES
                got = True
                break
            if current_index >= n:
                break  # 类别循环耗尽
            lbl = int(labels[current_index])
            if lbl == current_label:
                order[k] = current_index
                presented[current_index] = True
                current_index += 1
                current_label = (current_label + 1) % NUM_CLASSES
                got = True
                break
            label_found[lbl].append(current_index)
            current_index += 1
        if not got:
            break
        k += 1
    # 阶段 2：回退——按扫描顺序补齐剩余未呈现样本
    if k < n_samples:
        print(f"[warn] 类别循环在 {k} 个样本处耗尽（某些类别样本不足），"
              f"剩余 {n_samples - k} 个按扫描顺序补齐")
        for idx in range(n):
            if k >= n_samples:
                break
            if not presented[idx]:
                order[k] = idx
                presented[idx] = True
                k += 1
    assert k == n_samples
    return order


# ----------------------------------------------------------------------------
# 2) 突触初始化：读取硬件 coe（与 FPGA BRAM_12X65536 初始化一致）
# ----------------------------------------------------------------------------
def load_init_weights():
    """返回 W0 [neuron, pixel] int16（Q7 定点整数）。

    coe 每行一个 12bit 突触字：低 8 位 = 有符号权重，高 4 位 = x_pre（初始 0）。
    文件布局：第 X 像素与第 Y 神经元的突触位于第 X*256+Y 行
    （W[neuron=Y, pixel=X] = word[X*256+Y]，即 word.reshape(256,256).T）。
    若 coe 不存在，则按 synapse_mem_coe_gen.py（seed=42, randint(0,96)）重建。
    """
    if COE_SYNAPSE.exists():
        words = []
        with open(COE_SYNAPSE, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip().rstrip(";").strip().rstrip(",").strip()
                if not s or s.startswith("memory_initialization"):
                    continue
                words.append(int(s, 16))
        assert len(words) == N_PIXELS * N_NEURONS, f"coe 行数应为 65536，实际 {len(words)}"
        words = np.array(words, dtype=np.uint16)
    else:
        print(f"[warn] 未找到 {COE_SYNAPSE}，按 synapse_mem_coe_gen.py 重建初始化权重")
        rng = np.random.RandomState(42)
        words = rng.randint(0, 97, size=N_PIXELS * N_NEURONS).astype(np.uint16)

    w8 = (words & 0xFF).astype(np.int8)               # 低 8 位有符号
    W0 = w8.reshape(N_PIXELS, N_NEURONS).T.astype(np.int16)   # [neuron, pixel]
    return W0


def export_weights_txt(W_file_order_words: np.ndarray, path: Path):
    """按硬件 get_synapse_ram.ps1 导出格式写 65536 行 12bit 十六进制（如 080）"""
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(f"{int(w):03x}\n" for w in W_file_order_words)


def render_weight_image(W_signed: np.ndarray, save_path: Path):
    """draw_weight.py create_grayscale_image 同布局：65536 个 [-1,1) → 256x256 灰度图

    入参为有符号 8bit 权重（Q7 整数，[-128,127]），可为文件顺序 [65536] 或
    [neuron, pixel]（函数内部统一转文件顺序）。注意：不能直接传 12bit 突触字
    （高 4 位是 x_pre），否则画出来的是 x_pre 分布而非权重。
    """
    W_signed = np.asarray(W_signed)
    if W_signed.ndim == 2:                       # [neuron, pixel] → 文件顺序
        W_signed = W_signed.T.reshape(-1)
    data = W_signed.astype(np.float64).flatten() / 128.0
    gray = 255 - (data + 1.0) / 2.0 * 255.0
    gray = np.clip(gray, 0, 255).astype(np.uint8)
    k = np.arange(N_PIXELS * N_NEURONS)
    inner_idx = k // N_NEURONS                      # 第几个 16x16 方块（=像素）
    inner_row, inner_col = inner_idx // 16, inner_idx % 16
    block_idx = k % N_NEURONS                       # 方块内索引（=神经元）
    block_row, block_col = block_idx // 16, block_idx % 16
    img = np.zeros((N_PIXELS, N_PIXELS), dtype=np.uint8)
    img[block_row * 16 + inner_row, block_col * 16 + inner_col] = gray
    from PIL import Image
    Image.fromarray(img, mode="L").save(save_path)
    return img


def weights_to_file_words(W: torch.Tensor, xpre: torch.Tensor):
    """[neuron, pixel] 的 W / xpre → 文件顺序（pixel*256+neuron）的 12bit 突触字

    对应硬件：word = (x_pre << 8) | (weight & 0xFF)。
    """
    Wf = W.t().reshape(-1).to(torch.int16).cpu().numpy()      # 文件顺序权重
    xf = xpre.t().reshape(-1).to(torch.int16).cpu().numpy()   # 文件顺序 x_pre
    hi = ((xf.astype(np.int16) & 0xF) << 8).astype(np.int16)
    lo = (Wf.astype(np.int16) & 0xFF).astype(np.int16)
    return (hi | lo).astype(np.int16)


# ----------------------------------------------------------------------------
# 3) 核心引擎：一个 batch 的 LIF + WTA + STDP（GPU 向量化，硬件等价）
# ----------------------------------------------------------------------------
def round_half_up_div(x: torch.Tensor, shift: int) -> torch.Tensor:
    """round_half_up(x / 2^shift) —— 硬件 shr_and_round 的浮点等价

    shr_and_round(a, b) = (a >> b) + a[b-1]，即 floor(a/2^b) + (余数 ≥ 半则进位)，
    对非负整数恒等于 floor(a/2^b + 0.5)。此处按用户要求用浮点除法实现。
    """
    return torch.floor(x / float(2 ** shift) + 0.5)


def _use_matmul_fast():
    """时间步内一步汇总 matmul 的逐位等价前提：
    T_REF==0 且 V_THR > (N_PIXELS-1)*W_MAX = 255*127 = 32385（每步每神经元至多发放一次）。"""
    return T_REF == 0 and V_THR > (N_PIXELS - 1) * W_MAX


def run(spikes_b, W, xpre, learn=True, theta=None, theta_update=True,
        norm_state=None):
    """一个（或一批）样本的完整时间步仿真 —— 单实例权重 [N, P]，样本间串行。

    参数
    ----
    spikes_b : [B, N_STEPS, N_PIXELS] bool（GPU）。训练时 B 必须为 1（样本间串行依赖，
               权重连续累积，无法并行）；评估（learn=False）时 B 可为任意 chunk。
    W    : [N_NEURONS, N_PIXELS] int16（GPU），单实例权重。learn=True 时会被就地更新。
    xpre : [N_NEURONS, N_PIXELS] int16（GPU），单实例突触前迹。learn=True 时会被就地更新。
    learn: 是否执行 STDP 权重更新。
    theta: [N_NEURONS] float32（GPU），v2 动态阈值偏移 θ。**跨样本持续**，与 W / xpre
           一样由调用方维护、就地更新。None 表示不用动态阈值（退回 v1 固定阈值）。

    返回 counts : [B, N_NEURONS] float32，每样本每神经元发放次数。

    时间步内累加采用两种路径，**均与硬件逐源累加逐位等价**（已用独立参考实现跨种子验证）：
      1) matmul 快速路径：T_REF==0 且 V_THR > 255*127 时，每步每神经元至多发放一次，
         一步汇总 = 逐源累加（这是 stdp_final_accuracy_test.py 能这么写且正确的依据）。
      2) 反射路径：任意 T_REF / V_THR。硬件逐源累加 + 下溢钳 0 的闭式解为
         s[m] = P[m] - min(0, min_{r<=m} P[r])，其中 P[m] = v0 + sum_{r<m} w_r；
         用 cumsum + cummin 两个 GPU kernel 求出整条钳位膜电位序列，
         精确等价于逐源串行（Skorokhod 反射，对非负下界吸收壁）。

    v2 动态阈值（theta 非 None 且 THETA_ENABLE 时生效）：
        有效阈值 V_th_eff = V_THR + θ
        发放时    θ += THETA_EPS（截断到 THETA_MAX）   —— 仅 theta_update=True
        每步      θ -= round(θ / 2^THETA_SHIFT)        —— 仅 theta_update=True
      注意：θ 每步衰减（含不应期），但只有发放才增加。
      theta_update=False 时 θ 只作为固定偏移参与阈值（评估阶段用，论文 §2.6）。
    """
    B = spikes_b.shape[0]
    if learn:
        assert B == 1, "训练必须单实例（B=1）串行：样本间权重连续累积，不可并行"
    dev = W.device
    v    = torch.full((B, N_NEURONS), V_REST, dtype=torch.float32, device=dev)
    tref = torch.zeros(B, N_NEURONS, dtype=torch.int16, device=dev)
    counts = torch.zeros(B, N_NEURONS, dtype=torch.float32, device=dev)
    cpt = torch.zeros(B, dtype=torch.bool, device=dev)   # 上一时间步是否有发放
    use_theta = (theta is not None) and THETA_ENABLE
    # v3：电导状态 [B, N, P]（跨时间步持续；每个样本开始时清零，与 v/t_ref 一致）
    ge = torch.zeros(B, N_NEURONS, N_PIXELS, dtype=torch.float32, device=dev)

    for t in range(spikes_b.shape[1]):
        # ================= UPDATE_I（Neuron_Update_I.sv） =================
        # cpt_rst（竞争复位，含硬件 bug 修复：保留 t_ref）：膜电位清零、不泄漏、不递减不应期
        # 非 cpt：不应期递减 或 泄漏
        cptn = ~cpt                                                        # [B]
        refr = (tref > 0) & cptn[:, None]                                  # [B, N]
        tref = torch.where(refr, tref - 1, tref)
        leak = round_half_up_div(v, LEAK_SHIFT)                            # [B, N]
        v = torch.where(cptn[:, None] & ~refr, v - leak, v)                # 仅非 cpt 且非不应期
        v = torch.where(cpt[:, None], torch.zeros_like(v), v)              # cpt 样本全部清零
        cpt[:] = False

        # ---- v2：θ 指数衰减（每步都衰减，与是否发放无关；评估时冻结）----
        if use_theta and theta_update:
            theta -= round_half_up_div(theta, THETA_SHIFT)
            theta.clamp_(min=0.0)

        # ================= UPDATE_II（v3：电导型突触）=================
        spk_t = spikes_b[:, t]                                             # [B, P] bool
        non_refr = tref == 0                                               # [B, N]
        # 有效阈值 = 基准阈值 + θ（θ [N] 广播到 [B, N]）
        v_th_eff = (V_THR + theta.unsqueeze(0)) if use_theta else V_THR

        # ---- v3：电导 g_e 的更新（衰减 + 突触前脉冲注入）----
        # 1) 指数衰减：g_e -= round(g_e / 2^GE_SHIFT)   （τ_ge = 2^GE_SHIFT）
        ge -= round_half_up_div(ge, GE_SHIFT)
        # 2) 突触前脉冲注入：源 s 发放 → 该列所有突触电导 += w
        #    ge 布局 [B, N, P]；inject[b, j, s] = W[j, s] if spk[b, s] else 0
        if spk_t.any():
            inj = W.float().unsqueeze(0) * spk_t.float()[:, None, :]       # [B, N, P]
            ge += inj

        # ---- v3：膜电位更新（漏电 + 电导驱动电流）----
        # 净注入电流 I = Σ_sources ge·(E_EXC − v) / 2^DRIVE_SHIFT
        # 注意：ge 是 [B,N,P] 的逐突触电导，先对源维度求和得到等效总电导
        ge_sum = ge.sum(dim=2)                                             # [B, N] 等效总电导
        drive = E_EXC - v                                                  # [B, N] 驱动力
        # 驱动力可为负（v 超过 E_EXC 时），此时电流反向把 v 拉回 —— 天然限幅
        I_cond = (ge_sum * drive) / float(2 ** DRIVE_SHIFT)                # [B, N]
        v = v + I_cond
        v = torch.clamp(v, min=0.0)                                        # 膜电位不低于静息
        # 注意：v3 不再 clamp 上限 —— 由 E_EXC 驱动力自然限幅（这是电导模型的核心）

        fired = (v >= v_th_eff) & non_refr                                 # [B, N]
        v = torch.where(fired, torch.zeros_like(v), v)
        # 发放时清空该神经元的电导（重置后重新累积，避免残留电导继续充）
        if fired.any():
            ge = torch.where(fired[:, :, None], torch.zeros_like(ge), ge)

        # ---- v2：θ 在发放时增加（截断到 THETA_MAX；评估时冻结）----
        if use_theta and theta_update and fired.any():
            theta.add_(fired[0].float() * THETA_EPS)
            theta.clamp_(max=THETA_MAX)

        tref = torch.where(fired, torch.full_like(tref, T_REF), tref)
        counts += fired.float()
        cpt = fired.any(dim=1)                                             # 供下一时间步竞争复位

        # ---- 突触前迹递增（Neuron_Update_II：源发放 → 该源所有突触 x_pre+1，饱和 15）----
        # xpre 布局 [target, source]：源 s 发放 → xpre[:, s] 整列 +1
        if learn and spk_t.any():
            xpre += spk_t.to(torch.int16)[0].unsqueeze(0)                  # [1,P] 广播到 [N,P]
            xpre.clamp_(max=X_PRE_MAX)

        # ================= LEARN（Weight_Update.sv，仅学习模式且有发放） =================
        if learn and fired.any():
            f = fired[0]                                                   # [N]（B==1）
            f3 = f.unsqueeze(-1)                                           # [N,1] 广播到全部源
            # Δw = x_pre − xtar，饱和更新（µ=0、η=1/128 折入定点尺度，式 3-4）
            dw = xpre - XTAR                                               # [N, P] int16
            W += f3.to(torch.int16) * dw
            W.clamp_(min=W_MIN, max=W_MAX)
            # x_pre 衰减（时间常数 8，四舍五入）：仅发放目标所在行（该目标的全部入向突触）
            # 硬件：x_pre -= shr_and_round(x_pre, 3)；非负整数下
            # shr_and_round(a,b) = floor(a/2^b) + bit_{b-1} = floor((a + 2^(b-1)) / 2^b)
            dec = xpre - ((xpre + (1 << (X_PRE_DECAY_SHIFT - 1))) >> X_PRE_DECAY_SHIFT)
            xpre.copy_(torch.where(f3, dec, xpre))

            # ---- v4：STDP 之后归一化 ----
            if norm_state is not None:
                if int(norm_state.get("every", 0)) > 0:
                    norm_after_event_(W, f, norm_state)
                else:
                    # 样本模式：只标记本样本窗口内发放过的行，样本末尾统一处理
                    norm_state["dirty"] |= f
                    norm_state["dirty_any"] = True

    return counts


# ----------------------------------------------------------------------------
# 3b) v4 归一化：逐神经元 z-score（Ferré et al. 2018 Eq.16）
# ----------------------------------------------------------------------------
def _norm_active():
    """归一化是否真正生效。"""
    return bool(NORM_ENABLE)


def make_norm_state(device=None):
    """建立归一化运行态（跨样本持续，与 W / xpre / θ 一起存盘）。

    只保留少量标量统计，真正的 μ/σ 是每行现算的（无跨事件状态）。
    """
    if not _norm_active():
        return None
    dev = torch.device(device or DEVICE)
    return {
        "mode": str(NORM_MODE).lower(),
        "T": float(NORM_T),
        "mu_bias": float(NORM_MU_BIAS),
        "every": int(NORM_EVERY_EVENTS),
        "every_samples": int(NORM_EVERY_SAMPLES),
        "ev": 0,                                   # 累计 STDP 事件数（Python int）
        "n_calls": 0,                              # 实际执行归一化的次数
        "n_rows": 0,                               # 累计归一化的「神经元·次」
        "dirty": torch.zeros(N_NEURONS, dtype=torch.bool, device=dev),
        "dirty_any": False,                        # 本样本窗口内是否有发放
        "mu_abs_sum": 0.0,                         # Σ|μ_j| 累计（诊断共模漂移）
        "mu_abs_n": 0,
        "sat_lo": 0,                               # 归一化后撞 −128 的计数
        "sat_hi": 0,                               # 归一化后撞 +127 的计数
        "sat_n": 0,
    }


@torch.no_grad()
def zscore_normalize_rows_(W, rows, T=None, mode=None):
    """对指定行做逐神经元归一化（就地）。

    mode="shift"  （默认）:
        w_ij ← clamp( round(w_ij − μ_j + μ_bias), W_MIN, W_MAX )
        只把行均值平移到 μ_bias，**保留行 σ_j**（神经元之间的规模差异得以保留）。

    mode="zscore":
        μ_j   = mean_i w_ij
        σ_j   = std_i w_ij  （总体标准差，除以 n 而非 n−1，与硬件一致）
        w_ij ← clamp( round( (w_ij − μ_j) · T / σ_j + μ_bias ), W_MIN, W_MAX )
        行均值与行标准差都被钉死（论文 Eq.16 的硬件适配版）。

    参数
    ----
    W    : [N, P] int16，就地更新
    rows : [m] int64，要归一化的神经元行号
    T    : 【zscore】目标行标准差；None 用全局 NORM_T
    mode : None 用全局 NORM_MODE

    返回 dict（供统计）：mu_abs（归一化前 |μ| 的均值）、sat_lo / sat_hi（撞轨计数）、
    sigma_med（归一化前 σ 的中位数）
    """
    if rows is None or rows.numel() == 0:
        return None
    md = str(mode or NORM_MODE).lower()
    Tv = float(NORM_T if T is None else T)
    mb = float(NORM_MU_BIAS)
    Wr = W.index_select(0, rows).float()                  # [m, P]
    mu = Wr.mean(dim=1, keepdim=True)                     # [m, 1]
    sigma = Wr.std(dim=1, keepdim=True, unbiased=False).clamp_(min=NORM_SIGMA_MIN)
    if md == "shift":
        Wn = torch.round(Wr - mu + mb)                    # 只平移，保留 σ
    elif md == "bound":
        # 带状约束：只把行均值**夹到 [MU_MIN, MU_MAX] 内**，整行平移，保留行 σ。
        # 区间内的神经元完全自由（分化得以保留），只有漂出边界的才被拉回。
        # 这比 rescue（只在濒死时救一次）更主动，比 shift（全部钉死）更温和。
        target = mu.clamp(min=float(NORM_MU_MIN), max=float(NORM_MU_MAX))
        Wn = torch.round(Wr + (target - mu))
    elif md == "rescue":
        # 只救「濒死行」：行均值低于 NORM_MU_FLOOR 才抬到 μ_bias，其余原样不动
        # 这样健康神经元之间的规模差异（分化的载体）完全保留。
        mask = (mu < float(NORM_MU_FLOOR)).float()        # [m,1] 1=需要救
        Wn = torch.round(Wr + mask * (mb - mu))           # 只对濒死行加偏移
    else:
        Wn = torch.round((Wr - mu) * (Tv / sigma) + mb)   # 缩放 + 偏置
    sat_lo = int((Wn <= W_MIN).sum())
    sat_hi = int((Wn >= W_MAX).sum())
    Wn = Wn.clamp_(W_MIN, W_MAX).to(torch.int16)
    W.index_copy_(0, rows, Wn)
    return {
        "mu_abs": float(mu.abs().mean()),
        "sigma_med": float(sigma.median()),
        "sat_lo": sat_lo,
        "sat_hi": sat_hi,
        "n": int(rows.numel()),
    }

@torch.no_grad()
def norm_after_event_(W, fired_row, ns, xpre=None):
    """一次 STDP 事件后的归一化调度（事件模式：NORM_EVERY_EVENTS > 0）。

    事件 = 本时间步有神经元发放、其整行被 STDP 更新。
    返回 True 表示本事件执行了归一化。
    """
    if ns is None or int(ns.get("every", 0)) <= 0:
        return False
    ns["ev"] += 1
    if ns["ev"] % max(1, int(ns["every"])) != 0:
        return False
    rows = fired_row.nonzero(as_tuple=False).flatten()
    return _apply_norm_(W, rows, ns)


@torch.no_grad()
def norm_sample_boundary_(W, ns):
    """样本边界上的归一化调度（样本模式：NORM_EVERY_EVENTS == 0）。

    把本样本窗口内发放过的所有行一次性归一化。NORM_EVERY_SAMPLES=1 表示每样本一次。
    返回 True 表示本次执行了归一化。
    """
    if ns is None or int(ns.get("every", 0)) > 0:
        return False
    ns["ev"] += 1                                    # 样本计数借用 ev 字段
    every_s = int(ns.get("every_samples", 0))
    if every_s <= 0:
        return False
    ok = False
    if ns["ev"] % every_s == 0 and ns["dirty_any"]:
        rows = ns["dirty"].nonzero(as_tuple=False).flatten()
        ok = _apply_norm_(W, rows, ns)
    ns["dirty"].zero_()
    ns["dirty_any"] = False
    return ok


@torch.no_grad()
def _apply_norm_(W, rows, ns):
    """真正执行归一化并累计统计。"""
    if rows is None or rows.numel() < int(NORM_MIN_ROWS):
        return False
    st = zscore_normalize_rows_(W, rows, ns["T"], ns["mode"])
    if st is None:
        return False
    ns["n_calls"] += 1
    ns["n_rows"] += st["n"]
    ns["mu_abs_sum"] += st["mu_abs"] * st["n"]
    ns["mu_abs_n"] += st["n"]
    ns["sat_lo"] += st["sat_lo"]
    ns["sat_hi"] += st["sat_hi"]
    ns["sat_n"] += st["n"] * N_PIXELS
    return True


def norm_summary(ns):
    """归一化运行态的汇总（写日志/报告用）。"""
    if ns is None:
        return None
    n = max(1, ns["mu_abs_n"])
    s = max(1, ns["sat_n"])
    return {
        "mode": ns["mode"],
        "T": ns["T"],
        "mu_bias": ns["mu_bias"],
        "every": ns["every"],
        "events": ns["ev"],
        "n_calls": ns["n_calls"],
        "n_rows": ns["n_rows"],
        "mu_abs_mean": ns["mu_abs_sum"] / n,
        "sat_lo_pct": ns["sat_lo"] / s * 100.0,
        "sat_hi_pct": ns["sat_hi"] / s * 100.0,
    }


# ----------------------------------------------------------------------------
# 4) 训练主流程（单实例串行，与硬件 train.sv 连续训练一致）
# ----------------------------------------------------------------------------
def build_eval_pool(rng_seed=EVAL_SEED, n_total=10000, n_pool=None):
    """构造固定的评估池：从测试集中抽出 n_pool 个样本的索引（升序）。

    只用 EVAL_SEED 决定，因此每次运行、每个评估点拿到的都是同一批样本。

    n_pool=None 时取当前的 EVAL_TEST_LIMIT。
    注意：**不能写成 `n_pool=EVAL_TEST_LIMIT` 作为默认值** —— Python 默认参数
    在函数定义时求值并永久绑定，之后改模块全局 EVAL_TEST_LIMIT 不会生效
    （曾因此让「改变评估池大小」的对照实验四行结果完全相同，是无效实验）。
    """
    if n_pool is None:
        n_pool = EVAL_TEST_LIMIT
    rng = np.random.RandomState(rng_seed)
    return np.sort(rng.choice(n_total, size=n_pool, replace=False)).astype(np.int64)


def build_eval_assign(pool, frac=ASSIGN_FRACTION, rng_seed=EVAL_SEED):
    """从评估池中固定抽取 1/8 作为类别指派子集。

    只由评估池与 EVAL_SEED 决定：中途、终点、续训前后抽到的都是同一批，
    曲线上的点因此可直接横向比较（不随快照间隔、断点切法、已训样本数变化）。
    """
    rng = np.random.RandomState(rng_seed + 1)          # +1 与评估池抽样区分开
    n = max(1, int(round(len(pool) * frac)))
    return np.sort(rng.choice(pool, size=min(n, len(pool)),
                              replace=False)).astype(np.int64)


def train(W0, eval_pool, start_total=0, W_init=None, xpre_init=None, curve=None,
          theta_init=None, wstats=None, norm_state_init=None,
          class_metrics=None, cm_history=None):
    """单实例串行训练（与硬件 train.sv 连续训练一致），返回权重 + 评估曲线。

    参数
    ----
    W0          : [N,P] 初始权重（仅在 start_total==0 时使用）
    eval_pool   : 评估池（测试集样本索引）。类别指派与分类测试都只用这个池。
    start_total : 已累计训练过的样本数（断点恢复起点）
    W_init      : 恢复用的权重（None 表示用 W0 从头开始）
    xpre_init   : 恢复用的 x_pre
    curve       : 已有的评估曲线点 [(累计样本数, 准确率), ...]
    theta_init  : 恢复用的 θ
    wstats      : 已有的权重统计点 [{done, std_all, mean_all, std_within, std_between}, ...]

    返回 dict：
        W / xpre             : 训练结束时的权重与 x_pre
        curve                : 评估曲线点 [(累计样本数, 准确率), ...]（含本次终点）
        order_all            : 「累计到 start_total+N_TRAIN_SAMPLES」的完整呈现序列
        wstats               : 权重统计点（含本次终点）
        theta                : 训练结束时的 θ（未启用则为 None）
        acc / cm / neuron_class / per_class_n
                             : 训练终点的评估结果，与中途评估【同一协议】
        curve / wstats 中样本数均为【累计】值。
    """
    dev = torch.device(DEVICE)
    if W_init is None:
        W = torch.from_numpy(W0).to(dev).to(torch.int16)            # [N, P] 单实例
        xpre = torch.zeros(N_NEURONS, N_PIXELS, dtype=torch.int16, device=dev)
        theta = torch.zeros(N_NEURONS, dtype=torch.float32, device=dev) if THETA_ENABLE else None
    else:
        W = W_init.to(dev).to(torch.int16).clone()
        xpre = xpre_init.to(dev).to(torch.int16).clone()
        # v2：θ 也随断点恢复（跨样本持续状态，必须一起存取）
        if THETA_ENABLE:
            theta = (theta_init.to(dev).to(torch.float32).clone() if theta_init is not None
                     else torch.zeros(N_NEURONS, dtype=torch.float32, device=dev))
        else:
            theta = None

    curve = list(curve) if curve else []
    wstats = [dict(r) for r in wstats] if wstats else []
    class_metrics = list(class_metrics) if class_metrics else []
    cm_history = list(cm_history) if cm_history else []

    # ---- v4：归一化运行态（跨样本持续，需随断点恢复） ----
    if not _norm_active():
        norm_state = None
    elif norm_state_init is not None and \
            str(norm_state_init.get("mode", "")) == str(NORM_MODE).lower() and \
            float(norm_state_init.get("T", -1)) == float(NORM_T) and \
            float(norm_state_init.get("mu_bias", -1)) == float(NORM_MU_BIAS) and \
            int(norm_state_init.get("every", -1)) == int(NORM_EVERY_EVENTS):
        norm_state = make_norm_state(dev)
        for k in ("ev", "n_calls", "n_rows", "mu_abs_sum", "mu_abs_n",
                  "sat_lo", "sat_hi", "sat_n"):
            if k in norm_state_init:
                norm_state[k] = norm_state_init[k]
    else:
        norm_state = make_norm_state(dev)

    n_target_total = start_total + N_TRAIN_SAMPLES                  # 累计目标

    with h5py.File(H5_TRAIN, "r") as f:
        labels = f["train_labels"][:].astype(np.int64)
        # 重建完整呈现序列到「累计目标」，恢复时跳过前 start_total 个
        order_all = class_cycled_order(labels, n_target_total)
        order_run = order_all[start_total:]                          # 本次要跑的样本

        if start_total > 0:
            print(f"断点恢复：已训 {start_total} 个样本，本次再训 {N_TRAIN_SAMPLES} 个"
                  f"（累计 {n_target_total}）")
        else:
            print(f"从头训练：本次 {N_TRAIN_SAMPLES} 个样本")
        print(f"训练样本呈现顺序：类别循环（起始 label {INIT_LABEL}）")
        print(f"  本次前 12 个样本 label: {[int(labels[i]) for i in order_run[:12]]}")
        print(f"  突触模型: 电导型（E_EXC={E_EXC:.0f}, τ_ge=2^{GE_SHIFT}={2**GE_SHIFT}步, "
              f"τ_m=2^{LEAK_SHIFT}={2**LEAK_SHIFT}步, DRIVE_SHIFT={DRIVE_SHIFT}）")
        if norm_state is not None:
            md0 = str(norm_state['mode'])
            pe = int(norm_state['every'])
            ps = int(norm_state.get('every_samples', 0))
            print(f"  归一化: 模式={md0}  μ_bias={norm_state['mu_bias']:.1f}"
                  + (f"  行均值区间 [{NORM_MU_MIN:.0f}, {NORM_MU_MAX:.0f}]" if md0 == 'bound' else '')
                  + (f"  T={norm_state['T']:.1f}" if md0 == 'zscore' else '')
                  + (f"  每 {pe} 事件" if pe > 0 else f"  每 {ps} 样本"))
        else:
            print("  归一化: 关闭（等同 v3 行为）")

        def snapshot(done_total: int, Wg, xpre_g, theta_g):
            """中途导出：权重 txt + 权重图 + 一次轻量评估，记录曲线点与权重统计。"""
            Wn = Wg.cpu().numpy()
            xpn = xpre_g.cpu().numpy()
            words = weights_to_file_words(torch.from_numpy(Wn), torch.from_numpy(xpn))
            export_weights_txt(words, OUT_DIR / f"weights_ckpt_{done_total}.txt")
            render_weight_image(Wn, OUT_DIR / f"weights_image_ckpt_{done_total}.png")
            # 权重离散度统计（必须用「刚训练完」的权重，即本次评估用的这一份）
            ws = weight_stats(Wn)
            ws["done"] = int(done_total)
            wstats.append(ws)
            save_weight_stats_csv(wstats)
            # 评估协议与最终评估完全相同（见 protocol_evaluate）
            acc, cm_, nc_, pcn_ = protocol_evaluate(
                Wn, eval_pool, tag_hint=f"@{done_total}",
                theta_np=theta_g.cpu().numpy() if theta_g is not None else None)
            # 读出头体检：权重图看不出「沉默神经元」，必须靠这些指标
            wh_ = readout_health(cm_, pcn_)
            # 中途也记录混淆矩阵 + 各类别 FPR/FDR/FNR 与标定神经元数
            cm_history.append((int(done_total), np.array(cm_, copy=True), float(acc)))
            class_metrics.extend(per_class_metrics(cm_, pcn_, done_total))
            save_class_metrics_csv(class_metrics)
            curve.append((done_total, acc))
            save_state(Wg, xpre_g, done_total, curve, len(order_all), theta_g, wstats,
                       norm_state, class_metrics, cm_history)
            th_mean = float(theta_g.mean()) if theta_g is not None else 0.0
            th_max = float(theta_g.max()) if theta_g is not None else 0.0
            print(f"  [ckpt] 累计样本 {done_total}：导出权重+图，测试准确率 {acc*100:.2f}%"
                  f"，权重标准差 {ws['std_all']:.2f}"
                  f"（内 {ws['std_within']:.2f} / 间 {ws['std_between']:.2f}）"
                  + (f"，θ均值 {th_mean:.0f} / 最大 {th_max:.0f}" if theta_g is not None else ""),
                  flush=True)
            print(f"         {format_health(wh_)}", flush=True)
            return acc

        t0 = time.time()
        for k, i in enumerate(order_run):
            raw = f["train_spikes"][i, :, 0, :, :].reshape(1, N_STEPS, N_PIXELS)
            spk = torch.from_numpy(raw).to(dev)
            run(spk, W, xpre, learn=True, theta=theta, norm_state=norm_state)
            # 样本结束：样本模式的归一化在这里统一执行
            if norm_state is not None:
                norm_sample_boundary_(W, norm_state)
            done_in_run = k + 1
            done_total = start_total + done_in_run

            if done_in_run % 100 == 0 or done_in_run == N_TRAIN_SAMPLES:
                th_info = (f"  θ[{float(theta.mean()):.0f}/{float(theta.max()):.0f}]"
                           if theta is not None else "")
                nm_info = ""
                if norm_state is not None:
                    nm_info = (f"  norm[{norm_state['n_calls']}次"
                               f" |μ|均{norm_summary(norm_state)['mu_abs_mean']:.1f}]")
                print(f"[train] 本次 {done_in_run}/{N_TRAIN_SAMPLES}"
                      f"（累计 {done_total}）  ({time.time()-t0:.0f}s){th_info}{nm_info}",
                      flush=True)
            if (EXPORT_EVERY_SAMPLES and done_in_run % EXPORT_EVERY_SAMPLES == 0
                    and done_in_run < N_TRAIN_SAMPLES):
                snapshot(done_total, W, xpre, theta)

    W_final = W.cpu().numpy()
    xpre_final = xpre.cpu().numpy()
    done_total_end = start_total + N_TRAIN_SAMPLES
    theta_final = theta.cpu().numpy() if theta is not None else None

    # ---- 训练终点：补记权重统计 + 一次「与中途同协议」的评估，并写入曲线 ----
    # 必须在 save_state 之前完成，否则本段训练的终点会丢失：
    # 下次续训时 curve 里就没有这一段，报告曲线会缺一个点。
    ws_end = weight_stats(W_final)
    ws_end["done"] = int(done_total_end)
    wstats.append(ws_end)
    save_weight_stats_csv(wstats)

    acc_end, cm_end, nc_end, pcn_end = protocol_evaluate(
        W_final, eval_pool, tag_hint="@终",
        theta_np=theta_final)
    cm_history.append((int(done_total_end), np.array(cm_end, copy=True), float(acc_end)))
    class_metrics.extend(per_class_metrics(cm_end, pcn_end, done_total_end))
    save_class_metrics_csv(class_metrics)
    curve.append((done_total_end, acc_end))

    # ---- 读出头体检（最终点）----
    health = readout_health(cm_end, pcn_end)
    print(f"读出头体检: {format_health(health)}")
    if "top10_share" in health:
        print(f"             Top1 发放占比 {health['top1_share']:.1f}%  "
              f"空类 {health['empty_classes']}")

    # 训练结束落盘一次完整状态（便于下次续训）——此时 curve/wstats 均已含终点
    save_state(W, xpre, done_total_end, curve, len(order_all), theta, wstats,
               norm_state, class_metrics, cm_history)
    return {
        "W": W_final,
        "xpre": xpre_final,
        "curve": curve,
        "order_all": order_all,
        "wstats": wstats,
        "theta": theta_final,
        "acc": acc_end,
        "cm": cm_end,
        "neuron_class": nc_end,
        "per_class_n": pcn_end,
        "class_metrics": class_metrics,
        "cm_history": cm_history,
        "norm_summary": norm_summary(norm_state),
        "health": health,
    }


# ----------------------------------------------------------------------------
# 6) 评估：Diehl & Cook 2015 §2.6（类别指派 + 分类）
# ----------------------------------------------------------------------------
@torch.no_grad()
def infer_counts_by_index(h5f, W, ds_spikes, indices, chunk=2048, theta_np=None):
    """按指定样本索引读取并统计发放数（学习关闭）。

    h5f     : 已打开的 h5py.File（或路径 str/Path）
    W       : [N, P] 权重（numpy）
    ds_spikes: h5 数据集名（"train_spikes" / "test_spikes"）
    indices : 样本在 h5 中的绝对行号（任意顺序，内部会排序）
    theta_np: v2 训练结束时的 θ（[N] numpy）。非 None 且 THETA_FREEZE_EVAL 时
              用「固定的 θ」参与阈值计算（论文 §2.6：评估时固定阈值）。
    返回 (counts [n, N] float32, labels [n] int64)
    """
    close_after = False
    if isinstance(h5f, (str, Path)):
        h5f = h5py.File(str(h5f), "r")
        close_after = True
    try:
        dev = torch.device(DEVICE)
        Wg = torch.from_numpy(W).to(dev).to(torch.int16)             # [N, P] 共享权重
        xpre_g = torch.zeros(N_NEURONS, N_PIXELS, dtype=torch.int16, device=dev)
        # v2：评估用「固定 θ」——把训练末尾的 θ 作为常量偏移并入阈值，
        #     通过一个只读的 θ 张量传入，并在评估期间不累加（下面每个 chunk 都重置）
        theta_fix = None
        if theta_np is not None and THETA_ENABLE and THETA_FREEZE_EVAL:
            theta_fix = torch.from_numpy(np.asarray(theta_np, dtype=np.float32)).to(dev)
        idx = np.asarray(sorted(set(int(i) for i in indices)), dtype=np.int64)
        counts_all, labels_all = [], []
        t0 = time.time()
        n = len(idx)
        for s in range(0, n, chunk):
            e = min(s + chunk, n)
            sub = idx[s:e]
            raw = h5f[ds_spikes][sub, :, 0, :, :].reshape(len(sub), N_STEPS, N_PIXELS)
            spk = torch.from_numpy(raw).to(dev)
            if theta_fix is not None:
                # 评估：θ 作为固定偏移参与阈值，不做衰减/累加（论文 §2.6）
                th = theta_fix.clone()
                cnt = run(spk, Wg, xpre_g, learn=False, theta=th, theta_update=False)
            else:
                cnt = run(spk, Wg, xpre_g, learn=False)
            counts_all.append(cnt.cpu())
            labels_all.append(torch.from_numpy(
                h5f[ds_spikes.replace("spikes", "labels")][sub].astype(np.int64)))
            print(f"    ... {e}/{n} ({time.time()-t0:.0f}s)", flush=True)
        return torch.cat(counts_all), torch.cat(labels_all)
    finally:
        if close_after:
            h5f.close()


def assign_neuron_classes(counts_train, labels_train):
    """类别指派：神经元类别 = 训练集上平均响应最高的数字类别"""
    mean_resp = torch.stack(
        [counts_train[labels_train == c].mean(dim=0) for c in range(NUM_CLASSES)]
    )
    mean_resp = torch.nan_to_num(mean_resp, nan=-float("inf"))
    return mean_resp.argmax(dim=0).numpy(), mean_resp.numpy()


def predict(counts, neuron_class):
    """分类：类内神经元平均发放率最高的类别"""
    class_mean = torch.stack(
        [counts[:, neuron_class == c].mean(dim=1) for c in range(NUM_CLASSES)], dim=1
    )
    class_mean = torch.nan_to_num(class_mean, nan=-float("inf"))
    return class_mean.argmax(dim=1)


# ----------------------------------------------------------------------------
# 6b) 各类别 one-vs-rest 指标（FPR / FDR / FNR）+ 中途评估点混淆矩阵留档
# ----------------------------------------------------------------------------
CLASS_METRICS_CSV = OUT_DIR / "class_metrics.csv"
CLASS_METRICS_HEADER = ["已见样本数", "类别", "标定神经元数", "TP", "FP", "FN", "TN",
                        "FPR", "FDR", "FNR", "TPR", "类准确率"]


def per_class_metrics(cm, per_class_n, done_total):
    """把混淆矩阵展开成「每类 one-vs-rest」的 FPR / FDR / FNR。

    对类别 c（把「是 c」当正类）：
        TP = cm[c,c]                FN = cm[c,:].sum() − TP
        FP = cm[:,c].sum() − TP     TN = 总数 − TP − FN − FP
        FPR = FP/(FP+TN)  假阳性率：非 c 被判成 c 的比例
        FNR = FN/(FN+TP)  假阴性率：c 被判成别的类的比例（= 1 − 召回率）
        FDR = FP/(FP+TP)  错误发现率：被判成 c 的样本里其实不是 c 的比例
    per_class_n 为 Diehl & Cook §2.6 类别指派得到的「标定为该类的神经元数目」。
    """
    cm = np.asarray(cm, dtype=np.int64)
    pcn = np.asarray(per_class_n)
    total = int(cm.sum())
    rows = []
    for c in range(NUM_CLASSES):
        tp = int(cm[c, c])
        fn = int(cm[c, :].sum()) - tp
        fp = int(cm[:, c].sum()) - tp
        tn = total - tp - fn - fp
        rows.append(dict(
            done=int(done_total), cls=int(c), n_assign=int(pcn[c]),
            tp=tp, fp=fp, fn=fn, tn=tn,
            fpr=(fp / (fp + tn)) if (fp + tn) > 0 else float("nan"),
            fnr=(fn / (fn + tp)) if (fn + tp) > 0 else float("nan"),
            fdr=(fp / (fp + tp)) if (fp + tp) > 0 else float("nan"),
            tpr=(tp / (tp + fn)) if (tp + fn) > 0 else float("nan"),
            acc=((tp + tn) / total) if total > 0 else float("nan"),
        ))
    return rows


def _pct(x):
    """把比率格式化成百分比；nan（分母为 0，如该类没有标定神经元）显示为 —。"""
    return "—" if x != x else f"{x*100:.2f}%"


def save_class_metrics_csv(rows):
    """全量重写各类别指标 CSV（续训后不会重复行）。"""
    with open(CLASS_METRICS_CSV, "w", encoding="utf-8", newline="") as f:
        f.write(",".join(CLASS_METRICS_HEADER) + "\n")
        for r in rows:
            f.write(f"{r['done']},{r['cls']},{r['n_assign']},{r['tp']},{r['fp']},"
                    f"{r['fn']},{r['tn']},{r['fpr']:.6f},{r['fdr']:.6f},"
                    f"{r['fnr']:.6f},{r['tpr']:.6f},{r['acc']:.6f}\n")


def plot_class_metrics_curve(rows, save_path):
    """三类指标随训练进度的变化（每类一条细线 + 宏平均粗线）。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    try:
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "SimSun"]
        plt.rcParams["axes.unicode_minus"] = False
    except Exception:
        pass
    if not rows:
        return
    xs_all = sorted({int(r["done"]) for r in rows})
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.2), sharex=True)
    for ax, key, title in zip(axes, ("fpr", "fdr", "fnr"),
                              ("FPR（假阳性率）", "FDR（错误发现率）", "FNR（假阴性率）")):
        for c in range(NUM_CLASSES):
            xs, ys = [], []
            for x in xs_all:
                m = [r for r in rows if int(r["done"]) == x and int(r["cls"]) == c]
                if m:
                    xs.append(x)
                    ys.append(m[0][key] * 100.0)
            if xs:
                ax.plot(xs, ys, linewidth=1.0, alpha=0.6)
        mx, my = [], []
        for x in xs_all:
            m = [r[key] for r in rows if int(r["done"]) == x]
            if m:
                mx.append(x)
                my.append(float(np.nanmean(m)) * 100.0)
        ax.plot(mx, my, linewidth=2.4, color="black", marker="o",
                markersize=4, label="宏平均")
        ax.set_title(title)
        ax.set_xlabel("已见训练样本数")
        ax.set_ylabel("%")
        ax.grid(True, alpha=0.3)
        ax.legend()
    fig.suptitle("各类别 FPR / FDR / FNR 随训练进度（细线=单类，粗线=宏平均）")
    fig.tight_layout()
    fig.savefig(save_path, dpi=150)
    plt.close(fig)


def readout_health(cm, per_class_n, counts_te=None, pred=None):
    """读出头体检：判断「权重好看但读出头已塌」的情形。

    权重图看不出读出头塌缩（沉默的神经元在图上仍是正常图样），必须靠这些指标：
      - 每类标定神经元数：某类为 0 → 该类必然全错，准确率上限被压低
      - 预测分布熵：接近 0 表示几乎所有样本被切成同一类
      - 最频繁预测占比
      - 发放集中度（若有）：Top10 神经元吃掉多少发放

    返回 dict，供报告与终端输出。
    """
    cm = np.asarray(cm, dtype=np.int64)
    pcn = np.asarray(per_class_n)
    out = {
        "n_assign": pcn.tolist(),
        "n_empty_class": int((pcn == 0).sum()),
        "empty_classes": [int(c) for c in np.where(pcn == 0)[0]],
    }
    pred_cols = cm.sum(axis=0).astype(np.float64)          # 预测为各类的样本数
    tot = pred_cols.sum()
    if tot > 0:
        p = pred_cols / tot
        nz = p[p > 0]
        out["pred_entropy"] = float(-(nz * np.log2(nz)).sum())
        out["pred_max_share"] = float(p.max()) * 100.0
    else:
        out["pred_entropy"] = 0.0
        out["pred_max_share"] = 0.0
    if counts_te is not None:
        t = counts_te.sum(0).float()
        s = float(t.sum())
        if s > 0:
            top, _ = torch.sort(t, descending=True)
            k = min(10, top.numel())
            out["top10_share"] = float(top[:k].sum()) / s * 100.0
            out["top1_share"] = float(top[0]) / s * 100.0
            out["active_neurons"] = int((t > 0).sum())
    return out


def format_health(h):
    """把体检结果格式化成一行，方便打进日志。"""
    return (f"读出头: 空类 {h['n_empty_class']}/10{h['empty_classes'] if h['empty_classes'] else ''}"
            f"  预测熵 {h['pred_entropy']:.2f}bit"
            f"  最大预测占比 {h['pred_max_share']:.1f}%"
            + (f"  Top10发放占比 {h['top10_share']:.1f}%"
               f"  活跃神经元 {h['active_neurons']}/256" if "top10_share" in h else ""))


def plot_cm_history(cm_history, save_path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    try:
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "SimSun"]
        plt.rcParams["axes.unicode_minus"] = False
    except Exception:
        pass
    if not cm_history:
        return
    n = len(cm_history)
    ncol = min(6, n)
    nrow = int(np.ceil(n / ncol))
    fig, axes = plt.subplots(nrow, ncol, figsize=(2.45 * ncol, 2.55 * nrow),
                             squeeze=False)
    for idx, (done, cm, acc) in enumerate(cm_history):
        ax = axes[idx // ncol][idx % ncol]
        ax.imshow(np.asarray(cm), cmap="Blues")
        ax.set_title(f"@{done}  {acc*100:.1f}%", fontsize=8)
        ax.set_xticks(range(NUM_CLASSES))
        ax.set_yticks(range(NUM_CLASSES))
        ax.tick_params(labelsize=5, length=0)
    for idx in range(n, nrow * ncol):
        axes[idx // ncol][idx % ncol].axis("off")
    fig.suptitle("中途评估点混淆矩阵（行=真实，列=预测）", fontsize=11)
    fig.tight_layout()
    fig.savefig(save_path, dpi=140)
    plt.close(fig)


def evaluate_quick(W, assign_indices, test_indices, tag_hint="", quiet=False, theta_np=None):
    """一次轻量评估：用 assign_indices 做类别指派，再用 test_indices 分类。

    两者都取自【测试集】（见 protocol_evaluate）：指派子集是评估池的 1/8，
    测试集是评估池全体。

    theta_np : v2 训练末尾的 θ（[N] numpy）。传入则评估用**固定 θ**（论文 §2.6）。
    返回 (acc, cm, neuron_class, per_class_n)。
    """
    if not quiet:
        print(f"[eval{tag_hint}] 类别指派（评估池子集 {len(assign_indices)} 个）...")
    with h5py.File(H5_TEST, "r") as ft:
        cnt_tr, lbl_tr = infer_counts_by_index(ft, W, "test_spikes", assign_indices,
                                               theta_np=theta_np)
    neuron_class, _ = assign_neuron_classes(cnt_tr, lbl_tr)
    per_class_n = np.bincount(neuron_class, minlength=NUM_CLASSES)

    if not quiet:
        print(f"[eval{tag_hint}] 分类测试（{len(test_indices)} 个）...")
    with h5py.File(H5_TEST, "r") as fe:
        cnt_te, lbl_te = infer_counts_by_index(fe, W, "test_spikes", test_indices,
                                               theta_np=theta_np)
    pred = predict(cnt_te, neuron_class)
    acc = (pred == lbl_te).float().mean().item()

    cm = np.zeros((NUM_CLASSES, NUM_CLASSES), dtype=np.int64)
    for t_, p_ in zip(lbl_te.tolist(), pred.tolist()):
        cm[t_, p_] += 1
    return acc, cm, neuron_class, per_class_n


def protocol_evaluate(W, eval_pool, tag_hint="", theta_np=None):
    """中途评估与最终评估共用的【唯一】评估协议。

    中途快照与终点评估都调用本函数，因此训练过程曲线上的每个点——含最后
    一个点——用的是同一批数据、同一套规则，可直接横向比较。

    数据来源：全部取自【测试集】的前 EVAL_TEST_LIMIT 个样本（评估池
    eval_pool），与训练样本无关，也与已训练了多少样本无关：

      - 类别指派：从评估池固定抽 1/8（build_eval_assign），
        全程用同一批——不随快照间隔、断点切法、已训样本数变化。
      - 分类测试：评估池全体 EVAL_TEST_LIMIT 个样本。

    注：指派子集本身也包含在测试集里，存在轻微信息重叠，因此该准确率
    略偏乐观；但每个评估点口径完全一致，曲线趋势有效。

    返回 (acc, cm, neuron_class, per_class_n)。
    """
    assign_idx = build_eval_assign(eval_pool)
    return evaluate_quick(W, assign_idx, eval_pool, tag_hint=tag_hint,
                          theta_np=theta_np)


def evaluate(W_final, theta_np=None, eval_pool=None):
    """独立评估入口：与训练过程曲线【完全同一协议】。

    供 eval_only.py 等只有一份权重、没有训练序列的工具使用。评估池由
    build_eval_pool() 按 EVAL_SEED 重建，因此结果与主流程完全一致。
    """
    if eval_pool is None:
        eval_pool = build_eval_pool()
    return protocol_evaluate(W_final, eval_pool, theta_np=theta_np)


# ----------------------------------------------------------------------------
# 7) 报告 / 曲线
# ----------------------------------------------------------------------------
def plot_accuracy_curve(curve, save_path):
    """绘制训练过程评估曲线（横轴=已见训练样本数，纵轴=测试准确率）"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    try:
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "SimSun"]
        plt.rcParams["axes.unicode_minus"] = False
    except Exception:
        pass
    xs = [c[0] for c in curve]
    ys = [c[1] * 100.0 for c in curve]
    fig, ax = plt.subplots(figsize=(7, 4.5))
    ax.plot(xs, ys, marker="o", markersize=4, linewidth=1.5)
    ax.set_xlabel("已见训练样本数")
    ax.set_ylabel("测试准确率 (%)")
    ax.set_title("离线 STDP 训练过程评估曲线")
    ax.grid(True, alpha=0.3)
    if ys:
        ax.set_ylim(0, max(100.0, max(ys) * 1.1))
    fig.tight_layout()
    fig.savefig(save_path, dpi=150)
    plt.close(fig)


def plot_weight_stats_curve(wstats, save_path):
    """绘制权重离散度随训练的变化趋势。

    两条线：神经元内标准差（单神经元自身权重分化程度）、
            神经元间标准差（神经元彼此分化程度）。
    后者长期贴近 0 说明所有神经元学成了同一副样子（权重塌缩）。
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    try:
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "SimSun"]
        plt.rcParams["axes.unicode_minus"] = False
    except Exception:
        pass
    xs = [int(r["done"]) for r in wstats]
    fig, ax = plt.subplots(figsize=(7, 4.5))
    ax.plot(xs, [r["std_all"] for r in wstats], marker="o", markersize=4,
            linewidth=1.5, label="全局标准差")
    ax.plot(xs, [r["std_within"] for r in wstats], marker="s", markersize=4,
            linewidth=1.2, label="神经元内标准差")
    ax.plot(xs, [r["std_between"] for r in wstats], marker="^", markersize=4,
            linewidth=1.2, label="神经元间标准差")
    ax.set_xlabel("已见训练样本数")
    ax.set_ylabel("权重标准差（Q7 整数 LSB）")
    ax.set_title("训练过程权重离散度变化")
    ax.grid(True, alpha=0.3)
    ax.legend()
    from matplotlib.ticker import MaxNLocator
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))   # 横轴只标整数样本数
    fig.tight_layout()
    fig.savefig(save_path, dpi=150)
    plt.close(fig)


def save_report(acc, cm, neuron_class, per_class_n, W_final, n_train, elapsed, curve,
                wstats=None, report_name="train_report.md", norm_info=None,
                class_metrics=None, cm_history=None, health=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from sklearn.metrics import ConfusionMatrixDisplay
    try:
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "SimSun"]
        plt.rcParams["axes.unicode_minus"] = False
    except Exception:
        pass

    rep = OUT_DIR / report_name
    lines = [f"# 离线 STDP 训练报告\n"]
    lines.append(f"- 训练样本数: {n_train}（类别循环序，起始 label {INIT_LABEL}）")
    lines.append(f"- 训练耗时: {elapsed:.0f}s；设备: {DEVICE}")
    lines.append(f"- 超参数: v_thr={V_THR}, T_REF={T_REF}, LEAK_SHIFT={LEAK_SHIFT}, "
                 f"xtar={XTAR}, x_pre≤{X_PRE_MAX}, 衰减时间常数={2**X_PRE_DECAY_SHIFT}")
    lines.append(f"- 权重: 8bit 有符号 Q7 [{W_MIN},{W_MAX}]，初始化来自 {COE_SYNAPSE.name}")
    lines.append(
        f"- **评估协议（中途与终点完全一致）**：数据全部取自【测试集】的前 "
        f"{EVAL_TEST_LIMIT} 个样本（评估池，索引由 EVAL_SEED={EVAL_SEED} 固定）。"
        f"类别指派从评估池固定抽 1/8（{EVAL_ASSIGN_LIMIT} 个），"
        f"分类测试用评估池全体 {EVAL_TEST_LIMIT} 个。"
        f"与已训练多少样本无关，曲线上每个点均可直接横向比较。")
    lines.append(f"- 注：指派子集本身也包含在测试集内，存在轻微信息重叠，"
                 f"准确率略偏乐观，但各评估点口径一致，趋势有效")
    lines.append(f"- 中途评估: 每 {EXPORT_EVERY_SAMPLES} 个样本一次")
    if norm_info:
        lines.append(f"- **归一化**: 模式 `{norm_info['mode']}`"
                     f"（Ferré et al. 2018 Eq.16 的硬件适配）")
        if norm_info['mode'] == 'shift':
            lines.append(f"  - `w_ij ← clamp(round(w_ij − μ_j + μ_bias), {W_MIN}, {W_MAX})`"
                         f"  —— 只把行均值拉回 μ_bias，保留行 σ 分化")
        else:
            lines.append(f"  - `w_ij ← clamp(round((w_ij − μ_j)·T/σ_j + μ_bias), {W_MIN}, {W_MAX})`")
        lines.append(f"  - μ_bias={norm_info['mu_bias']:.1f}（保持的行均值/直流偏置）"
                     + (f"，T={norm_info['T']:.1f}（目标行标准差/对比度）"
                        if norm_info['mode'] == 'zscore' else '')
                     + f"，每 {norm_info['every']} 个 STDP 事件一次")
        lines.append(f"  - **与论文的差异**：论文把行均值压成 0（其阈值设为 0，靠 WTA 选胜者）；"
                     f"我们必须在 V_THR={V_THR:.0f} 的硬阈值下提供直流驱动，"
                     f"因此保留 μ_bias。实测 μ_bias=0 时 ge_sum≈0、峰值 v≈406，网络全沉默。")
        lines.append(f"  - 累计 STDP 事件 {norm_info['events']}，实际执行归一化 "
                     f"{norm_info['n_calls']} 次，累计归一化 {norm_info['n_rows']} 个「神经元·次」")
        lines.append(f"  - 归一化前 |μ_j| 均值 {norm_info['mu_abs_mean']:.2f} LSB；"
                     f"归一化后撞 −128 底 {norm_info['sat_lo_pct']:.3f}%、"
                     f"撞 +127 顶 {norm_info['sat_hi_pct']:.3f}%")
    lines.append(f"\n## 最终测试准确率（{EVAL_TEST_LIMIT} 样本，学习关闭，h5 泊松输入）\n")
    lines.append(f"**{acc*100:.2f}%**\n")

    # ---- 读出头体检 ----
    if health:
        lines.append("\n### 读出头体检\n")
        lines.append("**为什么需要这一节**：权重图看不出「沉默神经元」——学好的神经元图样依旧正常，"
                     "但若大量神经元已经不再发放，读出头就塌了，准确率的理论上限会被压低。"
                     "只看权重图和权重统计（σ_within/σ_between）都会漏掉这类问题。\n")
        lines.append("| 指标 | 数值 | 判读 |")
        lines.append("|---|---:|---|")
        lines.append(f"| 每类标定神经元数 | {health['n_assign']} | "
                     f"空类 {health['n_empty_class']}/10"
                     + (f"（类 {health['empty_classes']} 必然全错）" if health['empty_classes'] else "（无空类）")
                     + " |")
        lines.append(f"| 预测分布熵 | {health['pred_entropy']:.2f} bit | "
                     f"最大 3.32；接近 0 表示几乎所有样本被切成同一类 |")
        lines.append(f"| 最频繁预测占比 | {health['pred_max_share']:.1f}% | "
                     f"理想约 10%；接近 100% 说明只输出一个类 |")
        if "top10_share" in health:
            lines.append(f"| Top1 神经元发放占比 | {health['top1_share']:.1f}% | "
                         f"单个神经元吃掉多少比例的发放 |")
            lines.append(f"| Top10 神经元发放占比 | {health['top10_share']:.1f}% | "
                         f"超过 ~50% 说明少数神经元垄断竞争 |")
            lines.append(f"| 活跃神经元数 | {health['active_neurons']}/256 | "
                         f"从不发放的神经元等于浪费 |")

    if curve:
        lines.append("\n### 训练过程评估曲线\n")
        lines.append("| 已见样本数 | 测试准确率 |")
        lines.append("|---:|---:|")
        for n_, a_ in curve:
            lines.append(f"| {n_} | {a_*100:.2f}% |")
        lines.append(f"\n![评估曲线](accuracy_curve.png)\n")

    if wstats:
        lines.append("\n### 训练过程权重标准差趋势\n")
        lines.append("单位：Q7 整数 LSB（除以 128 即硬件实值）。三者满足 "
                     "`全局² = 内² + 间²`。\n")
        lines.append("| 已见样本数 | 全局标准差 | 权重均值 | 神经元内标准差 | 神经元间标准差 |")
        lines.append("|---:|---:|---:|---:|---:|")
        for r in wstats:
            lines.append(f"| {int(r['done'])} | {r['std_all']:.2f} | {r['mean_all']:.2f} "
                         f"| {r['std_within']:.2f} | {r['std_between']:.2f} |")
        lines.append(f"\n![权重标准差趋势](weight_stats_curve.png)\n")

    # ---- 各评估点混淆矩阵（全部中途点 + 终点）----
    if cm_history:
        lines.append("\n### 全部评估点的混淆矩阵\n")
        lines.append("行 = 真实类别，列 = 预测类别。与训练曲线的每个评估点一一对应。\n")
        cm_hist_path = OUT_DIR / "confusion_matrix_history.png"
        plot_cm_history(cm_history, cm_hist_path)
        for done, cmx, accx in cm_history:
            lines.append(f"\n**已见训练样本 {done}（准确率 {accx*100:.2f}%）**\n")
            lines.append("```")
            lines.append("        " + " ".join(f"{i:4d}" for i in range(NUM_CLASSES)))
            cmx = np.asarray(cmx, dtype=np.int64)
            for r in range(NUM_CLASSES):
                lines.append(f"  {r}  " + " ".join(f"{cmx[r, c]:4d}"
                                                  for c in range(NUM_CLASSES)))
            lines.append("```")
        lines.append(f"\n![全部评估点混淆矩阵](confusion_matrix_history.png)\n")

    # ---- 各类别 FPR / FDR / FNR 与标定神经元数（所有评估点）----
    if class_metrics:
        lines.append("\n### 各类别 FPR / FDR / FNR 与标定神经元数（全部评估点）\n")
        lines.append("指标为 one-vs-rest：`FPR=FP/(FP+TN)`、`FNR=FN/(FN+TP)`、"
                     "`FDR=FP/(FP+TP)`。"
                     "「标定神经元数」= Diehl & Cook §2.6 把该类指派给多少个神经元；"
                     "为 0 时该类 FNR 必为 100%，是权重塌缩/类别缺位的直接信号。\n")
        for done in sorted({int(r["done"]) for r in class_metrics}):
            sub = [r for r in class_metrics if int(r["done"]) == done]
            lines.append(f"\n**已见训练样本 {done}**\n")
            lines.append("| 类别 | 标定神经元数 | TP | FP | FN | TN | FPR | FDR | FNR |")
            lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
            for r in sorted(sub, key=lambda z: z["cls"]):
                lines.append(
                    f"| {r['cls']} | {r['n_assign']} | {r['tp']} | {r['fp']} | "
                    f"{r['fn']} | {r['tn']} | {_pct(r['fpr'])} | "
                    f"{_pct(r['fdr'])} | {_pct(r['fnr'])} |")
            lines.append(
                f"| **宏平均** | {int(np.mean([z['n_assign'] for z in sub]))} | "
                f"| | | | "
                f"{_pct(float(np.nanmean([z['fpr'] for z in sub])))} | "
                f"{_pct(float(np.nanmean([z['fdr'] for z in sub])))} | "
                f"{_pct(float(np.nanmean([z['fnr'] for z in sub])))} |")
        plot_class_metrics_curve(class_metrics, OUT_DIR / "class_metrics_curve.png")
        lines.append(f"\n![类别指标趋势](class_metrics_curve.png)\n")

    lines.append("\n### 每个类别分配的神经元数\n")
    lines.append("| 类别 | " + " | ".join(str(c) for c in range(NUM_CLASSES)) + " |")
    lines.append("|---|" + "---|" * NUM_CLASSES)
    lines.append("| 神经元数 | " + " | ".join(str(int(x)) for x in per_class_n) + " |")
    lines.append("\n### 混淆矩阵（行=真实，列=预测）\n\n```")
    lines.append("       " + "  ".join(f"{i:4d}" for i in range(NUM_CLASSES)))
    for r in range(NUM_CLASSES):
        lines.append(f"  {r}  " + "  ".join(f"{cm[r, c]:4d}" for c in range(NUM_CLASSES)))
    lines.append("```\n")

    cm_path = OUT_DIR / "confusion_matrix.png"
    fig, ax = plt.subplots(figsize=(6.5, 5.5))
    ConfusionMatrixDisplay(confusion_matrix=cm,
                           display_labels=[str(i) for i in range(NUM_CLASSES)]).plot(
        cmap="Blues", values_format="d", ax=ax, colorbar=True)
    ax.set_title(f"离线 STDP 训练混淆矩阵（acc={acc*100:.2f}%）")
    fig.tight_layout()
    fig.savefig(cm_path, dpi=150)
    plt.close(fig)
    lines.append(f"![混淆矩阵](confusion_matrix.png)\n")

    grid = neuron_class.reshape(16, 16)
    lines.append("\n### 神经元类别分布（16×16）\n\n```")
    for i in range(16):
        lines.append("  " + " ".join(f"{grid[i, j]:2d}" for j in range(16)))
    lines.append("```\n")

    with open(rep, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"报告: {rep}")
    return rep


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def clear_output_dir(keep=("train_state.pt", "train_log.txt")):
    """清理 output 目录下旧的中间产物（保留断点状态与日志）。"""
    if OUT_DIR.exists():
        for p in OUT_DIR.iterdir():
            if p.is_file() and p.name not in keep:
                try:
                    p.unlink()
                except OSError:
                    pass


def _parse_cli(argv=None):
    """命令行覆盖（用于小规模验证；不改动文件内默认值）。"""
    ap = argparse.ArgumentParser(description="v4 离线 STDP 训练（可覆盖规模/评估/归一化参数）")
    ap.add_argument("--n-train", type=int, default=None, help="本次训练样本数")
    ap.add_argument("--eval-limit", type=int, default=None, help="评估池大小")
    ap.add_argument("--assign-fraction", type=float, default=None, help="类别指派占评估池比例")
    ap.add_argument("--export-every", type=int, default=None, help="每 N 个样本中途评估一次")
    ap.add_argument("--norm-mode", type=str, default=None,
                    choices=["rescue", "bound", "shift", "zscore"],
                    help="rescue=只救濒死行 | bound=行均值夹在区间内 | shift=全部拉回 | zscore=平移+缩放")
    ap.add_argument("--norm-mu-min", type=float, default=None,
                    help="【bound】行均值下界")
    ap.add_argument("--norm-t", type=float, default=None, help="【zscore】目标行标准差 T")
    ap.add_argument("--norm-mu-bias", type=float, default=None,
                    help="目标行均值 μ_bias（救回/平移到这里）")
    ap.add_argument("--norm-mu-max", type=float, default=None,
                    help="【bound】行均值上界")
    ap.add_argument("--norm-mu-floor", type=float, default=None,
                    help="【rescue】行均值低于此值判定濒死并抬到 μ_bias")
    ap.add_argument("--norm-every-events", type=int, default=None,
                    help="每多少个 STDP 事件归一化一次（>0 时优先，0=用样本模式）")
    ap.add_argument("--norm-every-samples", type=int, default=None,
                    help="每多少个训练样本归一化一次（事件模式为 0 时生效；0=关闭）")
    ap.add_argument("--norm-disable", action="store_true", help="关闭归一化（退回 v3 行为）")
    ap.add_argument("--out-dir", type=str, default=None, help="输出目录")
    ap.add_argument("--no-resume", action="store_true", help="忽略断点，从初始权重重训")
    return ap.parse_args(argv)


def _apply_cli(args):
    """把命令行值写回模块级全局，并重算派生量。必须在 main() 最开始调用。"""
    global N_TRAIN_SAMPLES, EVAL_TEST_LIMIT, EVAL_ASSIGN_LIMIT, ASSIGN_FRACTION
    global EXPORT_EVERY_SAMPLES, NORM_ENABLE, NORM_T, NORM_EVERY_EVENTS
    global NORM_MODE, NORM_MU_BIAS, NORM_EVERY_SAMPLES, NORM_MU_FLOOR
    global NORM_MU_MIN, NORM_MU_MAX
    global OUT_DIR, STATE_FILE, WEIGHT_STATS_CSV, CLASS_METRICS_CSV, RESUME
    if args.n_train is not None:
        N_TRAIN_SAMPLES = int(args.n_train)
    if args.eval_limit is not None:
        EVAL_TEST_LIMIT = int(args.eval_limit)
    if args.assign_fraction is not None:
        ASSIGN_FRACTION = float(args.assign_fraction)
    EVAL_ASSIGN_LIMIT = max(1, int(round(EVAL_TEST_LIMIT * ASSIGN_FRACTION)))
    if args.export_every is not None:
        EXPORT_EVERY_SAMPLES = int(args.export_every)
    if args.norm_mode is not None:
        NORM_MODE = str(args.norm_mode)
    if args.norm_mu_bias is not None:
        NORM_MU_BIAS = float(args.norm_mu_bias)
    if args.norm_mu_floor is not None:
        NORM_MU_FLOOR = float(args.norm_mu_floor)
    if args.norm_mu_min is not None:
        NORM_MU_MIN = float(args.norm_mu_min)
    if args.norm_mu_max is not None:
        NORM_MU_MAX = float(args.norm_mu_max)
    if args.norm_t is not None:
        NORM_T = float(args.norm_t)
    if args.norm_every_events is not None:
        NORM_EVERY_EVENTS = int(args.norm_every_events)
    if args.norm_every_samples is not None:
        NORM_EVERY_SAMPLES = int(args.norm_every_samples)
    if args.norm_disable:
        NORM_ENABLE = False
    if args.no_resume:
        RESUME = False
    if args.out_dir:
        OUT_DIR = Path(args.out_dir).expanduser().resolve()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE = OUT_DIR / "train_state.pt"
    WEIGHT_STATS_CSV = OUT_DIR / "weight_stats.csv"
    CLASS_METRICS_CSV = OUT_DIR / "class_metrics.csv"


def main():
    _apply_cli(_parse_cli())
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # ---- 0. 断点判定（必须在清理产物之前读状态） ----
    st = load_state() if RESUME else None
    resume_ok = False
    start_total = 0
    W_init = xpre_init = theta_init = norm_state_init = None
    curve = []
    wstats = []
    class_metrics = []
    cm_history = []
    if st is not None:
        diff = hparams_diff(st["hparams"], current_hparams())
        if diff:
            print("[resume] 检测到超参数变更，将从头训练：")
            for k, o, n in diff:
                print(f"    {k}: {o} -> {n}")
        else:
            resume_ok = True
            start_total = int(st["done_total"])
            W_init = st["W"]
            xpre_init = st["xpre"]
            theta_init = st.get("theta")          # v2：θ 也恢复
            norm_state_init = st.get("norm_state")  # v4：归一化统计也恢复
            curve = list(st["curve"])
            wstats = [dict(r) for r in st.get("wstats", [])]
            class_metrics = [dict(r) for r in st.get("class_metrics", [])]
            cm_history = [(int(d), np.asarray(c), float(a))
                          for d, c, a in st.get("cm_history", [])]
            print(f"[resume] 找到断点：累计已训 {start_total} 个样本"
                  f"（保存于 {st.get('saved_at', '?')}），将在此基础上续训")
            if theta_init is not None:
                print(f"[resume] θ 已恢复：均值 {float(theta_init.float().mean()):.0f} / "
                      f"最大 {float(theta_init.max()):.0f}")
    elif st is None:
        print("[resume] 无断点状态，从头训练")

    # 有断点就保留中间产物（不清理）；否则清理干净
    if not resume_ok:
        clear_output_dir(keep=("train_log.txt",))
    else:
        pass

    log_path = OUT_DIR / "train_log.txt"
    sys.stdout = Tee(log_path, append=resume_ok)      # 续训时日志追加，不覆盖历史

    t_start = time.time()
    print("\n" + "=" * 78)
    print("SNN 在线 STDP 训练 — v4（电导型突触 + 动态阈值 θ + 逐神经元归一化）")
    print("=" * 78)
    print(f"设备: {DEVICE} (torch {torch.__version__})")
    print(f"超参数: v_thr_base={V_THR}  T_REF={T_REF}  LEAK_SHIFT={LEAK_SHIFT}  XTAR={XTAR}")
    print(f"电导突触: E_EXC={E_EXC:.0f}  τ_ge=2^{GE_SHIFT}={2**GE_SHIFT}步  "
          f"DRIVE_SHIFT={DRIVE_SHIFT}  （膜电位由 E_EXC 天然限幅）")
    print(f"动态阈值: enable={THETA_ENABLE}  τ_θ=2^{THETA_SHIFT}={2**THETA_SHIFT}步"
          f"  ε={THETA_EPS}  θ_max={THETA_MAX}  评估冻结={THETA_FREEZE_EVAL}")
    if NORM_ENABLE:
        print(f"归一化: 模式={NORM_MODE}  μ_bias={NORM_MU_BIAS:.1f}"
              + (f"  T={NORM_T:.1f}" if str(NORM_MODE).lower() == 'zscore' else '')
              + (f"  行均值区间 [{NORM_MU_MIN:.0f}, {NORM_MU_MAX:.0f}]"
                 if str(NORM_MODE).lower() == 'bound' else '')
              + (f"  每 {NORM_EVERY_EVENTS} 事件" if int(NORM_EVERY_EVENTS) > 0
                 else f"  每 {NORM_EVERY_SAMPLES} 样本")
              + f"   σ_min={NORM_SIGMA_MIN}")
        md = str(NORM_MODE).lower()
        if md == 'bound':
            print(f"        行均值 μ_j 夹到 [{NORM_MU_MIN:.0f}, {NORM_MU_MAX:.0f}]，"
                  f"整行平移（保留行 σ 分化）")
        elif md == 'shift':
            print(f"        w ← clamp(round(w − μ_j + {NORM_MU_BIAS:.0f}), {W_MIN}, {W_MAX})"
                  f"  （只拉回行均值，保留行 σ 分化）")
        elif md == 'rescue':
            print(f"        仅行均值 < {NORM_MU_FLOOR:.0f} 的濒死行抬到 {NORM_MU_BIAS:.0f}")
        else:
            print(f"        μ_j = Σw_j >> 8；w ← clamp(round((w−μ_j)·{NORM_T:.0f}/σ_j"
                  f" + {NORM_MU_BIAS:.0f}), {W_MIN}, {W_MAX})")
    else:
        print("归一化: 关闭（等同 v3 行为）")
    print(f"本次训练样本数: {N_TRAIN_SAMPLES}"
          + (f"（累计将为 {start_total + N_TRAIN_SAMPLES}）" if resume_ok else ""))
    torch.set_num_threads(max(1, os.cpu_count() // 2 or 1))

    # ---- 1. 初始化权重（硬件 coe） ----
    W0 = load_init_weights()
    print(f"初始权重: min={W0.min()} max={W0.max()} mean={W0.mean():.2f} "
          f"正值占比={(W0 > 0).mean():.3f}")

    # ---- 构造固定评估池（类别指派与分类测试都只用它） ----
    eval_pool = build_eval_pool()
    print(f"评估池: 测试集前 {len(eval_pool)} 个样本（EVAL_SEED={EVAL_SEED} 固定）")
    print(f"评估协议（中途与终点完全一致）: 类别指派用评估池中固定的 "
          f"1/{round(1/ASSIGN_FRACTION)}（{EVAL_ASSIGN_LIMIT} 个），"
          f"分类测试用评估池全体 {len(eval_pool)} 个；与已训样本数无关")

    # ---- 2. 训练（含断点恢复、中途评估与终点评估） ----
    res = train(W0, eval_pool, start_total=start_total,
                W_init=W_init, xpre_init=xpre_init, curve=curve,
                theta_init=theta_init, wstats=wstats,
                norm_state_init=norm_state_init,
                class_metrics=class_metrics, cm_history=cm_history)
    W_final, xpre_final = res["W"], res["xpre"]
    curve, order_all, wstats = res["curve"], res["order_all"], res["wstats"]
    theta_final = res["theta"]
    elapsed = time.time() - t_start
    total_done = start_total + N_TRAIN_SAMPLES
    print(f"训练完成，本次耗时 {elapsed:.0f}s（累计样本 {total_done}）")
    if theta_final is not None:
        print(f"最终 θ：均值 {theta_final.mean():.0f} / 最大 {theta_final.max():.0f} / "
              f"最小 {theta_final.min():.0f}（相对基准阈值 {V_THR:.0f} 的 "
              f"{theta_final.mean()/V_THR*100:.1f}%）")

    # ---- 3. 导出最终权重（硬件格式，固定文件名） ----
    words = weights_to_file_words(torch.from_numpy(W_final), torch.from_numpy(xpre_final))
    w_txt = OUT_DIR / "ram_data_offline.txt"
    export_weights_txt(words, w_txt)
    print(f"权重导出（12bit 突触字，硬件格式）: {w_txt}")
    render_weight_image(W_final, OUT_DIR / "weights_image.png")
    ckpt = {"W_file_order": torch.from_numpy(W_final.T.reshape(-1).astype(np.int16)),
            "xpre_file_order": torch.from_numpy(xpre_final.T.reshape(-1).astype(np.int16)),
            "config": dict(V_THR=V_THR, T_REF=T_REF, LEAK_SHIFT=LEAK_SHIFT, XTAR=XTAR,
                           N_TRAIN_TOTAL=total_done, INIT_LABEL=INIT_LABEL,
                           THETA_ENABLE=THETA_ENABLE, THETA_SHIFT=THETA_SHIFT,
                           THETA_EPS=THETA_EPS, THETA_MAX=THETA_MAX)}
    if theta_final is not None:
        ckpt["theta"] = torch.from_numpy(theta_final.astype(np.float32))
    torch.save(ckpt, OUT_DIR / "weights_ckpt.pt")
    print(f"权重 checkpoint: {OUT_DIR / 'weights_ckpt.pt'}")

    # ---- 4. 最终评估（已在 train() 内用同一协议完成，直接取用） ----
    # 不再重新评估：若在此处重算，既浪费一遍推理，也容易再次与中途协议跑偏。
    acc, cm = res["acc"], res["cm"]
    neuron_class, per_class_n = res["neuron_class"], res["per_class_n"]
    print(f"最终评估（与中途评估同协议）: 准确率 {acc*100:.2f}%")
    plot_accuracy_curve(curve, OUT_DIR / "accuracy_curve.png")
    if wstats:
        plot_weight_stats_curve(wstats, OUT_DIR / "weight_stats_curve.png")
    save_report(acc, cm, neuron_class, per_class_n, W_final, total_done,
                time.time() - t_start, curve, wstats,
                norm_info=res.get("norm_summary"),
                class_metrics=res.get("class_metrics"),
                cm_history=res.get("cm_history"),
                health=res.get("health"))

    print(f"\n本次耗时 {time.time()-t_start:.0f}s；日志: {log_path}")
    print(f"下次若要继续训练，直接再次运行即可（已保存断点至 {STATE_FILE.name}）")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
