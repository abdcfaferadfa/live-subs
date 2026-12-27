#!/bin/bash
# --file 端到端测试：需要模型，不需要系统权限，电脑不会出声。一次跑一个，不并行。
# 用法: tests/e2e/run_e2e.sh [local|lite]     （默认 local = 本地小模型；lite 是它的旧名字，一样）
set -uo pipefail
cd "$(dirname "$0")/../.."
PROFILE="${1:-local}"
B="${BENCH:-$HOME/workspace/outputs/live-subs-2026-12/bench}"
OUT="${OUT:-$HOME/workspace/outputs/live-subs-2026-12/tmp/runs}"
PY=.venv/bin/python
fail=0
for c in music_silence news_fleurs yt_interview anime_bgm5db; do
  ./bin/livesubs start --file "$B/audio/$c.wav" --fast --profile "$PROFILE" --tag e2e --quiet --out "$OUT" >/dev/null 2>&1
  code=$?
  res=$($PY tests/e2e/check.py "$OUT/$c.e2e.jsonl" "$B/audio/$c.ref.txt" "$B/asr/apple/$c.vad.txt")
  verdict=$($PY - "$c" "$code" "$res" <<'PY'
import json, sys
c, code, r = sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3])
# 没中文的句子最多容许 1 句（护栏偶尔会清空一句乱码），而且不能有翻译出错 / 跳过的
ok = code == 0 and len(r["no_zh"]) <= 1 and not [s for s in r["bad_status"] if s != "guard_empty"]
if c == "music_silence":
    ok = ok and r["kept"] == 0
else:
    ok = ok and r["kept"] > 0 and r["cer_pct"] <= r["baseline_cer_pct"] + 3
if c == "anime_bgm5db":
    ok = ok and r["max_ja_chars"] <= 60
print("通过" if ok else "失败")
PY
)
  echo "$verdict  $c  $res"
  [ "$verdict" = "通过" ] || fail=1
done
exit $fail
