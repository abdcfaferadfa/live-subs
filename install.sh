#!/bin/bash
# live-subs 一键安装。可以重复运行：已经做过的步骤会跳过。
# 不用 sudo，不装开机自启，不改系统声音设置。
#
#   ./install.sh            全部装（翻译模型只有一个 1.8B 小模型，1.1 GB）
# 以前的 ./install.sh --lite 现在和不带参数一样（带上也不报错）。
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"

say() { printf '\n== %s\n' "$1"; }
need() { command -v "$1" >/dev/null 2>&1; }

say "1/5 检查工具"
if ! need swiftc; then
  echo "没有 swiftc。请先运行：xcode-select --install（装好后再运行本脚本）"; exit 1
fi
if ! need brew; then
  echo "没有 Homebrew。请先按 https://brew.sh 装好，再运行本脚本"; exit 1
fi
for pkg in uv ffmpeg llama.cpp; do
  exe=$pkg; [ "$pkg" = "llama.cpp" ] && exe=llama-server
  if need "$exe"; then echo "  ✓ $exe"; else echo "  正在装 $pkg …"; brew install "$pkg"; fi
done

say "2/5 Python 环境（.venv，Python 3.12）"
[ -x .venv/bin/python ] || uv venv --python 3.12 .venv
uv pip install --quiet --python .venv/bin/python -e ".[dev]"
echo "  ✓ 依赖已装好"

say "3/5 翻译模型（放在 models/，断了可以接着下）"
mkdir -p models
fetch() {  # 文件名 字节数 地址
  local f="models/$1" want="$2" url="$3"
  local have=0; [ -f "$f" ] && have=$(stat -f %z "$f")
  if [ "$have" = "$want" ]; then echo "  ✓ $1"; return; fi
  echo "  正在下载 $1（$((want / 1000000)) MB）…"
  curl -L -C - --fail --progress-bar -o "$f" "$url"
  have=$(stat -f %z "$f")
  [ "$have" = "$want" ] || { echo "  ✗ $1 大小不对（$have，应为 $want）。再运行一次本脚本接着下"; exit 1; }
  echo "  ✓ $1"
}
fetch Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf 1133080672 \
  https://huggingface.co/febilly/Hy-MT3-1.8B-StreamRevise-GGUF/resolve/main/Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf

say "4/5 编译 + 语音包 + 默认配置"
./bin/livesubs setup

say "5/5 跑一遍单元测试"
.venv/bin/python -m pytest -q -m "not slow" 2>&1 | tail -1

echo
echo "装好了。"
echo "  开字幕：$ROOT/bin/livesubs start"
echo "  关字幕：$ROOT/bin/livesubs stop"
echo "  自检：  $ROOT/bin/livesubs doctor"
echo "说明书：$ROOT/README.md"
