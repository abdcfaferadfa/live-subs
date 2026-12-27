"""两种声音来源：syscap（实时抓系统声音）和 ffmpeg（--file 读文件）。都给出 512 点一帧的 s16le。"""
from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time

from . import paths

FRAME_BYTES = 1024          # 512 个 int16
FRAME_SECS = 512 / 16000
ZERO_FRAME = b"\x00" * FRAME_BYTES


def _read_exact(f, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


class FileSource:
    """ffmpeg 把任何格式转成 16 kHz 单声道。realtime=True 时按真实速度一帧一帧给。"""

    def __init__(self, path: str, tail_secs: float = 1.0):
        self.path = path
        # 报错写到临时文件里：用管道的话没人读，报错一多（超过 64 KB）ffmpeg 就会卡住
        # 这个临时文件没有名字、关掉就消失；也放在 data/ 里，不用系统的临时目录
        paths.STATE_DIR.mkdir(parents=True, exist_ok=True)
        self._err = tempfile.TemporaryFile(dir=paths.STATE_DIR)
        self.proc = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
            stdout=subprocess.PIPE, stderr=self._err)
        self.tail_left = int(round(tail_secs / FRAME_SECS))   # 文件放完后再补这么多帧的 0
        self.frames = 0
        self.eof = False

    def read_frame(self) -> bytes | None:
        """拉模式（--fast）用。放完返回 None。"""
        if not self.eof:
            data = _read_exact(self.proc.stdout, FRAME_BYTES)
            if len(data) == FRAME_BYTES:
                self.frames += 1
                return data
            self.eof = True
            if data:                         # 最后不满一帧：补 0 凑齐
                self.frames += 1
                return data + b"\x00" * (FRAME_BYTES - len(data))
        if self.tail_left > 0:
            self.tail_left -= 1
            return ZERO_FRAME
        return None

    def start_thread(self, put):
        """推模式（真实速度）：put(("audio", frame, wall)) … put(("eof",))。"""
        def run():
            t0 = time.monotonic()
            i = 0
            while True:
                frame = self.read_frame()
                if frame is None:
                    break
                i += 1
                due = t0 + i * FRAME_SECS - time.monotonic()
                if due > 0:
                    time.sleep(due)
                put(("audio", frame, time.monotonic()))
            put(("eof",))
        threading.Thread(target=run, name="file-source", daemon=True).start()

    def error_text(self) -> str:
        try:
            self.proc.wait(timeout=2)
        except Exception:
            pass
        try:
            self._err.seek(0)
            return self._err.read(4000).decode("utf-8", "replace").strip()
        except Exception:
            return ""

    def stop(self):
        try:
            self.proc.kill()
            self.proc.wait(timeout=2)
        except Exception:
            pass


class SyscapSource:
    """抓系统声音。stderr 上的 JSON 状态行变成 ("cap", dict) 事件，其余写进日志。"""

    def __init__(self, binary: str, zero_rebuild_secs: int = 10, pids=(), log=None):
        args = [binary, "--zero-rebuild-secs", str(zero_rebuild_secs)]
        for p in pids:
            args += ["--pid", str(p)]
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.log = log
        self.stopped = False

    def start_thread(self, put, gen: int = 0):
        def audio():
            out = self.proc.stdout
            while True:
                data = _read_exact(out, FRAME_BYTES)
                if len(data) < FRAME_BYTES:
                    break
                put(("audio", data, time.monotonic()))
            rc = self.proc.wait()
            put(("exit", "syscap", gen, rc))

        def status():
            for raw in self.proc.stderr:
                line = raw.decode("utf-8", "replace").rstrip()
                if line.startswith("{"):
                    try:
                        put(("cap", json.loads(line)))
                        continue
                    except ValueError:
                        pass
                if self.log:
                    self.log.info(line)
        threading.Thread(target=audio, name="syscap-audio", daemon=True).start()
        threading.Thread(target=status, name="syscap-status", daemon=True).start()

    def stop(self):
        self.stopped = True
        try:
            self.proc.terminate()
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        except Exception:
            pass
