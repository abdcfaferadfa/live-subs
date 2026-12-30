"""和 asrd 的收发协议。"""
from __future__ import annotations

import json
import struct
import subprocess
import threading


def pack_frame(kind: bytes, payload: bytes = b"") -> bytes:
    """1 字节类型 + 4 字节小端长度 + 内容。"""
    if len(kind) != 1:
        raise ValueError("类型必须是 1 个字节")
    return kind + struct.pack("<I", len(payload)) + payload


def unpack_frames(data: bytes) -> tuple[list[tuple[bytes, bytes]], bytes]:
    """拆帧（测试和调试用）。返回 (帧列表, 剩下不够一帧的字节)。"""
    out = []
    off = 0
    while len(data) - off >= 5:
        kind = data[off:off + 1]
        (n,) = struct.unpack_from("<I", data, off + 1)
        if len(data) - off - 5 < n:
            break
        out.append((kind, data[off + 5:off + 5 + n]))
        off += 5 + n
    return out, data[off:]


def audio_frame(pcm: bytes) -> bytes:
    return pack_frame(b"A", pcm)


def flush_frame(seq: int) -> bytes:
    return pack_frame(b"F", struct.pack("<I", seq))


def end_frame() -> bytes:
    return pack_frame(b"E")


class AsrClient:
    """启动 asrd，把它吐的 JSON 行交给 on_event(dict)。on_exit(returncode) 在它退出时调。"""

    def __init__(self, binary: str, locale: str, mode: str, on_event, on_exit, stderr=None):
        self.proc = subprocess.Popen([binary, locale, "--mode", mode], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=stderr)
        self.on_event = on_event
        self.on_exit = on_exit
        self.ready = threading.Event()
        self.dictation = False         # 走的是系统「听写」识别器（俄、泰、越等语言）
        self.closed = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read, name="asrd-reader", daemon=True)
        self._thread.start()

    def _read(self):
        try:
            for line in self.proc.stdout:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("t") == "ready":
                    self.dictation = bool(ev.get("dictation"))
                    self.ready.set()
                self.on_event(ev)
        finally:
            rc = self.proc.wait()
            self.on_exit(rc)

    def _write(self, data: bytes) -> bool:
        if self.closed:
            return False
        try:
            with self._lock:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    def send_audio(self, pcm: bytes) -> bool:
        return self._write(audio_frame(pcm))

    def send_flush(self, seq: int) -> bool:
        return self._write(flush_frame(seq))

    def close(self, timeout: float = 3.0):
        """发 E，等它把剩下的吐完再退出；不退就杀。"""
        if self.closed:
            return
        self._write(end_frame())
        self.closed = True
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def join_reader(self, timeout: float = 0.5):
        """等读线程把它最后吐的几行交完。"""
        self._thread.join(timeout)

    def kill(self):
        self.closed = True
        try:
            self.proc.kill()
        except OSError:
            pass
