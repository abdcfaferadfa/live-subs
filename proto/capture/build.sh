#!/bin/bash
# 只用 Command Line Tools 就能编（不需要 Xcode）。
# Info.plist 直接塞进二进制的 __TEXT,__info_plist 段，里面有 NSAudioCaptureUsageDescription。
set -euo pipefail
cd "$(dirname "$0")"
swiftc -O -swift-version 5 -target arm64-apple-macos14.2 \
  -framework CoreAudio -framework AVFoundation \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker Info.plist \
  syscap.swift -o syscap
# ad-hoc 签名（不需要开发者账号），固定 identifier
codesign -s - -f --identifier local.live-subs.syscap syscap
echo "built: $(pwd)/syscap"
