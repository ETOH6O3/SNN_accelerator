# -*- coding: utf-8 -*-
"""仅评估：从已训练导出的权重 txt（硬件 12bit 突触字格式）加载权重，
按 Diehl & Cook 2015 §2.6 做类别指派 + 测试集分类，输出准确率/混淆矩阵/报告。
不重新训练。用法：python eval_only.py [权重txt路径]
"""
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import numpy as np
import torch
import h5py

import v1_offline_train_sim as sim

DEVICE = sim.DEVICE


def load_weights_from_txt(path):
    """12bit 突触字 txt → W [neuron, pixel] int16（Q7）"""
    words = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            words.append(int(s, 16))
    assert len(words) == sim.N_PIXELS * sim.N_NEURONS, f"行数 {len(words)} != 65536"
    words = np.array(words, dtype=np.uint16)
    w8 = (words & 0xFF).astype(np.int8)
    return w8.reshape(sim.N_PIXELS, sim.N_NEURONS).T.astype(np.int16)


def main():
    w_path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if w_path is None:
        # 主流程导出的固定文件名；也兼容旧版的 ram_data_offline_<N>.txt
        fixed = sim.OUT_DIR / "ram_data_offline.txt"
        cands = sorted(sim.OUT_DIR.glob("ram_data_offline_*.txt"))
        if fixed.exists():
            w_path = fixed
        elif cands:
            w_path = cands[-1]
        else:
            sys.exit(f"未指定权重，且 {sim.OUT_DIR} 下未找到 ram_data_offline.txt")
    print(f"评估权重: {w_path}")

    W = load_weights_from_txt(w_path)
    print(f"权重统计: min={W.min()} max={W.max()} mean={W.mean():.2f} "
          f"正值占比={(W > 0).mean():.3f}")

    acc, cm, neuron_class, per_class_n = sim.evaluate(W)
    # 与训练过程曲线完全同一协议：评估池按 EVAL_SEED 重建，指派子集固定 1/8，
    # 分类测试用评估池全体。因此本结果可与训练报告里的曲线直接对比。
    sim.save_report(acc, cm, neuron_class, per_class_n, W,
                    sim.N_TRAIN_SAMPLES, 0.0, curve=[],
                    report_name=f"eval_{w_path.stem}.md")
    print(f"评估完成，准确率 {acc*100:.2f}%")


if __name__ == "__main__":
    main()
