#!/usr/bin/env bash
# 可选门禁：校验 TypeScript SDK 与 VS Code/shared 编辑器桥的测试、类型与构建。
#
# 不在默认离线门禁内：需要 Node >= 22.6、npm 以及安装依赖所需的网络。
# 用途与脚本约定见 scripts/README.md；说明见 BUILD.md §6 与 §P1-3。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if ! command -v npm >/dev/null 2>&1; then
  echo "check_frontends: 未找到 npm（需要 Node >= 22.6）" >&2
  exit 2
fi

check_workspace() {
  local dir="$1"
  echo "== $dir: npm ci / test / typecheck / build =="
  (
    cd "$ROOT/$dir"
    npm ci --no-audit --no-fund
    npm test
    npm run typecheck
    npm run build
  )
}

check_workspace "typescript-sdk"
check_workspace "editors"
