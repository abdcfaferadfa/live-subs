"""翻译调度：定稿队列、半句触发、抢占、回退、积压保护。

一个工作线程，一次只跑一个请求（半句和定稿不同时推理）。
结果通过 emit(dict) 交出去：
  {"type":"zh","id":7,"text":"…","final":False,"draft":True}            半句（灰色）
  {"type":"zh","id":7,"text":"…","final":False,"draft":False}           定稿正在流式输出
  {"type":"zh","id":7,"text":"…","final":True,"status":"ok","backend":"sr","first_s":…,"total_s":…,"retried":False}
  {"type":"notice","text":"…","level":"warn"}                            要在字幕窗提示的话
"""
from __future__ import annotations

import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass

from ..lang import JA, Lang
from . import guards, prompts
from .backend import Cancel, TranslateError


@dataclass
class Job:
    id: int
    ja: str
    t_submit: float            # 提交时的单调时钟
    t_speech_end: float        # 这句话说完的那一刻（单调时钟）；算延迟用
    kind: str = "final"        # final / draft


class NullManager:
    """管本地模型进程的人（engine 里有真的；这里是什么都不做的）。"""

    def ensure(self, name: str) -> bool:
        return True

    def restart(self, name: str) -> bool:
        return True

    def available(self, name: str) -> bool:
        return True

    def stop(self, name: str):
        pass


