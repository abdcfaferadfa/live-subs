"""给 overlay 发 JSON（一行一个）。"""
from __future__ import annotations

import json
import subprocess
import threading


class Overlay:
    def __init__(self, binary: str, overlay_cfg: dict, pos_file: str, reset_position: bool = False,
                 on_exit=None, stderr=None):
        args = [binary, "--config", json.dumps(overlay_cfg), "--pos-file", pos_file]
        if reset_position:
            args.append("--reset-position")
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stderr=stderr, stdout=subprocess.DEVNULL)
        self._lock = threading.Lock()
        self.closed = False
        if on_exit:
            threading.Thread(target=lambda: on_exit(self.proc.wait()), name="overlay-wait", daemon=True).start()

    def _send(self, obj: dict):
        if self.closed:
            return
        try:
            with self._lock:
                self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
                self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def set(self, id: int, ja: str, ja_final: bool, zh: str = "", zh_final: bool = False):
        self._send({"op": "set", "id": id, "ja": ja, "ja_final": ja_final, "zh": zh, "zh_final": zh_final})

    def drop(self, id: int):
        self._send({"op": "drop", "id": id})

    def status(self, text: str, level: str = "info", ttl: float = 4):
        self._send({"op": "status", "text": text, "level": level, "ttl": ttl})

    def clear(self):
        self._send({"op": "clear"})

    def snapshot(self, path: str):
        self._send({"op": "snapshot", "path": path})

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()


class NullOverlay:
    """--no-overlay / --fast 时用：什么都不做。"""
    closed = False
    proc = None

    def set(self, *a, **k): pass
    def drop(self, *a, **k): pass
    def status(self, *a, **k): pass
    def clear(self): pass
    def snapshot(self, path): pass
    def close(self): pass
