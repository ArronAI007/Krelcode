#!/usr/bin/env bash
# 最小闭环冒烟：不联网、不需要 API key，验证 CLI 入口能跑完一次 tool-call 循环。
#
# 用法：scripts/harness_smoke.sh
# 退出码：0 = 通过；非 0 = 失败（CI 可直接使用）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
WORK="$(mktemp -d)"

cleanup() {
  rm -rf "$WORK"
}
trap cleanup EXIT

printf 'def div(a, b):\n    return a / b\n' > "$WORK/calc.py"

OUTPUT="$(
  cd "$ROOT"
  PYTHONPATH="$ROOT/src" "$PYTHON" -m krelcode \
    --mock \
    --workspace "$WORK" \
    --no-sandbox \
    -m "读取 calc.py 并总结" </dev/null
)" || {
  echo "harness smoke: CLI 退出码非 0" >&2
  exit 1
}

if [ -z "${OUTPUT//[[:space:]]/}" ]; then
  echo "harness smoke: 输出为空，未证明闭环成立" >&2
  exit 1
fi

if [ ! -f "$WORK/calc.py" ]; then
  echo "harness smoke: 工作区文件被意外删除" >&2
  exit 1
fi

echo "harness smoke: OK"
echo "$OUTPUT" | tail -n 3
