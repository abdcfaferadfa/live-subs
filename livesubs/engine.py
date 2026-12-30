"""主循环：声音 → VAD → 切句 → 识别 → 过滤 → 翻译 → 字幕窗 / 记录。

用法（一般不直接调，走 bin/livesubs）：python -m livesubs.engine '<JSON 选项>'
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import logging
import logging.handlers
import os
import queue
import signal
import statistics
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import config as config_mod
from . import filters, paths, procs
from .asr_client import AsrClient
from .audio_source import FRAME_SECS, ZERO_FRAME, FileSource, SyscapSource
from .overlay_client import NullOverlay, Overlay
from .recorder import Recorder
from .segmenter import SegConfig, Segmenter
from .sentences import SentenceBuilder
from .translate.backend import Backend, load_api_key
from .translate.scheduler import Scheduler
from .vad import Vad

ASR_READY_SECS = 20          # 识别进程重启后最多等这么久
DICTATION_FAST_SPEED = 6     # --fast 时听写识别器最多按几倍速喂：实测一口气灌进去它会卡住不定稿，16 倍以内都正常
RESTART_DELAYS = [1, 2, 5, 5, 5]
STABLE_SECS = 60               # 子进程稳定跑满这么久，「连续重启次数」清零
MAX_GAP_FILL_SECS = 30         # 抓声音的进程重启时，最多按这么长补静音
PROFILE_LABEL = {"local": "本地小模型", "local7b": "本地 7B", "gpt": "GPT", "realtime": "实时同传"}


@dataclass
class Entry:
    id: int
    ja: str = ""
    t0: float = 0.0
    t1: float = 0.0
    wall_end: float = 0.0          # 这句话说完的那一刻（单调时钟）
    closed: bool = False
    zh: str = ""
    zh_final: bool = False
    status: str = "pending"
    backend: str = ""
    fast_text: str = ""
    lat: dict = field(default_factory=dict)
    wall_iso: str = ""


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(len(s) * p))]


def summarize(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    return {"n": len(values), "p50": round(statistics.median(values), 1), "p90": round(pct(values, 0.9), 1),
            "max": round(max(values), 1)}


class Engine:
    def __init__(self, cfg: dict, opts: dict):
        self.cfg = cfg
        self.opts = opts
        self.file = opts.get("file")
        self.fast = bool(opts.get("fast")) and bool(self.file)
        self.live = not self.file
        self.debug = bool(opts.get("debug"))
        self.q: queue.Queue = queue.Queue()
        self.stopping = False
        self.exit_code = 0
        self.log = logging.getLogger("livesubs")

        self.profile_name = cfg["profile"]
        self.profile = cfg["profiles"][self.profile_name]
        self.draft_enabled = bool(cfg["draft"]) and not self.fast and bool(self.profile.get("draft"))
        # realtime 档：日语和中文都来自 OpenAI 实时同传那条流，不跑苹果识别和翻译调度（见 rt_pipeline.py）。
        # 出问题时退回普通链路（这个档位里写的 final / draft / fallback），rt_mode 变回 False，不再切回来。
        self.rt_mode = self.profile_name == "realtime"
        self.rtp = None                 # RtPipeline；rt_mode 为真但它是 None = 正在退回普通链路的半路上
        self.rt_meter = None
        self.rt_fallback: str | None = None     # 退回的原因（给 status 看）
        self.rt_last_stats: dict | None = None
        self._rt_notice: str | None = None
        self._filling = False

        self._id = 0
        self.n = 0                      # 已处理帧数
        self.timemap: deque = deque(maxlen=4000)      # (声音时间, 墙上时钟)
        self.seq = 0
        self.asr: AsrClient | None = None
        self.asr_gen = 0
        self.asr_base = 0.0
        self.asr_shifts: list = []
        self.asr_injected = 0.0
        self.feed_buf = bytearray()
        self.feed_frames = 0
        self.feed_every = max(1, round(cfg["asr"]["feed_ms"] / 32))
        self.lang = config_mod.lang_of(cfg)       # 听什么语言（realtime 档自己会判断，退回普通链路时才用得到）
        self.entries: dict[int, Entry] = {}
        self.recent_kept: list[tuple[float, str]] = []
        self.overlay = NullOverlay()
        self.overlay_gen = 0
        self.source = None
        self.source_gen = 0
        self.restarts = {"syscap": 0, "asrd": 0, "overlay": 0}          # 一共重启过几次（给 status 看）
        self.restart_streak = {"syscap": 0, "asrd": 0, "overlay": 0}    # 连续重启了几次（决定等多久、要不要放弃）
        self.child_started = {"syscap": 0.0, "asrd": 0.0, "overlay": 0.0}
        self.last_audio_wall = 0.0
        self.cap_had_audio = False
        self._srv_lock = threading.RLock()     # 启动 / 重启本地模型一次只让一个线程做
        self._kids: list[dict] = []
        self.timers: list[tuple[float, object]] = []
        self.servers: dict[str, procs.LlamaServer] = {}
        self.backends: dict[str, Backend] = {}
        self.scheduler: Scheduler | None = None
        self.recorder: Recorder | None = None
        self.cap: dict = {}
        self.warnings: dict[str, str] = {}
        self.started_wall = time.time()
        self.ready = False
        self.eof = False
        self.eof_wall = 0.0
        self.last_state_write = 0.0
        self.last_rss = 0.0
        self.rss: dict = {}
        self.selftest: dict | None = None
        self.last_rebuilds = 0
        self.zero_warned = False
        # 统计
        self.m_ja_final: list[float] = []
        self.m_zh_first: list[float] = []
        self.m_zh_done: list[float] = []
        self.m_partial_gaps: list[float] = []
        self.m_first_partial: list[float] = []
        self.m_translate_s: list[float] = []
        self.dropped: dict[str, int] = {}
        self.kept = 0
        self.last_partial_wall: float | None = None
        self.pending_speech_start: float | None = None

        self.vad = Vad()
        self._new_segmenter()

    def _new_segmenter(self):
        v = self.cfg["vad"]
        self.seg = Segmenter(SegConfig.from_cfg(v))
        self.seg.n = self.n            # 中途重建时（realtime 退回普通链路）时间轴要接着走
        self.builder = SentenceBuilder(self.next_id, pause_ms=v["pause_ms"], merge_gap_ms=v["merge_gap_ms"],
                                       max_secs=v["force_flush_secs"], max_chars=self.cfg["asr"]["split_over_chars"],
                                       # --fast 时声音是一口气灌进去的，识别要追一会儿，不能按 3 秒算超时
                                       flush_timeout=60.0 if self.fast else 3.0,
                                       voiced_fn=self.seg.voiced_between, lang=self.lang)

    # ------------------------------------------------------------------ 小工具
    def next_id(self) -> int:
        self._id += 1
        return self._id

    @property
    def t(self) -> float:
        return self.n * FRAME_SECS

    def wall_of(self, t: float) -> float:
        """声音时间 → 当时的墙上时钟。"""
        if not self.timemap:
            return time.monotonic()
        i = bisect.bisect_left(self.timemap, (t, 0.0))
        i = min(max(i, 0), len(self.timemap) - 1)
        return self.timemap[i][1]

    def asr_time(self, a: float) -> float:
        """识别进程时间轴上的秒数 → engine 的声音时间。塞在它前面的「不计时静音」要扣掉。"""
        shift = 0.0
        for at, d in self.asr_shifts:
            if at <= a + 1e-6:
                shift += d
            else:
                break
        return self.asr_base + a - shift

    def put(self, ev):
        self.q.put(ev)

    def notice(self, text: str, level: str = "info", ttl: float = 4):
        (self.log.warning if level == "warn" else self.log.info)("提示：%s", text)
        self.overlay.status(text, level, ttl)

    def later(self, delay: float, fn):
        self.timers.append((time.monotonic() + delay, fn))

    def _child_log(self, name: str):
        path = paths.LOG_DIR / f"{name}.log"
        procs.rotate(path)
        return open(path, "ab")

    # ------------------------------------------------------------------ 启动
    def start_backends(self):
        needed = {self.profile["final"]}
        if self.draft_enabled:
            needed.add(self.profile["draft"])
        declared = set(needed)
        if self.profile.get("fallback"):
            declared.add(self.profile["fallback"])
        if self.profile.get("draft"):
            declared.add(self.profile["draft"])       # 主后端出错时拿它顶一句
        for name in declared:
            bcfg = self.cfg["backend"][name]
            key = load_api_key(bcfg.get("api_key_env", ""), paths.OPENAI_ENV)
            self.backends[name] = Backend(name, bcfg, api_key=key)
        fin = self.backends[self.profile["final"]]
        if fin.needs_key and not fin.api_key:
            raise RuntimeError(
                f"{self.profile_name} 档需要 API key，但没找到环境变量 {self.cfg['backend'][fin.name]['api_key_env']}，"
                f"也没有 {paths.OPENAI_ENV}。注意要的是 OpenAI 开发者平台（platform.openai.com）的 API key，不是 ChatGPT 会员。")
        # 出错时顶一句用的小模型也要开着
        launch = set(needed)
        if self.profile.get("draft") and not fin.is_local:
            launch.add(self.profile["draft"])
        for name in sorted(launch):
            if "launch" in self.cfg["backend"][name]:
                self._launch(name)
        for name in sorted(launch):
            srv = self.servers.get(name)
            if srv and not srv.wait_ready(90):
                raise RuntimeError(f"翻译模型 {name} 没能启动，看日志 {srv.log_path}")
        # 预热：第一句不用等模型热身
        from .translate import prompts
        for name in sorted(launch):
            if name in self.servers:
                b = self.backends[name]
                try:
                    b.stream(prompts.build(b.style, "こんにちは。"), timeout_scale=10)
                except Exception as e:
                    self.log.warning("预热 %s 失败：%s", name, e)

    def _launch(self, name: str) -> procs.LlamaServer:
        launch = self.cfg["backend"][name]["launch"]
        model = Path(launch["model"])
        if not model.is_absolute():
            model = paths.ROOT / model
        tag = "final" if name == self.profile["final"] else ("draft" if name == self.profile.get("draft") else name)
        if self.stopping:
            raise RuntimeError("正在关闭，不再启动模型")
        srv = procs.LlamaServer(name, model, launch["port"], launch["ctx"], paths.LOG_DIR / f"llama-{tag}.log")
        srv.start()
        self.servers[name] = srv
        if self.stopping:              # 启动的这一小会儿里刚好开始关闭：别把它漏在外面
            self.stop_backend(name)
            raise RuntimeError("正在关闭，不再启动模型")
        if threading.current_thread() is threading.main_thread():
            self.write_state()         # 别的线程不写状态文件：主线程每秒会写一次，自然带上新进程
        return srv

    # 给 Scheduler 用的三个方法（它在自己的线程里调）
    def ensure(self, name: str) -> bool:
        with self._srv_lock:
            try:
                srv = self.servers.get(name)
                if srv and srv.alive():
                    return srv.wait_ready(90)
                srv = self._launch(name)
                return srv.wait_ready(90)
            except Exception as e:
                self.log.error("启动 %s 失败：%s", name, e)
                return False

    def restart(self, name: str) -> bool:
        with self._srv_lock:
            srv = self.servers.get(name)
            if srv and srv.alive():
                return True                 # 进程还在，只是这次请求断了
            self.log.warning("翻译模型 %s 不在了，重启", name)
            if srv:
                srv.stop()
            return self.ensure(name)

    def available(self, name: str) -> bool:
        """这个后端现在能不能用（本地模型要进程开着；网上的一律算能）。"""
        if "launch" not in self.cfg["backend"].get(name, {}):
            return True
        srv = self.servers.get(name)
        return bool(srv and srv.alive())

    def stop_backend(self, name: str):
        srv = self.servers.pop(name, None)
        if srv:
            srv.stop()

    def start_asr(self):
        if self.asr is not None and self.asr.proc.poll() is None:
            self.asr.kill()            # 两条重启路径撞在一起时，别留下两个识别进程
        self.asr_gen += 1
        gen = self.asr_gen
        self.child_started["asrd"] = time.monotonic()
        self.asr_base = self.t
        self.asr_shifts = []           # --fast 模式塞过的「不计时静音」：(识别时间轴上的位置, 秒数)
        self.asr_injected = 0.0
        self.feed_buf.clear()
        self.feed_frames = 0
        self.asr = AsrClient(str(paths.BIN / "asrd"), self.cfg["asr"]["locale"], self.cfg["asr"]["mode"],
                             on_event=lambda ev: self.put(("asr", gen, ev)),
                             on_exit=lambda rc: self.put(("exit", "asrd", gen, rc)),
                             stderr=self._child_log("asrd"))
        self.write_state()

    def start_overlay(self):
        if self.opts.get("no_overlay") or self.fast:
            return
        self.overlay_gen += 1
        gen = self.overlay_gen
        self.child_started["overlay"] = time.monotonic()
        self.overlay = Overlay(str(paths.BIN / "overlay"), self.cfg["overlay"], str(paths.POS_FILE),
                               reset_position=bool(self.opts.get("reset_position")),
                               on_exit=lambda rc: self.put(("exit", "overlay", gen, rc)),
                               stderr=self._child_log("overlay"))
        self.write_state()

    def start_source(self):
        self.source_gen += 1
        self.child_started["syscap"] = time.monotonic()
        if self.file:
            self.source = FileSource(self.file)
            if not self.fast:
                self.source.start_thread(self.put)
        else:
            cap = self.cfg["capture"]
            self.source = SyscapSource(str(paths.BIN / "syscap"), cap["zero_rebuild_secs"], cap["pids"],
                                       log=logging.getLogger("livesubs.syscap"))
            self.source.start_thread(self.put, self.source_gen)
        self.write_state()

    # ------------------------------------------------------------------ realtime 档
    def _rt_precheck(self) -> str:
        """启动时先试一下实时同传能不能用（只握手，不发声音，不花钱）。不能用就改走普通链路。返回 key。"""
        from . import doctor, rt_client, rt_pipeline
        r = self.cfg["realtime"]
        if self.fast:
            raise RuntimeError("realtime 档要按真实速度发声音，不支持 --fast")
        ws_msg = doctor.websockets_problem()
        if ws_msg:
            raise RuntimeError(ws_msg)
        key = load_api_key(r["api_key_env"], paths.OPENAI_ENV)
        if not key:
            raise RuntimeError(f"realtime 档需要 API key，但没找到环境变量 {r['api_key_env']}，也没有 {paths.OPENAI_ENV}。"
                               "要的是 OpenAI 开发者平台（platform.openai.com）的 API key，不是 ChatGPT 会员。")
        self.rt_meter = rt_pipeline.new_meter(self.cfg)
        self.write_state(phase="正在连接实时同传")
        if self.rt_meter.over_limit():
            reason = "usage_broken" if self.rt_meter.broken else "daily_limit"
            detail = self.rt_meter.limit_reason()
        else:
            t0 = time.monotonic()
            for _ in range(2):
                ok, reason, detail = rt_client.probe(r, key)
                # 连不上只在「失败得很快」时再试一次：这里卡太久的话 stop 会等不及
                if ok or reason != "disconnected" or self.stopping or time.monotonic() - t0 > 3:
                    break
            if ok:
                return key
        self._rt_use_classic(reason, detail)
        return key

    def _rt_use_classic(self, reason: str, detail: str = ""):
        """记下「实时同传不能用了」，并把档位换成退回用的那条链路。"""
        from .rt_client import FATAL_TEXT
        text = FATAL_TEXT.get(reason, reason)
        self.log.warning("实时同传不可用（%s %s），退回普通链路", text, detail)
        self.rt_fallback = reason
        if reason in ("auth", "quota"):
            # key 不对 / 额度用完时 GPT 翻文字一样用不了：直接用本地小模型
            local = self.profile.get("fallback") or self.profile.get("draft")
            if local:
                self.profile = {"final": local, "draft": local}
        using = "GPT" if not self.cfg["backend"][self.profile["final"]].get("launch") else "本地小模型"
        if reason == "usage_broken" and detail:
            # 账本坏了要告诉用户文件在哪、怎么重置，不然每次 start 都悄悄退回
            self.warnings["realtime"] = f"实时同传没在用：{detail}。现在是{using}翻译。"
        else:
            self.warnings["realtime"] = f"实时同传没在用（{text}），现在是{using}翻译。下次 start 会再试。"
        # 实时同传自己会判断语言，普通链路不会：说清楚现在按什么语言听，不然看英语节目会出一堆瞎编的日语
        listen = f"现在按{self.lang.name}听；放的不是{self.lang.name}的话，stop 后加 --lang 重开（代码看 livesubs langs）"
        self.warnings["realtime"] += listen + "。"
        self._rt_notice = f"实时同传不可用（{text}），已换成{using}翻译，按{self.lang.name}听"

    def _start_classic(self):
        mgr = _Manager(self)
        self.scheduler = Scheduler(self.backends, self.profile, emit=lambda ev: self.put(("tr", ev)),
                                   cfg=self.cfg["translate"], manager=mgr, draft_enabled=self.draft_enabled,
                                   fast=self.fast, lang=self.lang)
        self.write_state(phase="正在启动识别")
        self.start_asr()
        if not self.asr.ready.wait(20):
            raise RuntimeError(f"识别程序 asrd 没能启动（{self.lang.name}语音包装了吗？运行 livesubs langs 看看）")

    def on_rt(self, rtp, ev: dict):
        if rtp is not self.rtp:
            return                      # 已经退回普通链路了：旧会话晚到的事件不要
        if ev["type"] == "fatal":
            self._rt_fall_back(ev["reason"], ev.get("detail", ""))
        else:
            rtp.on_event(ev)

    def _rt_fall_back(self, reason: str, detail: str = ""):
        """跑到一半实时同传不能用了：关掉它，后台加载普通链路要的模型，加载好了主线程再接上。"""
        rtp, self.rtp = self.rtp, None
        rtp.stop(0.3)
        rtp.flush()
        self.rt_last_stats = rtp.stats()
        self.overlay.drop(rtp.entry_id)
        self._rt_use_classic(reason, detail)
        self.notice(self._rt_notice, "warn", 8)

        def load():
            try:
                if self.stopping:
                    return
                self.start_backends()
                self.put(("rt_fb", None))
            except Exception as e:
                self.put(("rt_fb", str(e)))
        threading.Thread(target=load, name="rt-fallback", daemon=True).start()

    def on_rt_fallback_ready(self, err: str | None):
        if self.stopping:
            return
        if err:
            raise RuntimeError(f"实时同传不能用了，退回普通翻译也没成功：{err}")
        self.vad.reset()
        self._new_segmenter()
        self.pending_speech_start = None
        self.last_partial_wall = None
        self._start_classic()
        self.rt_mode = False
        self.log.info("已退回普通链路：%s", self.profile)
        if self.eof:                    # 读文件时刚好放完了：没有声音可识别了，直接收尾
            self.eof_wall = time.monotonic()
        self.write_state()

    def startup(self):
        paths.ensure_dirs()
        rt_key = self._rt_precheck() if self.rt_mode else None
        if self.rt_fallback:
            self.rt_mode = False
        if not self.rt_mode:
            self.write_state(phase="正在加载翻译模型")
            self.start_backends()
            self._start_classic()
        self.start_overlay()
        if self.live and self.cfg["capture"]["selftest"]:
            self.write_state(phase="正在检查抓声音的权限")
            self.selftest = procs.capture_selftest()
            if not self.selftest.get("ok"):
                msg = self.selftest.get("error") or procs.PERMISSION_HELP
                self.warnings["selftest"] = "抓声音自测没抓到声音。" + msg
                self.log.warning(self.warnings["selftest"])
                self.overlay.status("抓不到声音，可能没给权限（livesubs status 看详情）", "warn", 10)
        self._open_recorder()
        if self.rt_mode:
            from .rt_pipeline import RtPipeline
            self.rtp = RtPipeline(self, rt_key, self.rt_meter)
            self.rtp.start()
        self.start_source()
        self.ready = True
        if self.live:
            threading.Thread(target=self._rss_loop, name="rss", daemon=True).start()
        if self.opts.get("snapshot"):
            # 调试：过一会儿让字幕窗把自己画的内容存成图
            self.later(float(self.opts.get("snapshot_after") or 20), lambda: self.overlay.snapshot(self.opts["snapshot"]))
        label = PROFILE_LABEL.get(self.profile_name, self.profile_name)
        if self._rt_notice:             # 想开实时同传但没开成：只提示这一次
            self.overlay.status(self._rt_notice, "warn", 8)
        else:
            self.overlay.status(f"字幕已开启 · {label}", "info", 3)
        self.log.info("就绪：档位 %s，半句 %s，来源 %s", self.profile_name, self.draft_enabled,
                      self.file or "系统声音")
        self.write_state()

    def _open_recorder(self):
        if self.file:
            out = Path(self.opts.get("out") or paths.DEFAULT_RUNS_DIR)
            stem = Path(self.file).stem
            if self.opts.get("tag"):
                stem += "." + self.opts["tag"]
            self.out_base = out / stem
            self.recorder = Recorder(out / f"{stem}.jsonl")
        elif self.cfg["record"]:
            d = paths.record_dir(self.cfg["record_dir"])
            name = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
            self.recorder = Recorder(d / f"{name}.jsonl")
            self.log.info("字幕记录：%s", self.recorder.jsonl_path)

    # ------------------------------------------------------------------ 主循环
    def run(self) -> int:
        try:
            self.startup()
            self.loop()
        except Exception as e:
            self.log.exception("出错退出：%s", e)
            self.warnings["fatal"] = str(e)
            self.exit_code = 1
            self.write_state(failed=str(e))
        finally:
            self.shutdown()
        return self.exit_code

    def loop(self):
        pull = self.fast
        while not self.stopping:
            gated = pull and (self.builder.busy() or (self.scheduler.queue_len() > 3))
            can_pull = pull and not gated and not self.eof and self._asr_ready()
            try:
                self.handle(self.q.get_nowait() if can_pull else self.q.get(timeout=0.02))
                for _ in range(500):
                    self.handle(self.q.get_nowait())
            except queue.Empty:
                pass
            if can_pull and self._asr_ready():      # 再看一次：刚处理的事件里可能换了识别进程
                for _ in range(8):
                    frame = self.source.read_frame()
                    if frame is None:
                        self.on_eof()
                        break
                    self.on_audio(frame, time.monotonic())
                    if self.asr and self.asr.dictation:
                        time.sleep(FRAME_SECS / DICTATION_FAST_SPEED)
                    if self.builder.busy():
                        break
            if pull and self.builder.busy() and self.asr:
                # 苹果的定稿要靠后面的声音「推」才会返回。--fast 模式这时不能往前读文件（要等定稿回来再决定
                # 怎么分句），所以先塞一点不算数的静音，并把时间轴挪回来。
                self._feed()
                self.asr.send_audio(b"\x00" * 3072)
                self.asr_shifts.append((self.t - self.asr_base + self.asr_injected, 0.096))
                self.asr_injected += 0.096
                time.sleep(0.01)
            self.tick()
            if self.eof and self.finished():
                break

    def _asr_ready(self) -> bool:
        """--fast 只在识别进程准备好以后才往前读文件：没准备好就读，一就绪就是一大口，听写识别器会卡住。"""
        a = self.asr
        if a is None:
            return True                 # realtime 档：没有识别进程
        if a.ready.is_set():
            return a.proc.poll() is None        # 已经退出的：等退出事件来了再重启
        if a.proc.poll() is None and time.monotonic() - self.child_started["asrd"] > ASR_READY_SECS:
            self.log.error("识别进程 %d 秒还没准备好，换一个", ASR_READY_SECS)
            self.restart_asr()          # 连续太多次会自己放弃
        return False

    def finished(self) -> bool:
        if time.monotonic() - self.eof_wall > 90:
            self.log.warning("文件放完 90 秒还没收尾，强行结束")
            return True
        if self.rt_mode:                # 等实时同传把剩下的字吐完（或者退回普通链路的切换做完）
            return bool(self.rtp and self.rtp.done) and self.q.empty()
        if not self.builder.idle() or not self.scheduler.idle() or not self.q.empty():
            return False
        return all(e.zh_final for e in self.entries.values() if e.closed)

    def handle(self, ev):
        kind = ev[0]
        if kind == "audio":
            self.on_audio(ev[1], ev[2])
        elif kind == "asr":
            if ev[1] == self.asr_gen:
                self.on_asr(ev[2])
        elif kind == "tr":
            self.on_translate(ev[1])
        elif kind == "cap":
            self.on_cap(ev[1])
        elif kind == "eof":
            self.on_eof()
        elif kind == "exit":
            self.on_exit(*ev[1:])
        elif kind == "rt":
            self.on_rt(ev[1], ev[2])
        elif kind == "rt_fb":
            self.on_rt_fallback_ready(ev[1])
        elif kind == "stop":
            self.stopping = True

    def tick(self):
        now = time.monotonic()
        if self.rt_mode:
            if self.rtp:
                self.rtp.tick(now)
        else:
            self.apply(self.builder.tick(self.t, now, self.seg.total_voiced, self.seg.speaking))
        if self.timers:
            due = [x for x in self.timers if x[0] <= now]
            self.timers = [x for x in self.timers if x[0] > now]
            for _, fn in due:
                fn()
        if now - self.last_state_write >= 1.0:
            self.write_state()

    # ------------------------------------------------------------------ 声音
    def on_audio(self, frame: bytes, wall: float):
        self.n += 1
        t = self.t
        self.last_audio_wall = wall
        self.timemap.append((t, wall))
        if self.rt_mode:
            # 人声检测只用来决定「要不要连着」：没人声一阵子就断开省钱，有人声再连
            if self.rtp and not self._filling:
                self.seg.push(self.vad.prob(frame))
                self.rtp.on_audio(frame, t, self.seg.speaking)
            return
        events = self.seg.push(self.vad.prob(frame))
        self.feed_buf += frame
        self.feed_frames += 1
        has_flush = any(e["type"] == "flush" for e in events)
        if self.feed_frames >= self.feed_every or has_flush:
            self._feed()
        for e in events:
            if e["type"] == "speech_start":
                self.apply(self.builder.on_speech_start(e["t"]))
                self.pending_speech_start = self.wall_of(e["t"])
                self.last_partial_wall = None
            else:
                self._send_flush(e, wall)
                self.last_partial_wall = None

    def _send_flush(self, e: dict, wall: float):
        self.seq += 1
        # 识别进程不在（正在重启）时发不出去，就不登记「等回应」，免得白等 3 秒超时
        if self.asr and self.asr.send_flush(self.seq):
            self.apply(self.builder.on_flush_sent(self.seq, e["t"], e["reason"], e["speech_end"], wall))
        else:
            self.apply(self.builder.abort("asr_down"))

    def _feed(self):
        if self.feed_buf and self.asr:
            self.asr.send_audio(bytes(self.feed_buf))
        self.feed_buf.clear()
        self.feed_frames = 0

    def on_eof(self):
        if self.eof:
            return
        self.eof = True
        self.eof_wall = time.monotonic()
        if self.file and self.source and self.source.frames == 0:
            err = self.source.error_text()
            self.log.error("没能从文件读出声音：%s", err or self.file)
            self.warnings["fatal"] = f"读不了这个文件：{err or self.file}"
            self.exit_code = 1
        if self.rt_mode:
            if self.rtp:
                self.rtp.finish()
            return
        self._feed()
        for e in self.seg.finish():
            self._send_flush(e, time.monotonic())

    def speech_recent(self) -> bool:
        return self.seg.speaking or (self.seg.last_voiced_t > 0 and self.t - self.seg.last_voiced_t <= 1.0)

    # ------------------------------------------------------------------ 识别
    def on_asr(self, ev: dict):
        kind = ev.get("t")
        now = time.monotonic()
        if kind == "partial":
            text = ev.get("text", "")
            if text and self.seg.speaking and not self.fast:
                if self.last_partial_wall is not None:
                    self.m_partial_gaps.append((now - self.last_partial_wall) * 1000)
                elif self.pending_speech_start is not None:
                    self.m_first_partial.append((now - self.pending_speech_start) * 1000)
                    self.pending_speech_start = None
                self.last_partial_wall = now
            self.apply(self.builder.on_partial(text, self.asr_time(float(ev.get("a0", 0))), self.speech_recent()))
        elif kind == "final":
            self.apply(self.builder.on_final(ev.get("text", ""), self.asr_time(float(ev.get("a0", 0))),
                                             self.asr_time(float(ev.get("a1", 0)))))
        elif kind == "flushed":
            self.restart_streak["asrd"] = 0        # 真的回了定稿：识别是好的
            self.warnings.pop("asrd", None)
            self.apply(self.builder.on_flushed(int(ev.get("seq", 0)), now))
        elif kind == "error":
            self.log.error("asrd 报错：%s", ev.get("msg"))

    def apply(self, actions: list):
        for a in actions:
            if a[0] == "show":
                _, sid, ja, settled = a
                e = self.entries.get(sid)
                if e is None:
                    e = self.entries[sid] = Entry(id=sid)
                e.ja = ja
                self.overlay.set(sid, ja, False, e.zh, False)
                if not settled and self.scheduler:
                    self.scheduler.request_draft(sid, ja)
            elif a[0] == "close":
                self.on_closed(a[1])
            elif a[0] == "drop":
                self.entries.pop(a[1], None)
                self.overlay.drop(a[1])
                if self.scheduler:
                    self.scheduler.forget(a[1])
            elif a[0] == "asr_timeout":
                self.log.error("定稿指令 3 秒没回应，重启 asrd")
                self.restart_asr()

    def on_closed(self, c):
        now = time.monotonic()
        text = filters.collapse_repeats(c.text)
        if self.lang.is_ja:
            text = filters.normalize_numbers(text)
        reason = filters.drop_reason(text, c.t1 - c.t0, c.voiced, self.recent_kept, c.t1, lang=self.lang)
        if self.debug:
            self.log.info("收句 #%d [%.2f-%.2f] %s%s", c.id, c.t0, c.t1, text, f" → 丢弃 {reason}" if reason else "")
        else:
            self.log.info("收句 #%d %.1f 秒 %d 字%s", c.id, c.t1 - c.t0, len(text), f" → 丢弃 {reason}" if reason else "")
        if reason:
            self.dropped[reason] = self.dropped.get(reason, 0) + 1
            self.entries.pop(c.id, None)
            self.overlay.drop(c.id)
            self.scheduler.forget(c.id)
            if self.recorder:
                self.recorder.write({"id": c.id, "t0": round(c.t0, 2), "t1": round(c.t1, 2), "ja": text, "zh": "",
                                     "status": f"dropped:{reason}"})
            return
        self.recent_kept.append((c.t1, text))
        del self.recent_kept[:-4]
        wall_end = self.wall_of(c.t1)
        parts = filters.split_long(text, self.cfg["asr"]["split_over_chars"], lang=self.lang) or [text]
        total = sum(len(p) for p in parts)
        pos = 0
        for i, part in enumerate(parts):
            sid = c.id if i == 0 else self.next_id()
            e = self.entries.get(sid) or Entry(id=sid)
            self.entries[sid] = e
            e.ja = part
            e.t0 = c.t0 + (c.t1 - c.t0) * pos / total
            pos += len(part)
            e.t1 = c.t0 + (c.t1 - c.t0) * pos / total
            e.wall_end = wall_end
            e.closed = True
            e.fast_text = c.fast_text if i == 0 else ""
            e.wall_iso = dt.datetime.now().astimezone().isoformat(timespec="seconds")
            e.lat["ja_final_ms"] = round((now - wall_end) * 1000)
            if c.from_partial:
                e.status = "pending:from_partial"
            if i > 0:
                e.zh = ""
            self.overlay.set(sid, part, True, e.zh, False)
            self.scheduler.submit_final(sid, part, wall_end)
            self.kept += 1
            if not self.fast:
                self.m_ja_final.append(e.lat["ja_final_ms"])

    def restart_asr(self):
        """定稿指令没回应：马上换一个识别进程（不等：--fast 模式下等的这会儿文件还在往前读，声音就丢了）。
        和崩溃重启共用同一个「连续次数」，一直不回应不会无限重启。"""
        self.apply(self.builder.abort("asr_restart"))
        # 这里不按「活了多久」清零：活着但一直不回应不算稳定。只有真的回了定稿（on_asr 里）才清零
        n = self.restart_streak["asrd"]
        if n >= len(RESTART_DELAYS):
            self._give_up("asrd", "识别失败，请看日志", f"asrd 已经连续重启 {n} 次还是不回应，不再试了")
            return
        self.restart_streak["asrd"] = n + 1
        self.restarts["asrd"] += 1
        self.start_asr()               # 里面会先杀掉旧的；旧进程的退出事件代数对不上，会被忽略

    # ------------------------------------------------------------------ 翻译结果
    def on_translate(self, ev: dict):
        if ev["type"] == "notice":
            if ev.get("detail"):
                self.log.warning("翻译：%s（%s）", ev["text"], ev["detail"])
            self.notice(ev["text"], ev.get("level", "info"), 5)
            return
        e = self.entries.get(ev["id"])
        if e is None:
            return
        now = time.monotonic()
        if ev.get("draft"):
            if not e.closed and not e.zh_final:
                e.zh = ev["text"]
                self.overlay.set(e.id, e.ja, False, e.zh, False)
            return
        if not ev["final"]:
            if "zh_first_ms" not in e.lat:
                e.lat["zh_first_ms"] = round((now - e.wall_end) * 1000)
            e.zh = ev["text"]
            self.overlay.set(e.id, e.ja, True, e.zh, False)
            return
        e.zh = ev["text"]
        e.zh_final = True
        e.status = ev["status"] if not e.status.endswith("from_partial") or ev["status"] != "ok" else "ok:from_partial"
        e.backend = ev.get("backend", "")
        e.lat.setdefault("zh_first_ms", round((now - e.wall_end) * 1000))
        e.lat["zh_done_ms"] = round((now - e.wall_end) * 1000)
        if ev.get("total_s") is not None:
            e.lat["translate_ms"] = round(ev["total_s"] * 1000)
            self.m_translate_s.append(ev["total_s"])
        if ev.get("retried"):
            e.lat["retried"] = True
        self.overlay.set(e.id, e.ja, True, e.zh, True)
        if not self.fast and e.status.startswith("ok"):
            self.m_zh_first.append(e.lat["zh_first_ms"])
            self.m_zh_done.append(e.lat["zh_done_ms"])
        if self.debug:
            self.log.info("译文 #%d [%s %s] %s", e.id, e.backend, e.status, e.zh)
        else:
            self.log.info("译文 #%d %s %s %d 字 %s 毫秒", e.id, e.backend, e.status, len(e.zh), e.lat.get("zh_done_ms"))
        if self.recorder:
            row = {"id": e.id, "t0": round(e.t0, 2), "t1": round(e.t1, 2), "wall": e.wall_iso, "ja": e.ja,
                   "zh": e.zh, "backend": e.backend, "status": e.status, "lat": e.lat}
            if e.fast_text and e.fast_text != e.ja:
                row["ja_fast"] = e.fast_text
            self.recorder.write(row)
        # 只留最近的
        if len(self.entries) > 60:
            for k in sorted(self.entries)[:-40]:
                if self.entries[k].zh_final:
                    del self.entries[k]

    # ------------------------------------------------------------------ 抓声音状态 / 子进程退出
    def on_cap(self, st: dict):
        self.cap = st
        rb = st.get("rebuilds", 0)
        if rb != self.last_rebuilds:
            self.last_rebuilds = rb
            self.log.info("声音抓取重新接了一次（syscap 累计 %d 次）", rb)     # 只写日志，不打扰字幕窗
        if st.get("had_audio") or st.get("zero_secs", 1) == 0:
            self.cap_had_audio = True
        # 抓到过声音（或启动自测通过）就说明权限没问题：之后的静音多半是那个程序开着输出却在放静音，不报警
        proven = self.cap_had_audio or bool(self.selftest and self.selftest.get("ok"))
        if st.get("zero_secs", 0) >= 30 and st.get("playing") and not proven:
            self.warnings["capture"] = (f"有程序在放，但已 {st['zero_secs']} 秒没抓到声音"
                                        "（可能换了输出设备，或没权限）")
            if not self.zero_warned:
                self.zero_warned = True
                self.notice("有程序在放声音，但字幕这边抓不到", "warn", 6)
        else:
            self.warnings.pop("capture", None)
            if st.get("zero_secs", 0) == 0:
                self.zero_warned = False

    def on_exit(self, name: str, gen: int, rc):
        if self.stopping:
            return
        if name == "asrd":
            if gen != self.asr_gen or (self.eof and self.asr and self.asr.closed):
                return
            self._restart_child("asrd", rc, lambda: self._restart_asr_now(gen), "识别重启中", "识别失败，请看日志")
        elif name == "overlay":
            if gen != self.overlay_gen:
                return
            self.overlay = NullOverlay()
            self._restart_child("overlay", rc, lambda: gen == self.overlay_gen and self.start_overlay(), None, None)
        elif name == "syscap":
            if gen != self.source_gen:
                return
            self._restart_child("syscap", rc, lambda: self._restart_source_now(gen), "声音抓取重启中",
                                "声音抓取失败，请看日志")

    # 到点的重启都带着「当时是第几代」：这中间已经有人重启过了，就不再重启一遍
    def _restart_asr_now(self, gen: int):
        if gen != self.asr_gen or self.stopping:
            return
        self.apply(self.builder.abort("asr_restart"))
        self.start_asr()

    def _restart_source_now(self, gen: int):
        if gen != self.source_gen or self.stopping:
            return
        # 抓声音的进程不在的这几秒，时间轴上要补上等长的静音：
        # 否则崩之前和恢复之后的话会粘成一句，之后记录里的时间也都偏早。
        if self.live and self.last_audio_wall:
            gap = min(time.monotonic() - self.last_audio_wall, MAX_GAP_FILL_SECS)
            base = self.last_audio_wall
            self._filling = True       # realtime 档：补的静音只走时间轴，不发给 OpenAI（不花钱）
            try:
                for i in range(int(gap / FRAME_SECS)):
                    self.on_audio(ZERO_FRAME, base + (i + 1) * FRAME_SECS)
            finally:
                self._filling = False
        self.start_source()

    def _give_up(self, name: str, fail_msg, log_msg: str):
        if name not in self.warnings:
            self.log.error(log_msg)
            if fail_msg:
                self.warnings[name] = fail_msg
                self.notice(fail_msg, "warn", 30)
        if self.file and name == "asrd":
            # 读文件时识别起不来就没有意义再读下去：报失败退出
            self.warnings["fatal"] = fail_msg or log_msg
            self.exit_code = 1
            self.stopping = True

    def _restart_child(self, name: str, rc, fn, msg, fail_msg):
        if time.monotonic() - self.child_started[name] >= STABLE_SECS:
            self.restart_streak[name] = 0          # 上一次是稳定跑了很久才退的：从头算
        n = self.restart_streak[name]
        if n >= len(RESTART_DELAYS):
            self._give_up(name, fail_msg, f"{name} 退出了（返回码 {rc}），已经连续重启 {n} 次，不再试了")
            return
        self.log.error("%s 退出了（返回码 %s），%d 秒后重启（连续第 %d 次）", name, rc,
                       0 if self.fast else RESTART_DELAYS[n], n + 1)
        self.restart_streak[name] = n + 1
        self.restarts[name] += 1
        self.warnings.pop(name, None)
        if msg:
            self.notice(msg, "warn", 4)
        if self.fast:
            fn()           # --fast 模式不等：等的这会儿文件还在往前读，声音就丢了
        else:
            self.later(RESTART_DELAYS[n], fn)

    # ------------------------------------------------------------------ 状态文件
    def children(self) -> list[dict]:
        out = []
        for name, srv in list(self.servers.items()):
            if srv.proc and srv.proc.poll() is None:
                out.append((f"llama-{name}", srv.proc.pid))
        if self.asr and self.asr.proc.poll() is None:
            out.append(("asrd", self.asr.proc.pid))
        if getattr(self.overlay, "proc", None) and self.overlay.proc.poll() is None:
            out.append(("overlay", self.overlay.proc.pid))
        if self.source and getattr(self.source, "proc", None) and self.source.proc.poll() is None:
            out.append(("syscap" if self.live else "ffmpeg", self.source.proc.pid))
        cached = getattr(self, "_child_cache", {})
        recs = []
        for name, pid in out:
            rec = cached.get(pid)
            if rec is None or rec["name"] != name:
                rec = procs.describe(pid, name)
            recs.append(rec)
        self._child_cache = {r["pid"]: r for r in recs}
        self._kids = recs
        return recs

    def _rss_loop(self):
        """查内存要调 ps，放在后台线程里，不卡字幕刷新。"""
        while not self.stopping:
            rss = {"engine": procs.rss_mb(os.getpid())}
            for k in list(self._kids):
                rss[k["name"]] = procs.rss_mb(k["pid"])
            self.rss = rss
            for _ in range(50):
                if self.stopping:
                    return
                time.sleep(0.1)

    def write_state(self, phase: str | None = None, failed: str | None = None):
        if not self.live:
            return
        now = time.monotonic()
        self.last_state_write = now
        kids = self.children()
        st = {
            "running": not failed, "ready": self.ready, "failed": failed, "phase": phase,
            "pid": os.getpid(), "started": self.started_wall, "updated": time.time(),
            "profile": self.profile_name, "lang": self.lang.name, "draft": self.draft_enabled, "children": kids,
            "capture": self.cap, "speaking": self.seg.speaking, "audio_secs": round(self.t, 1),
            "sentences": self.kept, "dropped": self.dropped,
            "zh_median_ms": round(statistics.median(self.m_zh_done[-20:])) if self.m_zh_done else None,
            "ja_median_ms": round(statistics.median(self.m_ja_final[-20:])) if self.m_ja_final else None,
            "degraded": bool(self.scheduler and self.scheduler.degraded),
            "capture_proven": self.cap_had_audio or bool(self.selftest and self.selftest.get("ok")),
            "restarts": self.restarts, "warnings": list(self.warnings.values()),
            "selftest": self.selftest, "rss_mb": self.rss,
            "record": str(self.recorder.jsonl_path) if self.recorder else None,
            "has_openai_key": bool(load_api_key("OPENAI_API_KEY", paths.OPENAI_ENV)),
            "rt_state": self.rtp.state if self.rtp else None, "rt_fallback": self.rt_fallback,
            "using": "realtime" if self.rt_mode and self.rtp else self.profile.get("final"),
        }
        if self.rt_meter:
            st["rt_minutes_today"] = round(self.rt_meter.minutes_today(), 2)
            st["rt_cost_usd_today"] = round(self.rt_meter.cost_today(), 3)
        try:
            procs.write_state(st)
        except OSError:
            pass

    def _collect_on_stop(self):
        """关闭时：识别进程最后吐出来的字、正在说的那半句，也要进记录。"""
        if not (self.ready and self.scheduler):
            return
        try:
            if self.asr:
                self.asr.join_reader(0.5)
            while True:
                ev = self.q.get_nowait()
                if ev[0] == "asr" and ev[1] == self.asr_gen:
                    self.on_asr(ev[2])
                elif ev[0] == "tr":
                    self.on_translate(ev[1])
        except queue.Empty:
            pass
        except Exception as e:
            self.log.warning("收尾时出错：%s", e)
        try:
            self.apply(self.builder.abort("stop"))
        except Exception as e:
            self.log.warning("收尾时出错：%s", e)

    def _rt_stop(self):
        """关闭时：让实时同传正常收尾（最多 1 秒多），它最后吐出来的字也要进记录。"""
        try:
            self.rtp.stop(0.6)
            keep = []
            try:
                while True:
                    ev = self.q.get_nowait()
                    if ev[0] == "rt" and ev[1] is self.rtp and ev[2]["type"] != "fatal":
                        self.rtp.on_event(ev[2])
                    else:
                        keep.append(ev)
            except queue.Empty:
                pass
            for ev in keep:
                self.q.put(ev)
            self.rtp.flush()
        except Exception as e:
            self.log.warning("收尾时出错：%s", e)

    def metrics(self) -> dict:
        s = self.scheduler.stats if self.scheduler else {}
        rt = {}
        if self.rt_meter:
            stats = self.rtp.stats() if self.rtp else (self.rt_last_stats or {})
            rt = {"realtime": {**stats, "fallback": self.rt_fallback,
                               "minutes_today": round(self.rt_meter.minutes_today(), 2),
                               "cost_usd_today": round(self.rt_meter.cost_today(), 3)}}
        return {
            **rt,
            "file": self.file, "fast": self.fast, "profile": self.profile_name, "draft": self.draft_enabled,
            "audio_secs": round(self.t, 2), "sentences": self.kept, "dropped": self.dropped,
            "retries": s.get("retries", 0), "skipped_backlog": s.get("skipped", 0),
            "guard_empty": s.get("guard_empty", 0), "translate_errors": s.get("errors", 0),
            "drafts": s.get("drafts", 0), "draft_cancelled": s.get("draft_cancelled", 0),
            "draft_secs": summarize([x * 1000 for x in s.get("draft_secs", [])]),
            "translate_ms": summarize([x * 1000 for x in self.m_translate_s]),
            "note": "fast=true 时下面按「说完那一刻」算的延迟没有意义" if self.fast else "延迟都从这句话说完的那一刻算，单位毫秒",
            "ja_final_ms": summarize(self.m_ja_final), "zh_first_ms": summarize(self.m_zh_first),
            "zh_done_ms": summarize(self.m_zh_done),
            "partial_gap_ms": summarize(self.m_partial_gaps), "first_partial_ms": summarize(self.m_first_partial),
            "restarts": self.restarts, "wall_secs": round(time.time() - self.started_wall, 1),
        }

    # ------------------------------------------------------------------ 关闭
    def shutdown(self):
        self.stopping = True
        self.log.info("正在关闭")
        try:
            if self.source:
                self.source.stop()
            if self.asr:
                self.asr.close(timeout=2)
            if self.rtp:
                self._rt_stop()
            self._collect_on_stop()
            if self.scheduler:
                self.scheduler.stop()
            self.overlay.close()
            for b in list(self.backends.values()):     # list()：退回普通链路的加载线程可能正往里加
                b.close()
        finally:
            for name in list(self.servers):
                self.stop_backend(name)
            time.sleep(0.05)
            for name in list(self.servers):   # 调度线程刚好在这时启动了一个：再扫一遍
                self.stop_backend(name)
        if self.rt_meter:
            self.rt_meter.save()
        if self.recorder:
            # 还没等到译文的句子也写进记录
            for e in sorted(self.entries.values(), key=lambda x: x.id):
                if e.closed and not e.zh_final:
                    self.recorder.write({"id": e.id, "t0": round(e.t0, 2), "t1": round(e.t1, 2), "wall": e.wall_iso,
                                         "ja": e.ja, "zh": e.zh, "status": "stopped", "lat": e.lat})
            self.recorder.close()
        if self.file and getattr(self, "out_base", None):
            m = self.metrics()
            Path(str(self.out_base) + ".metrics.json").write_text(
                json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
        if self.live:
            st = procs.read_state()
            st.update({"running": False, "ready": False, "children": [], "stopped": time.time(),
                       "last_metrics": self.metrics()})
            try:
                procs.write_state(st)
                procs.remove_pid_file(os.getpid())
            except OSError:
                pass
        self.log.info("已关闭")


class _Manager:
    """Scheduler 眼里的「管本地模型进程的人」。"""

    def __init__(self, engine: Engine):
        self.e = engine

    def ensure(self, name):
        return self.e.ensure(name)

    def restart(self, name):
        return self.e.restart(name)

    def available(self, name):
        return self.e.available(name)

    def stop(self, name):
        self.e.stop_backend(name)


def setup_logging(foreground: bool, live: bool, quiet: bool = False):
    paths.ensure_dirs()
    root = logging.getLogger("livesubs")
    root.setLevel(logging.INFO)
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    if live:
        h = logging.handlers.RotatingFileHandler(paths.LOG_DIR / "engine.log", maxBytes=5_000_000, backupCount=3,
                                                 encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        root.addHandler(h)
        sh = logging.handlers.RotatingFileHandler(paths.LOG_DIR / "syscap.log", maxBytes=5_000_000, backupCount=3,
                                                  encoding="utf-8")
        sh.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        sl = logging.getLogger("livesubs.syscap")
        sl.addHandler(sh)
        sl.propagate = False
    if foreground and not quiet:
        e = logging.StreamHandler(sys.stderr)
        e.setFormatter(fmt)
        root.addHandler(e)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def run(cfg: dict, opts: dict) -> int:
    live = not opts.get("file")
    setup_logging(bool(opts.get("foreground")) or not live, live, quiet=bool(opts.get("quiet")))
    eng = Engine(cfg, opts)

    def on_signal(signum, frame):
        # 这里只改一个标记：往 queue.Queue 里 put 要拿锁，信号正好打断主线程持锁的那一下就会自己卡死自己。
        # 主循环最多 20 毫秒就会看到这个标记。
        eng.stopping = True
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    if live:
        paths.ensure_dirs()
        procs.write_pid_file(os.getpid())
    return eng.run()


def main():
    opts = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    overrides = opts.get("overrides") or {}
    cfg = config_mod.load(Path(opts["config"]) if opts.get("config") else None, overrides)
    for section, kv in (opts.get("section_overrides") or {}).items():
        cfg[section].update(kv)
    config_mod.validate(cfg)
    if opts.get("port_offset"):
        config_mod.shift_ports(cfg, int(opts["port_offset"]))
    sys.exit(run(cfg, opts))


if __name__ == "__main__":
    main()
