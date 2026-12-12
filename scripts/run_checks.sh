#!/usr/bin/env bash
# 一键验收：引擎单测 + 真实 HTTP 端到端演练 + 现场复现脚本。
#
# 用法:
#   scripts/run_checks.sh [输出目录]
# 默认输出目录: $SOLO_CHECK_OUTPUT_DIR，未设置则 mktemp -d /tmp/solo-check.XXXXXXXX
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-${SOLO_CHECK_OUTPUT_DIR:-$(mktemp -d /tmp/solo-check.XXXXXXXX)}}"
mkdir -p "$OUT"
cd "$ROOT"

echo "== 输出目录: $OUT"
echo "== Python: $(python3 --version 2>&1)"

fail=0

echo
echo "== [1/3] 引擎级验收 (tests/test_engine.py)"
python3 -m unittest tests.test_engine -v 2>&1 | tee "$OUT/engine-tests.log" | tail -5
[ "${PIPESTATUS[0]}" -eq 0 ] || fail=1

echo
echo "== [2/3] HTTP 端到端验收 (tests/test_http_e2e.py)"
SOLO_CHECK_OUTPUT_DIR="$OUT" python3 -m unittest tests.test_http_e2e -v 2>&1 \
  | tee "$OUT/http-e2e.log" | tail -8
[ "${PIPESTATUS[0]}" -eq 0 ] || fail=1

echo
echo "== [3/3] 现场复现脚本 (scripts/replay_drill.py，自起临时服务)"
PORT="$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()')"
(
  cd "$ROOT/app" && PORT="$PORT" TICK_MS=120 exec python3 api.py
) >"$OUT/replay-server.log" 2>&1 &
SRV=$!
trap 'kill "$SRV" 2>/dev/null' EXIT
for _ in $(seq 1 100); do
  curl -sf "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 && break
  sleep 0.1
done
python3 scripts/replay_drill.py --base "http://127.0.0.1:$PORT" --out "$OUT" 2>&1 \
  | tee "$OUT/replay.log" | tail -45
[ "${PIPESTATUS[0]}" -eq 0 ] || fail=1
kill "$SRV" 2>/dev/null
trap - EXIT

echo
if [ "$fail" -eq 0 ]; then
  echo "== 全部通过。日志与证据位于 $OUT"
else
  echo "== 存在失败项，请查看 $OUT 下的日志" >&2
fi
exit "$fail"