class Scheduler:
    def __init__(self, backends: dict, profile: dict, emit, cfg: dict | None = None, manager=None,
                 draft_enabled: bool = True, fast: bool = False, clock=time.monotonic, lang: Lang = JA):
        cfg = cfg or {}
        self.lang = lang                      # 原文是什么语言
        self.backends = backends
        self.final_name = profile["final"]
        self.draft_name = profile.get("draft") if draft_enabled else None
        self.rescue_name = profile.get("draft")    # 主后端这一句没翻成时拿来顶的小模型（不出半句时也用）
        self.fallback_name = profile.get("fallback")
        self.emit = emit
        self.manager = manager or NullManager()
        self.fast = fast                      # --fast：不按真实速度，不跳积压，不出半句
        self.clock = clock
        self.ctx_window = cfg.get("context_window_secs", 90)
        self.draft_min_new = cfg.get("draft_min_new_chars", 6)
        self.slow_ms = cfg.get("slow_pause_draft_ms", 3500)
        self.backlog_skip = cfg.get("backlog_skip_secs", 12)
        self.probe_secs = cfg.get("probe_secs", 60)
        self.draft_pause_secs = cfg.get("draft_pause_secs", 60)

        self._cv = threading.Condition()
        self._finals: deque[Job] = deque()
        self._draft: Job | None = None
        self._running: Job | None = None
        self._cancel: Cancel | None = None
        self._stop = False
        self._history: deque[tuple[float, str, str]] = deque(maxlen=12)   # (时间, 原文, 中文)
        self._draft_len: dict[int, int] = {}       # 每句上次出半句时的原文长度
        self._draft_zh: dict[int, str] = {}        # 每句上一版半句译文
        self._lat: deque[float] = deque(maxlen=10)
        self._drafts_paused_until = 0.0
        self._fail_streak = 0
        self.degraded = False                      # True = 定稿正在用 fallback
        self._fallback_loading = False             # 回退模型正在后台加载
        self._restarting: set[str] = set()         # 正在后台重启的本地模型
        self._last_probe = 0.0
        self.stats = {"finals": 0, "drafts": 0, "retries": 0, "skipped": 0, "guard_empty": 0,
                      "errors": 0, "draft_cancelled": 0, "draft_secs": []}
        self._thread = threading.Thread(target=self._loop, name="translate", daemon=True)
        self._thread.start()

    # ---------- 对外 ----------
    def submit_final(self, id: int, ja: str, t_speech_end: float | None = None):
        now = self.clock()
        job = Job(id=id, ja=ja, t_submit=now, t_speech_end=t_speech_end if t_speech_end is not None else now)
        with self._cv:
            self._finals.append(job)
            self._draft = None
            # 抢占：半句还在跑就直接断开
            if self._running is not None and self._running.kind == "draft" and self._cancel is not None:
                self._cancel.cancel()
            self._cv.notify_all()

    def request_draft(self, id: int, ja: str) -> bool:
        """来了一批新的临时字。条件都满足才真的发半句请求。"""
        if not self.draft_name or self.fast:
            return False
        now = self.clock()
        with self._cv:
            if now < self._drafts_paused_until:
                return False
            if self._finals or self._running is not None:
                return False
            size = self.lang.units(ja)
            if size < 6 or size - self._draft_len.get(id, 0) < self.draft_min_new:
                return False
            self._draft_len[id] = size
            self._draft = Job(id=id, ja=ja, t_submit=now, t_speech_end=now, kind="draft")
            self._cv.notify_all()
            return True

    def forget(self, id: int):
        """这句被丢掉了，不用再管它的半句。"""
        with self._cv:
            self._draft_len.pop(id, None)
            self._draft_zh.pop(id, None)
            if self._draft and self._draft.id == id:
                self._draft = None

    def queue_len(self) -> int:
        with self._cv:
            return len(self._finals)

    def idle(self) -> bool:
        with self._cv:
            return not self._finals and self._running is None and self._draft is None

    def wait_idle(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.idle():
                return True
            time.sleep(0.02)
        return self.idle()

    def stop(self):
        with self._cv:
            self._stop = True
            if self._cancel is not None:
                self._cancel.cancel()
            self._cv.notify_all()
        self._thread.join(timeout=3)

    def lat_median_ms(self) -> float | None:
        with self._cv:
            return statistics.median(self._lat) * 1000 if self._lat else None

    # ---------- 工作线程 ----------
    def _loop(self):
        while True:
            with self._cv:
                while not self._stop and not self._finals and self._draft is None:
                    self._cv.wait(timeout=0.5)
                if self._stop:
                    return
                if self._finals:
                    job = self._finals.popleft()
                else:
                    job, self._draft = self._draft, None
                self._running = job
                self._cancel = Cancel()
                cancel = self._cancel
            try:
                if job.kind == "final":
                    self._do_final(job, cancel)
                else:
                    self._do_draft(job, cancel)
            except Exception as e:      # 调度线程不能死
                self.stats["errors"] += 1
                if job.kind == "final":
                    self._emit_final(job, "", f"error:{type(e).__name__}", "", {}, False)
            finally:
                with self._cv:
                    self._running = None
                    self._cancel = None

    def _context(self, backend, pairs: bool = False) -> list[tuple[str, str]]:
        now = self.clock()
        items = [(j, z) for (t, j, z) in self._history if self.fast or now - t <= self.ctx_window]
        if pairs:
            items = [(j, z) for j, z in items if z]
        n = backend.context_sentences
        return items[-n:] if n > 0 else []

    def _do_draft(self, job: Job, cancel: Cancel):
        b = self.backends[self.draft_name]
        msgs = prompts.build(b.style, job.ja, self._context(b, pairs=b.style == "generic"),
                             prev_zh=self._draft_zh.get(job.id), final=False, lang=self.lang.name)
        try:
            text, info = b.stream(msgs, cancel=cancel)
        except TranslateError as e:
            if e.kind == "cancelled":
                self.stats["draft_cancelled"] += 1
            return
        line = guards.first_line(text)
        if not line or guards.has_kana(line) or any(w in line for w in guards.LEAK_WORDS):
            return
        if not self.lang.is_ja and not guards.has_cjk(line):
            return                      # 一个汉字都没有：没翻，别放上去
        with self._cv:
            if cancel.flag.is_set() or self._finals:
                return
            self._draft_zh[job.id] = line
        self.stats["drafts"] += 1
        self.stats["draft_secs"].append(round(info["total_s"], 3))
        self.emit({"type": "zh", "id": job.id, "text": line, "final": False, "draft": True})

    def _translate_once(self, name: str, job: Job, cancel: Cancel, with_ctx: bool, streaming: bool):
        b = self.backends[name]
        ctx = self._context(b, pairs=b.style == "generic") if with_ctx else []
        # 小模型（sr）翻定稿：状态写「本句结束」，不带上一版半句（实测沿用半句版语序会别扭）
        msgs = prompts.build(b.style, job.ja, ctx, prev_zh=None, final=True, lang=self.lang.name)

        def on_delta(text):
            line = guards.first_line(text)
            # 边生成边显示之前先过一遍便宜的护栏：明显是坏译文的就不往屏幕上放
            # 别的语言：一个汉字都还没有的先不放，免得原文在中文行上闪一下
            if line and guards.stream_ok(job.ja, line) and (self.lang.is_ja or guards.has_cjk(line)):
                self.emit({"type": "zh", "id": job.id, "text": line, "final": False, "draft": False})

        return b.stream(msgs, on_delta=on_delta if streaming else None, cancel=cancel,
                        timeout_scale=3.0 if self.fast else 1.0)

    def _guarded(self, name: str, job: Job, cancel: Cancel):
        """翻一句 + 护栏。返回 (译文, status, info, retried)。出错抛 TranslateError。"""
        style = self.backends[name].style
        text, info = self._translate_once(name, job, cancel, with_ctx=True, streaming=True)
        echo = not self.lang.is_ja
        verdict = guards.check(job.ja, text, style, echo=echo)
        if verdict == guards.OK and info.get("finish") == "length":
            verdict = guards.RETRY          # 被字数上限截断了：多半是模型在打转，去掉上文重翻
        retried = False
        if verdict == guards.RETRY:
            retried = True
            self.stats["retries"] += 1
            # 屏幕上可能已经放了半截坏译文：先清掉，别挂到重翻完
            self.emit({"type": "zh", "id": job.id, "text": "", "final": False, "draft": False})
            text2, info2 = self._translate_once(name, job, cancel, with_ctx=False, streaming=False)
            info = {"first_s": info["first_s"], "total_s": info["total_s"] + info2["total_s"]}
            text = text2
            verdict = guards.check(job.ja, text, style, retried=True, echo=echo)
        if verdict == guards.OK:
            return guards.clean_zh(guards.first_line(text)), "ok", info, retried
        return "", "guard_empty", info, retried

    def _do_final(self, job: Job, cancel: Cancel):
        now = self.clock()
        if not self.fast and now - job.t_submit > self.backlog_skip:
            self.stats["skipped"] += 1
            self._history.append((now, job.ja, ""))
            self._emit_final(job, "", "skipped_backlog", "", {}, False)
            return

        primary = self.final_name
        name = primary
        if self.degraded:
            name = self.fallback_name
            if now - self._last_probe >= self.probe_secs:
                self._last_probe = now
                name = primary            # 拿这一句探一下主后端通了没有
        try:
            zh, status, info, retried = self._guarded(name, job, cancel)
            if name == primary:
                with self._cv:
                    self._fail_streak = 0
                    was_degraded, self.degraded = self.degraded, False
                if was_degraded:
                    self._release_fallback()
                    self.emit({"type": "notice", "text": f"{primary} 恢复了，已切回", "level": "info"})
        except TranslateError as e:
            if e.kind == "cancelled":
                return
            self.stats["errors"] += 1
            zh, status, info, retried, name = self._on_failure(name, job, cancel, e)
        self._history.append((self.clock(), job.ja, zh))
        self._emit_final(job, zh, status, name, info, retried)

    def _on_failure(self, failed: str, job: Job, cancel: Cancel, err: TranslateError):
        """主后端这一句没翻成：换一个翻，并决定要不要整体切到回退。"""
        primary = self.final_name
        b = self.backends[failed]
        if failed == primary and not b.is_local:
            self._fail_streak += 1
            if not self.degraded and self._fail_streak == 1:
                self.emit({"type": "notice", "level": "warn",
                           "text": ("GPT 参数不对，看日志" if err.kind == "http" else "GPT 连不上，先用本地翻译"),
                           "detail": str(err)})
            if self.fallback_name and self._fail_streak >= 3 and not self.degraded:
                self._load_fallback()
        elif b.is_local and err.kind in ("connect", "broken") and not self.manager.available(failed):
            # 本地模型进程崩了：重启一次（不等它，这一句先用别的翻）
            self._restart_bg(failed)
            self.emit({"type": "notice", "level": "warn", "text": "翻译模型重启中", "detail": str(err)})

        # 这一句换谁翻：已经切到回退就用回退，否则用半句的小模型
        candidates = []
        if self.degraded and self.fallback_name:
            candidates.append(self.fallback_name)
        if self.rescue_name:
            candidates.append(self.rescue_name)
        if self.fallback_name and not b.is_local:
            candidates.append(self.fallback_name)
        for alt in dict.fromkeys(candidates):
            if alt == failed or not self.manager.available(alt):
                continue          # 没开着的本地模型（比如 --no-draft 时的小模型、还在加载的回退）不用试
            try:
                zh, status, info, retried = self._guarded(alt, job, cancel)
                return zh, status, info, retried, alt
            except TranslateError:
                continue
        return "", f"error:{err.kind}", {}, False, failed

    def _load_fallback(self):
        """回退模型可能要加载好一会儿：放到后台线程，加载期间这几句先让小模型顶着。"""
        with self._cv:
            if self._fallback_loading:
                return
            self._fallback_loading = True

        def run():
            try:
                ok = self.manager.ensure(self.fallback_name)
                with self._cv:     # 和「主后端成功、连续失败数清零」用同一把锁，检查和切换之间不会被插进来
                    use = ok and not self._stop and self._fail_streak >= 3
                    if use:
                        self._last_probe = self.clock()
                        self.degraded = True
                if ok and not use and not self.degraded:
                    self._release_fallback()     # 加载的这会儿主后端已经好了：用不上，关掉
            finally:
                self._fallback_loading = False
        threading.Thread(target=run, name="fallback-load", daemon=True).start()

    def _release_fallback(self):
        """回退用完了就关掉它。但回退就是出半句 / 顶一句的那个小模型时不能关：它平时也要用。"""
        if self.fallback_name not in (self.draft_name, self.rescue_name, self.final_name):
            self.manager.stop(self.fallback_name)

    def _restart_bg(self, name: str):
        with self._cv:
            if name in self._restarting:
                return            # 已经有一个线程在重启它了
            self._restarting.add(name)

        def run():
            try:
                self.manager.restart(name)
            finally:
                with self._cv:
                    self._restarting.discard(name)
        threading.Thread(target=run, name="model-restart", daemon=True).start()

    def _emit_final(self, job: Job, zh: str, status: str, backend: str, info: dict, retried: bool):
        now = self.clock()
        if status == "guard_empty":
            self.stats["guard_empty"] += 1
        self.stats["finals"] += 1
        with self._cv:
            self._draft_len.pop(job.id, None)
            self._draft_zh.pop(job.id, None)
            if status == "ok" and not self.fast:
                self._lat.append(now - job.t_speech_end)
                # 发热自动减负：最近 10 句中文延迟中位数太大，就停发半句一会儿
                if (self.draft_name and len(self._lat) >= 5 and now >= self._drafts_paused_until
                        and statistics.median(self._lat) * 1000 > self.slow_ms):
                    self._drafts_paused_until = now + self.draft_pause_secs
                    self._lat.clear()
                    self.emit({"type": "notice", "text": "机器有点忙，先不出半句", "level": "info"})
        self.emit({"type": "zh", "id": job.id, "text": zh, "final": True, "status": status, "backend": backend,
                   "first_s": info.get("first_s"), "total_s": info.get("total_s"), "retried": retried})
