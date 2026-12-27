"""启动 / 核对 / 关闭子进程，查端口，查内存。"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import time
import wave
from pathlib import Path

from . import paths


def proc_info(pid: int) -> tuple[str, str] | None:
    """(启动时间, 完整命令行)；进程不在返回 None。"""
    try:
        out = subprocess.run(["ps", "-o", "lstart=,command=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5).stdout.strip()
    except Exception:
        return None
    if not out:
        return None
    # lstart 形如 "Sun Dec 27 04:30:12 2026"：5 段
    parts = out.split(None, 5)
    if len(parts) < 6:
        return None
    return " ".join(parts[:5]), parts[5]


def rss_mb(pid: int) -> float | None:
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
        return round(int(out.strip()) / 1024, 1)
    except Exception:
        return None


def describe(pid: int, name: str) -> dict:
    info = proc_info(pid)
    return {"name": name, "pid": pid, "lstart": info[0] if info else "", "cmd": info[1] if info else ""}


def same_process(rec: dict) -> bool:
    """state.json 里登记的那个进程现在还是不是它（pid 在、启动时间一样、命令行一样）。"""
    info = proc_info(int(rec.get("pid", 0)))
    return bool(info and rec.get("lstart") and info[0] == rec["lstart"] and info[1] == rec.get("cmd"))


def kill_verified(rec: dict, wait: float = 5.0) -> bool:
    if not same_process(rec):
        return False
    pid = int(rec["pid"])
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if proc_info(pid) is None:
            return True
        time.sleep(0.1)
    if same_process(rec):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return True


def read_state() -> dict:
    try:
        return json.loads(paths.STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_state(state: dict):
    paths.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = paths.STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, paths.STATE_FILE)


def write_pid_file(pid: int) -> bool:
    """PID 文件两行：进程号、它的启动时间。核对时两样都要对上，不靠命令行里的字样
    （前台模式 `livesubs start --foreground` 的命令行里没有 livesubs.engine）。"""
    info = proc_info(pid)
    if info is None:
        return False
    paths.STATE_DIR.mkdir(parents=True, exist_ok=True)
    # 临时文件名带上写的人的进程号：启动时父进程和 engine 会各写一遍，不能抢同一个临时文件
    tmp = paths.PID_FILE.with_suffix(f".pid.{os.getpid()}.tmp")
    tmp.write_text(f"{pid}\n{info[0]}\n", encoding="utf-8")
    os.replace(tmp, paths.PID_FILE)
    return True


def read_pid_file() -> tuple[int, str] | None:
    try:
        lines = paths.PID_FILE.read_text(encoding="utf-8").splitlines()
        return int(lines[0].strip()), (lines[1].strip() if len(lines) > 1 else "")
    except Exception:
        return None


def remove_pid_file(pid: int | None = None):
    """pid 给了就只在文件里记的是它时才删（别删掉别人的）。"""
    rec = read_pid_file()
    if pid is not None and rec is not None and rec[0] != pid:
        return
    try:
        paths.PID_FILE.unlink()
    except OSError:
        pass


def engine_pid() -> int | None:
    """正在跑的 engine 的 pid（核对过：进程在、启动时间和 PID 文件里记的一样、命令行是 livesubs）。"""
    rec = read_pid_file()
    if rec is None:
        return None
    pid, lstart = rec
    info = proc_info(pid)
    if info is None or "livesubs" not in info[1]:
        return None
    if lstart:
        return pid if info[0] == lstart else None
    return pid if "livesubs.engine" in info[1] else None      # 旧格式（只有一行 pid）


class LockBusy(Exception):
    pass


@contextlib.contextmanager
def control_lock(timeout: float = 30.0):
    """start / stop 互斥：两条命令挨得很近时，不会各起一套、也不会互相删对方的 PID 文件。
    等了 timeout 秒还拿不到就抛 LockBusy（不能不拿锁就往下做）。"""
    paths.STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(paths.STATE_DIR / "control.lock", "w")
    end = time.monotonic() + timeout
    got = False
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.monotonic() >= end:
                    raise LockBusy()
                time.sleep(0.1)
        yield got
    finally:
        if got:
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def orphans() -> list[dict]:
    """engine 已经不在了，但它启动的子进程还活着的那些。"""
    if engine_pid() is not None:
        return []
    return [rec for rec in read_state().get("children", []) if same_process(rec)]


def cleanup_orphans() -> int:
    n = 0
    for rec in orphans():
        if kill_verified(rec):
            n += 1
    if n or (engine_pid() is None and paths.PID_FILE.exists()):
        remove_pid_file()
        st = read_state()
        if st:
            st["running"] = False
            st["children"] = []
            write_state(st)
    return n


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def port_owner(port: int) -> str:
    try:
        out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True,
                             timeout=5).stdout.strip().splitlines()
        if len(out) >= 2:
            f = out[1].split()
            return f"pid {f[1]}，{f[0]}"
    except Exception:
        pass
    return "不知道是谁"


def memory_status() -> dict:
    """系统空闲内存百分比 + 交换内存已用多少 GB。"""
    res = {"free_pct": None, "swap_used_gb": None}
    try:
        out = subprocess.run(["memory_pressure", "-Q"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if "free percentage" in line:
                res["free_pct"] = int(line.rsplit(":", 1)[1].strip().rstrip("%"))
    except Exception:
        pass
    try:
        out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=5).stdout
        used = out.split("used =")[1].split()[0]
        res["swap_used_gb"] = round(float(used.rstrip("M")) / 1024, 1)
    except Exception:
        pass
    return res


def memory_tight(mem: dict | None = None) -> bool:
    """内存紧不紧。默认档只有 1.8B 小模型（约 1.5 GB），启动时不为这个警告，只在 doctor 里提一句。"""
    mem = mem or memory_status()
    return (mem["free_pct"] is not None and mem["free_pct"] < 25) or \
           (mem["swap_used_gb"] is not None and mem["swap_used_gb"] > 8)


def memory_warning_7b(mem: dict | None = None) -> str:
    """用 7B 模型的档位启动时的内存提醒（每次都提醒；内存已经偏紧时说得更重）。"""
    mem = mem or memory_status()
    if memory_tight(mem):
        return (f"7B 模型要占约 5.7 GB 内存，而现在内存已经偏紧（空闲 {mem['free_pct']}%，交换内存已用 "
                f"{mem['swap_used_gb']} GB），字幕和整台电脑都可能变卡。建议先关掉几个不用的程序，"
                "或者改用默认档（去掉 --profile local7b）")
    return ("7B 模型要占约 5.7 GB 内存，16G 内存的电脑上会比较挤。"
            "觉得卡就 livesubs stop，改用默认档（去掉 --profile local7b）")


class LlamaServer:
    def __init__(self, name: str, model: Path, port: int, ctx: int, log_path: Path):
        self.name = name
        self.model = Path(model)
        self.port = port
        self.ctx = ctx
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None

    def start(self):
        exe = shutil.which("llama-server")
        if not exe:
            raise RuntimeError("没找到 llama-server，请先运行 brew install llama.cpp")
        if port_in_use(self.port):
            raise RuntimeError(f"{self.port} 端口被别的程序占着（{port_owner(self.port)}）。请关掉它，或在配置里换端口")
        rotate(self.log_path)
        log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [exe, "-m", str(self.model), "-c", str(self.ctx), "-ngl", "99", "-np", "1",
             "--host", "127.0.0.1", "--port", str(self.port), "--no-webui"],
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        log.close()

    def wait_ready(self, timeout: float = 60.0) -> bool:
        import httpx
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.proc is None or self.proc.poll() is not None:
                return False
            try:
                r = httpx.get(f"http://127.0.0.1:{self.port}/health", timeout=1.0)
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        return False

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        p = self.proc
        if p is None:
            return
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
        self.proc = None


def rotate(path: Path, max_bytes: int = 5_000_000, keep: int = 3):
    """日志超过 5 MB 就轮换，留 3 份。"""
    try:
        if path.stat().st_size < max_bytes:
            return
    except OSError:
        return
    for i in range(keep - 1, 0, -1):
        src = path.with_name(f"{path.name}.{i}")
        if src.exists():
            os.replace(src, path.with_name(f"{path.name}.{i + 1}"))
    os.replace(path, path.with_name(f"{path.name}.1"))


def make_selftest_wav(path: Path | None = None) -> Path:
    """1 秒 440 Hz 的测试音（启动自测用，播放音量只有 1%）。"""
    import numpy as np
    path = path or paths.SELFTEST_WAV
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.arange(44100) / 44100.0
    env = np.minimum(1.0, np.minimum(t, 1.0 - t) * 20)
    data = (np.sin(2 * np.pi * 440 * t) * env * 0.5 * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(data.tobytes())
    return path


def capture_selftest(seconds: int = 3) -> dict:
    """抓声音自测：小声放一段测试音，看 syscap 抓到的是不是全 0。"""
    wav = make_selftest_wav()
    syscap = paths.BIN / "syscap"
    if not syscap.exists():
        return {"ok": False, "error": "syscap 还没编译，请先运行 livesubs setup"}
    p = None
    try:
        p = subprocess.Popen([str(syscap), "--seconds", str(seconds), "--quiet", "--zero-rebuild-secs", "0"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        time.sleep(0.4)
        subprocess.run(["afplay", "-v", "0.01", str(wav)], timeout=10)     # 超时它会自己把 afplay 杀掉
        _, err = p.communicate(timeout=seconds + 5)
    except Exception as e:
        # 自己启动的 syscap 不能留在后台（比如卡在系统权限弹窗上不退）
        if p is not None and p.poll() is None:
            p.kill()
            try:
                p.wait(timeout=2)
            except Exception:
                pass
        hint = "（可能卡在系统权限弹窗上）" if isinstance(e, subprocess.TimeoutExpired) else ""
        return {"ok": False, "error": f"自测没跑成{hint}：{e}"}
    done = None
    for line in err.decode("utf-8", "replace").splitlines():
        if line.startswith("{") and '"done"' in line:
            try:
                done = json.loads(line)
            except ValueError:
                pass
    if done is None:
        return {"ok": False, "error": "syscap 没有正常结束：" + err.decode("utf-8", "replace")[-300:]}
    return {"ok": done.get("nonzero", 0) > 0, "nonzero": done.get("nonzero", 0), "peak": done.get("peak", 0)}


PERMISSION_HELP = (
    "可能没有「系统音频录制」权限。请打开：系统设置 → 隐私与安全性 → 屏幕与系统音频录制 → "
    "下面「仅系统音频录制」→ 点 + 把你启动 livesubs 的那个终端 App（Terminal / iTerm / VS Code）加进去并打开，"
    "然后重开那个终端再试。")
