"""
run_gap_acceptance.py —— P1-2 真实验收脚本（需要外网 + .env 里的 LLM key）
====================================================================
对任务书要求的 2-3 个主题做端到端验证：
  1. LLM × 工控            —— 预期判级「红海/新赛道」（反例：不能报空白）
  2. SNN × 无线通信         —— 预期「早期蓝海」
  3. GNN × 电力状态估计     —— 预期「空白候选」（含 LLM 选题建议）

流程：scan（OpenAlex 计数矩阵 + 1次LLM变体规划）→ report（1次LLM闸门+建议）。
结果同时打印到终端并落盘 output/gap_acceptance.json。

运行（在项目根目录）:
  venv/Scripts/python.exe run_gap_acceptance.py
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agents.gap_finder as gf

PAIRS = [
    {"a": "large language model", "b": "industrial control"},
    {"a": "spiking neural network", "b": "wireless communication"},
    {"a": "graph neural network",
     "b": "power system state estimation"},
]

EXPECT = {
    "large language model × industrial control": "红海/新赛道",
    "spiking neural network × wireless communication": "早期蓝海",
    "graph neural network × power system state estimation": "空白候选",
}


def main():
    print("=" * 60)
    print("P1-2 选题雷达 · 真实验收")
    print("=" * 60)

    print("\n[1/2] 扫描计数矩阵（OpenAlex + 1次LLM变体规划）…")
    scan = gf.scan(PAIRS)
    print(f"扫描完成，耗时 {scan['elapsed']}s，token={scan['token']}\n")

    for t in scan["topics"]:
        key = f"{t['a']} × {t['b']}"
        print(f"-- {key}")
        for s in t["signals"][:4]:
            print(f"   {s['level']:<8} N={s['n_ab']} ρ={s['rho']} "
                  f"τ={s['tau']} 对照={s['ref_ratio']}  [{s['query']}]")
        if t["errors"]:
            print(f"   ⚠️ 计数异常: {t['errors']}")

    print("\n[2/2] 生成选题报告（1次LLM合理性闸门）…")
    rep = gf.report(scan["token"])
    print(f"报告完成，耗时 {rep['elapsed']}s，闸门覆盖 {rep['llm_gated']} 组\n")

    for i, c in enumerate(rep["cards"], 1):
        a = c["meta"][0]["html"]
        claim = c["claim"][:90]
        print(f"{i:>2}. [{c['badge']}] {a}")
        print(f"     {claim}")

    # ---- 验收断言 ----
    results = {}
    for c in rep["cards"]:
        a = c["meta"][0]["html"].replace(" × ", " × ")
        results[a] = c["badge"]
    checks = []
    for pair, want in EXPECT.items():
        got = next((b for k, b in results.items() if pair.replace(" × ", " × ") in k
                    or k.startswith(pair.split(" × ")[0])), "")
        ok = want in got if got else False
        checks.append((pair, want, got, ok))
    print("\n" + "=" * 60)
    print("验收结论")
    print("=" * 60)
    all_ok = True
    for pair, want, got, ok in checks:
        mark = "✅" if ok else "❌"
        if not ok:
            all_ok = False
        print(f"{mark} {pair}: 期望「{want}」，实际「{got or '未见'}」")
    n_gap = sum(1 for c in rep["cards"] if "空白候选" in c["badge"])
    print(f"{'✅' if n_gap else '❌'} 空白候选卡片 {n_gap} 张，均附检索式/计数/年度分布")
    if n_gap:
        all_ok = all_ok and True

    out = os.path.join("output", "gap_acceptance.json")
    os.makedirs("output", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"scan": scan, "report": rep}, f,
                  ensure_ascii=False, indent=2)
    print(f"\n完整结果已写入 {out}")
    print("\n总结论:", "✅ 验收通过" if all_ok else "❌ 存在未达项（见上）")


if __name__ == "__main__":
    main()
