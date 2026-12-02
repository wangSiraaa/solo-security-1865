#!/usr/bin/env bash
# 一键运行归卷登记台回归测试与题设全流程演练。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

echo "== 1/2 单元/不变量测试（含既有 museum_update 8 个 + 归卷登记台） =="
python3 -m unittest discover -s tests -v

echo
echo "== 2/2 小练习全流程演练（生成 guijuan_lab/演练报告.md） =="
python3 -m guijuan_desk.drill

echo
echo "完成。报告：$ROOT/guijuan_lab/演练报告.md"
echo "结构化结果：$ROOT/guijuan_lab/drill-result.json"
