#!/bin/bash
# live-subs 一键安装。可以重复运行：已经做过的步骤会跳过。
# 不用 sudo，不装开机自启，不改系统声音设置。
#
#   ./install.sh            全部装（翻译模型只下 1.8B 小模型，1.1 GB）
#   ./install.sh --with-7b  另外再下可选的 7B 大模型（5.1 GB），下了才能用 --profile local7b。
#                           它翻得好一点，但要占约 5.7 GB 内存，16G 内存的电脑上会明显变卡。
#   ./install.sh --lang en  语音包下英语的（默认日语）。以后想加别的语言：livesubs setup --lang ko
# 以前的 ./install.sh --lite 现在和不带参数一样（带上也不报错）。
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"
WITH_7B=0
LANG_ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --with-7b) WITH_7B=1 ;;
    --lite) ;;
    --lang) [ $# -ge 2 ] || { echo "--lang 后面要写语言，例如 --lang en"; exit 2; }; LANG_ARGS=(--lang "$2"); shift ;;
    *) echo "不认识的参数：$1（可以用的：--with-7b、--lang en）"; exit 2 ;;
  esac
  shift
done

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
fetch() {  # 文件名 字节数 sha256 地址
  local f="models/$1" want="$2" sha="$3" url="$4"
  local have=0; [ -f "$f" ] && have=$(stat -f %z "$f")
  # 大小对、并且以前核对过指纹（留了个 .ok 记号）就不再重算
  if [ "$have" = "$want" ] && [ -f "$f.ok" ]; then echo "  ✓ $1"; return; fi
  if [ "$have" != "$want" ]; then
    rm -f "$f.ok"
    echo "  正在下载 $1（$((want / 1000000)) MB）…"
    curl -L -C - --fail --progress-bar -o "$f" "$url"
    have=$(stat -f %z "$f")
    [ "$have" = "$want" ] || { echo "  ✗ $1 大小不对（$have，应为 $want）。再运行一次本脚本接着下"; exit 1; }
  fi
  echo "  正在核对 $1 的指纹（sha256）…"
  local got; got=$(shasum -a 256 "$f" | cut -d' ' -f1)
  [ "$got" = "$sha" ] || { echo "  ✗ $1 内容不对（下载坏了）。请删掉 $ROOT/$f 再运行一次本脚本"; exit 1; }
  : > "$f.ok"
  echo "  ✓ $1"
}
fetch Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf 1133080672 \
  857a2c94c3026d19f4e207863182ccddc8cc5a8adabaee8ecca351b1a8947597 \
  https://huggingface.co/febilly/Hy-MT3-1.8B-StreamRevise-GGUF/resolve/main/Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf
if [ "$WITH_7B" = 1 ]; then
  fetch Hy-MT3-7B-Q4_K_M.gguf 5145531232 \
    e08a5098918c6615e1a84fbe714637237bfdc832e17761bdde4bb65878eb17c9 \
    https://huggingface.co/tencent/Hy-MT3-7B-GGUF/resolve/main/Hy-MT3-7B-Q4_K_M.gguf
elif [ -f models/Hy-MT3-7B-Q4_K_M.gguf ]; then
  echo "  ✓ 可选的 7B 模型已经在了（--profile local7b 可以用）"
else
  echo "  – 可选的 7B 模型没下载（默认不下）。想用 --profile local7b 再运行：./install.sh --with-7b"
fi

say "4/5 编译 + 语音包 + 默认配置"
./bin/livesubs setup ${LANG_ARGS[@]+"${LANG_ARGS[@]}"}

say "5/5 跑一遍单元测试"
.venv/bin/python -m pytest -q -m "not slow" 2>&1 | tail -1

echo
echo "装好了。"
echo "  开字幕：$ROOT/bin/livesubs start${LANG_ARGS[*]:+ ${LANG_ARGS[*]}}"
echo "  关字幕：$ROOT/bin/livesubs stop"
echo "  自检：  $ROOT/bin/livesubs doctor"
echo "说明书：$ROOT/README.md"
