# -*- coding: utf-8 -*-
"""
v4_offline_train_sim.py — SNN 在线 STDP 训练离线仿真（v4：分支软限幅 STDP）
=========================================================================
在 v3 基础上**只改一件事**：把 STDP 更新式从 `Δw = x_pre − XTAR`
换成按分支软限幅的版本（Diehl & Cook 2015 式 5-6 原型），两支独立移位。
**不做任何归一化。**

    LTP (x_pre > XTAR):  Δw = (x_pre − XTAR) · (W_MAX − w) >> SHIFT_LTP
    LTD (x_pre < XTAR):  Δw = (x_pre − XTAR) · (w − W_MIN) >> SHIFT_LTD

SHIFT_LTP = 4、SHIFT_LTD = 9（由理论推导，见参数块注释）。

电导突触、动态阈值 θ、WTA 竞争、输入编码、样本顺序、断点恢复、评估协议
全部与 v3 完全一致。

【v3 改动：电导型突触】（Diehl & Cook 2015 式 1-2；Hu et al. 2021 式 2-6）
  文献模型：
      τ_m dV/dt = (E_rest − V) + g_e (E_exc − V) + g_i (E_inh − V)
      τ_ge dg_e/dt = −g_e          （突触前脉冲到达时 g_e += w）
  即输入不是「直接加权重」，而是「电导 × 驱动力」：
      I_e = g_e · (E_exc − V)
  核心性质：**驱动力随 V 升高而减小，V → E_exc 时电流 → 0**
      → 膜电位天然被限制在 E_exc 以下（论文所谓 "conductance-based
        synapse limits the maximum membrane potential to E_exc"）
      → 不需要额外的膜电位上限，且高膜电位时抗噪

  离散化实现（每时间步，全部定点整数运算）：
      g_e ← g_e − round(g_e / 2^GE_SHIFT)                     # 电导指数衰减 τ_ge
      g_e ← g_e + Σ_{本步发放源} w                            # 突触前脉冲注入
      v   ← v − round(v / 2^LEAK_SHIFT)                       # 膜漏电 τ_m
            + round( g_e · (E_EXC − v) / 2^DRIVE_SHIFT )       # 电导驱动电流
      v ≥ V_THR + θ  →  发放：v = V_REST, θ += THETA_EPS
  注意：v3 的 v 天然被 E_EXC 限幅（驱动力为负时电流反向拉回），无需 clamp 上限。

【DRIVE_SHIFT 必须与电流模型对齐（本文件最重要的一处标定）】
  电导模型把「权重和」换成了「电导×驱动力」，两种模型电流量纲不同，
  必须按「静息电位下单步注入相等」对齐，否则 WTA 竞争失效：
      g_sum(稳态) = λ·w̄·τ_ge = 58.6 × 48.10 × 4 ≈ 11275
      对齐条件     g_sum·E_EXC / 2^DRIVE_SHIFT = λ·w̄ ≈ 2819
      ⇒ DRIVE_SHIFT = log2(11275×65536/2819) ≈ 18
  若 DRIVE_SHIFT 偏小（电流偏大），一次时间步内几乎所有神经元同时越过阈值，
  WTA 退化为「全体一起发放」，STDP 会把所有权重推向同一形状（权重塌缩）。
  实测：DS=15 时每样本 9627 次发放、单步 87 个神经元同步发放、神经元间标准差 1.33；
        DS=18 时每样本 28 次、单步 3.2 个同步、神经元间标准差 40.94，训练正常。

【与 v2 的差异对照】
  v2（电流型）: v += Σ w                       —— 与 v 无关，可无限累积
  v3（电导型）: v += g_e(E_EXC − v)/2^DS       —— 与 v 相关，天然自限幅
  多了一个状态量 g_e（[N,P] 电导矩阵）与两个时间常数 τ_ge、τ_m。

【与 v1/v2 相同部分】（详见 v1/v2 文件头）
  - 256 输入（16x16 最大池化 MNIST）→ 256 兴奋性 LIF 神经元，全连接
  - 权重 8bit 有符号 Q7 [-128,127]；x_pre 4bit 迹，τ=8
  - STDP：Δw = x_pre − xtar，仅发放目标所在行更新
  - WTA：任一神经元发放 → 下一时间步全体膜电位清零（保留 t_ref）
  - 动态阈值 θ（v2 引入）：V_th_eff = V_THR + θ
  - 输入：预生成泊松脉冲 h5（250 时间步），类别循环序呈现
  - 断点恢复（train_state.pt + 超参数指纹比对 + θ/电导一并存取）

输出（./output/v3/）：
  - 训练日志 txt、最终权重 txt（硬件 12bit 突触字）、权重图 png、checkpoint .pt
  - 每次中途评估的权重离散度统计：weight_stats.csv（全局/神经元内/神经元间标准差），
    趋势图 weight_stats_curve.png，并汇总进 Markdown 报告
  - Diehl & Cook 2.6 类别指派 + 测试集评估：准确率 / 混淆矩阵 png / Markdown 报告

运行：
    python v3_offline_train_sim.py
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
THETA_MAX       = 8000.0  # θ 上限，防止神经元被永久压制而彻底沉默
                          # 【重新标定】原值 20000（=阈值 71%）从未被触及。
                          # 实测 θ 峰值：v3 4096 样本 4947；v4 256 样本 7560。
                          # 取 8000 = 略高于实测峰值，让保护更早介入。
THETA_FREEZE_EVAL = True  # 评估（类别指派/测试）时冻结 θ（论文 §2.6 要求）

# ════════════════════════════════════════════════════════════════════════
# 全参数标定依据（2026-11-28 重新标定，修正了旧文档的三处错误）
# ════════════════════════════════════════════════════════════════════════
# 【已修正的旧错误】
#   1. x_pre 分布曾在「衰减后」采样 → P(15) 结构上恒为 0，E[x_pre]=8.05 无效。
#      正确值（事件时刻、衰减前）：E[x_pre] = 4.754，P(15) = 0.3042
#   2. 不动点公式符号错：应为 w* = (W_MAX + k·W_MIN)/(1+k)
#   3. 曾把「不动点处的 p*」当作「工作点的 p*」，导致误判「改 SHIFT 无效」
#
# 【实测基线】24 个训练样本，权重冻结在硬件 coe，事件时刻采样
#   E[x_pre] = 4.754，P(15) = 0.3042
#   L−/L+ 随 w̄ 变化极小（w̄=40~94 时 31.25~33.03），可视为常数
#
# 【逐参数状态】
#   硬件常量（无需标定）：W_MIN=-128, W_MAX=127, X_PRE_MAX=15, V_REST=0,
#                        T_REF=3, E_EXC=65536, GE_SHIFT=2
#   ✅ 已复核正确：
#       SHIFT_LTP=4      LTP 步长 (127−96)>>4 = 1（初始上界非零）；SL=5 则归零
#       THETA_SHIFT=10   τ_θ=1024 步 = 发放间隔(11.4步)的 90 倍
#       THETA_EPS=512    占阈值 1.83%
#       LEAK_SHIFT=4     τ_m=16 步，250 步 = 15.6τ
#       DRIVE_SHIFT=18   2^17.956→18；目标 λ·w̄=58.6×48.10=2818.7（λ 取近似）
#       V_THR=28000      阈值悬崖实测，可用下限 +20~+24
#   ⚠ 已改：THETA_MAX 20000 → 8000（实测峰值 7560）
#   ⚠ 存疑：X_PRE_DECAY_SHIFT=3
#           D=3 时 E[x_pre]=4.75 只用了 4bit 的 32%（分辨率浪费）
#           但 D=4 会让阈值上限从 1.75 降到 0.938，选择性变差
#           ⇒ 维持 3，理由从「用满 4bit」改为「保持阈值上限 1.75」
#   ❓ 未定：SHIFT_LTD（无可靠理论最优值，只有实测参考）
#           实测 p*(48)：SD=9→0.494（糊）、SD=7→0.796（可用）
#           SD=6→0.886、SD=5→0.940，理论上更锐利但下沉风险更高
# ════════════════════════════════════════════════════════════════════════

# ---- v4 改动：STDP 权重更新式（无归一化）----
# 【规则】分支软限幅（Diehl & Cook 2015 式 5-6 原型），两支独立移位
#     base = x_pre − XTAR
#     LTP (base > 0):  dw = (base × (W_MAX − w)) >> SHIFT_LTP
#     LTD (base < 0):  dw = (base × (w − W_MIN)) >> SHIFT_LTD
#
#   两支各自乘以「朝自己边界的距离」：
#       LTP 靠近 W_MAX 时 (W_MAX−w)→0，增长自动停止
#       LTD 靠近 W_MIN 时 (w−W_MIN)→0，衰减自动停止
#   上下界同时被软保护。
#
# 【SHIFT_LTP = 4：由量化截断唯一确定】
#   LTP 步长 = (1 × (127−w)) >> SHIFT_LTP，当 (127−w) < 2^SHIFT_LTP 时归零。
#   初始权重 min=0、max=96（coe 为 randint(0,96)），上界 96 处 127−w = 31：
#       SHIFT_LTP=3 → 需 8  ≤ 31  ✅（上界 120）
#       SHIFT_LTP=4 → 需 16 ≤ 31  ✅（上界 112）← 选定
#       SHIFT_LTP=5 → 需 32 > 31  ❌（上界 96，w=96 处 LTP 归零）
#   SHIFT_LTP=4 是「上界覆盖初始 max=96」且步长不过大的最大取值。
#
# 【SHIFT_LTD = 7：由选择性阈值 p*(48) 决定，而非不动点】
#   选择性阈值（单个突触向上增长所需的相关命中率）：
#       a = (W_MAX − w)/2^SHIFT_LTP,  b = (w − W_MIN)/2^SHIFT_LTD
#       p*(w) = XTAR·b / (a + XTAR·b)
#   p* 越低 = 越多突触被判为「相关」而向上长 = 特征糊成块（笔画变粗）。
#   v3（加性规则）的 p* = 14/15 = 0.933，是「笔画细」的基准。
#
#   在初始工作点 w=48 处：
#       SHIFT_LTD=9 → p* = 0.494   ← 糊（实测：正权重占比过高、特征成块）
#       SHIFT_LTD=8 → p* = 0.661
#       SHIFT_LTD=7 → p* = 0.796   ← 当前（实测可用）
#       SHIFT_LTD=6 → p* = 0.886   （更接近 v3）
#       SHIFT_LTD=5 → p* = 0.940   （≈ v3，但 LTD 步长最大、下沉风险最高）
#
# 【重要：p* 必须按「工作点 w」算，不能按「不动点」算】
#   在不动点处，a/b 被无漂移条件钉死为 L−/L+，代入得
#       p* = XTAR/(L−/L+ + XTAR) = 0.308（常数，与 SHIFT 无关）
#   但这个值是「不动点处」的 p*，而权重实际停在初始工作点附近、远未到达不动点。
#   用不动点的 p* 去判断行为会得出「改 SHIFT 无效」的错误结论。
#
# 【硬件】
#   一个 12bit 乘法器 + 两根固定移位线（>>5 / >>7），无除法器、无额外状态
SHIFT_LTP    = 5      # LTP 支右移（÷64）
SHIFT_LTD    = 7      # LTD 支右移（÷64）
XTAR        = 14      # STDP 参数 x_tar（v3 既有标定）
X_PRE_MAX   = 15      # 突触前迹位宽 4bit 上限（Neuron_Update_II 饱和）
X_PRE_DECAY_SHIFT = 3 # x_pre 衰减时间常数 8（Weight_Update: x_pre >> 3 带舍入）
W_MIN       = -128    # 权重下限（8bit 有符号 Q7）
W_MAX       = 127     # 权重上限

# ---- 训练规模 ----
N_TRAIN_SAMPLES = 8192    # 【本次】训练多少个样本（不是「训练到第几个」）。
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
               "SHIFT_LTP", "SHIFT_LTD")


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
               theta=None, wstats=None):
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



@torch.no_grad()
def stdp_update_rows_(W, xpre, rows):
    """分支软限幅 STDP（Diehl & Cook 2015 式 5-6 原型），两支独立移位

        base = x_pre − XTAR

        LTP (base > 0):  dw = (base × (W_MAX − w)) >> SHIFT_LTP
        LTD (base < 0):  dw = (base × (w − W_MIN)) >> SHIFT_LTD

    两支各自乘以「朝自己边界的距离」：
        LTP 靠近 W_MAX 时 (W_MAX−w)→0，增长自动停止
        LTD 靠近 W_MIN 时 (w−W_MIN)→0，衰减自动停止
    因此上下界同时被软保护。

    不动点（E[dw]=0）：
        w* = (A·W_MAX + B·W_MIN)/(A+B)，A=L+/2^SHIFT_LTP，B=L−/2^SHIFT_LTD
    实测 L+/L− = 0.0597，取 Δ=SHIFT_LTD−SHIFT_LTP=5 时 w* = 39.39。

    硬件：
        base ∈ [−14, +1]        4bit 有符号
        距离 ∈ [0, 255]         8bit 无符号
        |base × 距离| ≤ 3570    12bit
        两根固定移位线（>>4 / >>9），无除法器
    """
    if rows is None or rows.numel() == 0:
        return 0
    Wr = W.index_select(0, rows).to(torch.int32)             # [m, P]
    Xr = xpre.index_select(0, rows).to(torch.int32)          # [m, P]
    b = Xr - XTAR                                             # [m, P] ∈[−14,+1]

    pos = b > 0
    # LTP 用朝上界的距离，LTD 用朝下界的距离
    dist_ltp = (W_MAX - Wr)                                   # [m, P] ∈[0,255]
    dist_ltd = (Wr - W_MIN)                                   # [m, P] ∈[0,255]
    dw_ltp = (b * dist_ltp) >> SHIFT_LTP
    dw_ltd = (b * dist_ltd) >> SHIFT_LTD
    dw = torch.where(pos, dw_ltp,
                     torch.where(b < 0, dw_ltd, torch.zeros_like(b)))

    Wn = (Wr + dw).clamp_(W_MIN, W_MAX).to(torch.int16)
    W.index_copy_(0, rows, Wn)
    return int(rows.numel())


def _use_matmul_fast():
    """时间步内一步汇总 matmul 的逐位等价前提：
    T_REF==0 且 V_THR > (N_PIXELS-1)*W_MAX = 255*127 = 32385（每步每神经元至多发放一次）。"""
    return T_REF == 0 and V_THR > (N_PIXELS - 1) * W_MAX


def run(spikes_b, W, xpre, learn=True, theta=None, theta_update=True):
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
            # v4：分支软限幅（LTP 用上界距离，LTD 用下界距离，两支独立移位）
            stdp_update_rows_(W, xpre, f.nonzero(as_tuple=False).flatten())
            # x_pre 衰减（时间常数 8，四舍五入）：仅发放目标所在行（该目标的全部入向突触）
            # 硬件：x_pre -= shr_and_round(x_pre, 3)；非负整数下
            # shr_and_round(a,b) = floor(a/2^b) + bit_{b-1} = floor((a + 2^(b-1)) / 2^b)
            dec = xpre - ((xpre + (1 << (X_PRE_DECAY_SHIFT - 1))) >> X_PRE_DECAY_SHIFT)
            xpre.copy_(torch.where(f3, dec, xpre))

    return counts


# ----------------------------------------------------------------------------
# 4) 训练主流程（单实例串行，与硬件 train.sv 连续训练一致）
# ----------------------------------------------------------------------------
def build_eval_pool(rng_seed=EVAL_SEED, n_total=10000, n_pool=EVAL_TEST_LIMIT):
    """构造固定的评估池：从测试集中抽出 n_pool 个样本的索引（升序）。

    只用 EVAL_SEED 决定，因此每次运行、每个评估点拿到的都是同一批样本。
    """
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
          theta_init=None, wstats=None):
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
            acc, _, _, _ = protocol_evaluate(
                Wn, eval_pool, tag_hint=f"@{done_total}",
                theta_np=theta_g.cpu().numpy() if theta_g is not None else None)
            curve.append((done_total, acc))
            save_state(Wg, xpre_g, done_total, curve, len(order_all), theta_g, wstats)
            th_mean = float(theta_g.mean()) if theta_g is not None else 0.0
            th_max = float(theta_g.max()) if theta_g is not None else 0.0
            print(f"  [ckpt] 累计样本 {done_total}：导出权重+图，测试准确率 {acc*100:.2f}%"
                  f"，权重标准差 {ws['std_all']:.2f}"
                  f"（内 {ws['std_within']:.2f} / 间 {ws['std_between']:.2f}）"
                  + (f"，θ均值 {th_mean:.0f} / 最大 {th_max:.0f}" if theta_g is not None else ""),
                  flush=True)
            return acc

        t0 = time.time()
        for k, i in enumerate(order_run):
            raw = f["train_spikes"][i, :, 0, :, :].reshape(1, N_STEPS, N_PIXELS)
            spk = torch.from_numpy(raw).to(dev)
            run(spk, W, xpre, learn=True, theta=theta)
            done_in_run = k + 1
            done_total = start_total + done_in_run

            if done_in_run % 100 == 0 or done_in_run == N_TRAIN_SAMPLES:
                th_info = (f"  θ[{float(theta.mean()):.0f}/{float(theta.max()):.0f}]"
                           if theta is not None else "")
                print(f"[train] 本次 {done_in_run}/{N_TRAIN_SAMPLES}"
                      f"（累计 {done_total}）  ({time.time()-t0:.0f}s){th_info}", flush=True)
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
    curve.append((done_total_end, acc_end))

    # 训练结束落盘一次完整状态（便于下次续训）——此时 curve/wstats 均已含终点
    save_state(W, xpre, done_total_end, curve, len(order_all), theta, wstats)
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
                wstats=None, report_name="train_report.md"):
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
    lines.append(f"- **STDP 规则**: 分支软限幅 `LTP:(base)×(W_MAX−w)>>{SHIFT_LTP}`、"
                 f"`LTD:(base)×(w−W_MIN)>>{SHIFT_LTD}`；**无归一化**")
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
    lines.append(f"\n## 最终测试准确率（{EVAL_TEST_LIMIT} 样本，学习关闭，h5 泊松输入）\n")
    lines.append(f"**{acc*100:.2f}%**\n")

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
    """命令行覆盖（小规模验证用；不改文件内默认值）。"""
    ap = argparse.ArgumentParser(description="离线 STDP 训练（可覆盖规模/评估参数）")
    ap.add_argument("--n-train", type=int, default=None)
    ap.add_argument("--eval-limit", type=int, default=None)
    ap.add_argument("--assign-fraction", type=float, default=None)
    ap.add_argument("--export-every", type=int, default=None)
    ap.add_argument("--shift-ltp", type=int, default=None)
    ap.add_argument("--shift-ltd", type=int, default=None)
    ap.add_argument("--out-dir", type=str, default=None)
    ap.add_argument("--no-resume", action="store_true")
    return ap.parse_args(argv)


def _apply_cli(args):
    """把命令行值写回模块级全局。必须在 main() 最开始调用。"""
    global N_TRAIN_SAMPLES, EVAL_TEST_LIMIT, EVAL_ASSIGN_LIMIT, ASSIGN_FRACTION
    global EXPORT_EVERY_SAMPLES, OUT_DIR, STATE_FILE, WEIGHT_STATS_CSV, RESUME
    global SHIFT_LTP, SHIFT_LTD
    if args.n_train is not None:
        N_TRAIN_SAMPLES = int(args.n_train)
    if args.eval_limit is not None:
        EVAL_TEST_LIMIT = int(args.eval_limit)
    if args.assign_fraction is not None:
        ASSIGN_FRACTION = float(args.assign_fraction)
    EVAL_ASSIGN_LIMIT = max(1, int(round(EVAL_TEST_LIMIT * ASSIGN_FRACTION)))
    if args.export_every is not None:
        EXPORT_EVERY_SAMPLES = int(args.export_every)
    if args.shift_ltp is not None:
        SHIFT_LTP = int(args.shift_ltp)
    if args.shift_ltd is not None:
        SHIFT_LTD = int(args.shift_ltd)
    if args.no_resume:
        RESUME = False
    if args.out_dir:
        OUT_DIR = Path(args.out_dir).expanduser().resolve()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE = OUT_DIR / "train_state.pt"
    WEIGHT_STATS_CSV = OUT_DIR / "weight_stats.csv"


def main():
    _apply_cli(_parse_cli())
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # ---- 0. 断点判定（必须在清理产物之前读状态） ----
    st = load_state() if RESUME else None
    resume_ok = False
    start_total = 0
    W_init = xpre_init = theta_init = None
    curve = []
    wstats = []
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
            curve = list(st["curve"])
            wstats = [dict(r) for r in st.get("wstats", [])]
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
    print("SNN 在线 STDP 训练 — v4（分支软限幅 STDP）")
    print("=" * 78)
    print(f"设备: {DEVICE} (torch {torch.__version__})")
    print(f"超参数: v_thr_base={V_THR}  T_REF={T_REF}  LEAK_SHIFT={LEAK_SHIFT}  XTAR={XTAR}")
    print(f"STDP 规则: LTP dw=(base)×(W_MAX−w)>>{SHIFT_LTP}  "
          f"LTD dw=(base)×(w−W_MIN)>>{SHIFT_LTD}  （分支软限幅）")
    print(f"电导突触: E_EXC={E_EXC:.0f}  τ_ge=2^{GE_SHIFT}={2**GE_SHIFT}步  "
          f"DRIVE_SHIFT={DRIVE_SHIFT}  （膜电位由 E_EXC 天然限幅）")
    print(f"动态阈值: enable={THETA_ENABLE}  τ_θ=2^{THETA_SHIFT}={2**THETA_SHIFT}步"
          f"  ε={THETA_EPS}  θ_max={THETA_MAX}  评估冻结={THETA_FREEZE_EVAL}")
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
                theta_init=theta_init, wstats=wstats)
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
                time.time() - t_start, curve, wstats)

    print(f"\n本次耗时 {time.time()-t_start:.0f}s；日志: {log_path}")
    print(f"下次若要继续训练，直接再次运行即可（已保存断点至 {STATE_FILE.name}）")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
