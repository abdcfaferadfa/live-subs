#!/bin/bash
# 编译三个 Swift 小程序到 bin/。只需要 Command Line Tools（不需要完整 Xcode）。
# 可以重复运行；源码没变就跳过。
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p bin

needs() { [ ! -x "$1" ] || [ "$2" -nt "$1" ] || [ "${FORCE:-0}" = 1 ]; }

if needs bin/syscap swift/syscap/syscap.swift; then
  echo "编译 syscap（抓声音）…"
  # Info.plist 直接塞进二进制，里面有系统要看的「为什么要录系统声音」说明
  swiftc -O -swift-version 5 -target arm64-apple-macos14.2 \
    -framework CoreAudio -framework AVFoundation -framework AppKit \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker swift/syscap/Info.plist \
    swift/syscap/syscap.swift -o bin/syscap
  codesign -s - -f --identifier local.live-subs.syscap bin/syscap 2>/dev/null
fi

if needs bin/asrd swift/asrd/asrd.swift; then
  echo "编译 asrd（识别）…"
  swiftc -O -swift-version 5 -parse-as-library swift/asrd/asrd.swift -o bin/asrd
fi

if needs bin/overlay swift/overlay/overlay.swift; then
  echo "编译 overlay（字幕窗）…"
  swiftc -O -swift-version 5 swift/overlay/overlay.swift -o bin/overlay
fi
echo "Swift 程序已就绪：$(pwd)/bin/{syscap,asrd,overlay}"
