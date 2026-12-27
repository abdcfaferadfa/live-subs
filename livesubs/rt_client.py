"""realtime 档的网络部分：把声音发给 OpenAI 实时同传接口，把日语 / 中文的字流交回 engine。

一个 RealtimeClient = 一条后台线程（里面跑 asyncio）。engine 主线程只做两件事：
  feed(一帧 16 kHz 声音, 声音时间, 现在有没有人声)   → 放进队列就返回，不会卡
  收 emit 回调送回来的事件（都是 dict）：
    {"type": "delta", "k": "ja"|"zh", "text": 一小段字, "t": 声音时间轴上的秒数}
    {"type": "state", "state": "standby"|"connecting"|"live"|"closing"|"retry"|"stopped"}
    {"type": "fatal", "reason": "auth"|"quota"|"daily_limit"|"usage_broken"|"config"|"disconnected", "detail": …}
    {"type": "done"}        线程要退出了（finish() / close() / fatal 之后都会发）

省钱：平时不连（standby），只留最近 preroll_secs 秒的声音；一有人声才连上，把留着的那段先补发；
连续 idle_close_secs 秒没人声就正常关掉会话。发出去多少秒声音都记进 UsageMeter，到每日上限就报 fatal。

防「一直花钱却不出字」（都报 fatal → engine 退回普通链路）：
  * 断线后重连：连续失败 max_failures 次就停。只有「好好用过一阵」的会话（出过字，并且连了 ≥30 秒或发了 ≥10 秒声音）
    才把失败次数清零——服务器「出一个字就断」不算好过。
  * 60 秒内最多开 max_sessions_per_minute 次会话。
  * 服务器连续回 max_soft_errors 个普通 error、中间一个字都没出。
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
import socket
import threading
import time
from collections import deque
from urllib.parse import urlsplit

import numpy as np

FRAME_SECS = 512 / 16000
FRAME_BYTES = 1024
CHUNK_FRAMES = 6                    # 6 帧 = 192 毫秒发一块（官方建议 200 毫秒左右）
MAX_PENDING_SECS = 30               # 连接卡住时最多攒这么多声音，再多就丢最老的
RETRY_DELAYS = [0.5, 1.5, 3.0]
IDLE_CLOSE_WAIT = 3.0               # 没人声关会话时，最多等这么久让服务器把剩下的字吐完
HEALTHY_LIVE_SECS = 30.0            # 会话连了这么久（并且出过字）才算「好过一阵」，失败次数清零
HEALTHY_SENT_SECS = 10.0            # 或者这次会话发了这么多秒声音（并且出过字）
SESSION_WINDOW_SECS = 60.0          # 数「最近开了几次会话」的时间窗
STALL_CLOSE_SECS = 60.0             # 连着的时候这么久（真实时间）没有新的声音帧进来：也把会话关掉
SOFT_ERROR_LOG_EVERY = 5.0          # 「服务器报错」这条警告最多隔这么久记一条
FATAL_TEXT = {
    "auth": "API key 不对或没有权限",
    "quota": "OpenAI 额度用完了或被限流",
    "daily_limit": "今天的实时同传分钟数用到上限了",
    "usage_broken": "用量账本文件坏了",
    "config": "实时同传的配置被服务器拒绝",
    "disconnected": "实时同传连不上 / 连续断线",
}


class RtFatal(Exception):
    """不用再重试的错误：engine 收到后整体退回 gpt 档。"""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


_SECRETS: set[str] = set()


def register_secret(key) -> None:
    """记下真实的 key，scrub 时按原样整段替换掉（不只靠 sk- 这个开头去猜）。空的、太短的不记。"""
    if isinstance(key, str) and len(key) >= 8:
        _SECRETS.add(key)


def scrub(text) -> str:
    """错误信息里万一带着 key，先打码再进日志：真实 key 的原文整段换掉，再把长得像 sk-… 的也换掉。"""
    out = str(text)
    for key in sorted(_SECRETS, key=len, reverse=True):
        out = out.replace(key, "***")
    return re.sub(r"sk-[A-Za-z0-9_\-*\.]{4,}", "sk-***", out)[:400]


class Resampler:
    """16 kHz → 24 kHz 线性插值（每 2 个采样点变 3 个），块与块之间接得上。"""

    def __init__(self):
        self.prev = 0.0

    def __call__(self, pcm16: bytes) -> bytes:
        x = np.frombuffer(pcm16, dtype="<i2").astype(np.float32)
        if x.size == 0:
            return b""
        ext = np.concatenate(([self.prev], x))
        n_out = x.size * 3 // 2
        pos = np.arange(n_out, dtype=np.float64) * 2 / 3
        i0 = np.floor(pos).astype(np.int64)
        frac = (pos - i0).astype(np.float32)
        y = ext[i0] * (1 - frac) + ext[i0 + 1] * frac
        self.prev = float(x[-1])
        return np.clip(np.round(y), -32768, 32767).astype("<i2").tobytes()


def session_update(rcfg: dict) -> dict:
    audio_in: dict = {"noise_reduction": None}
    if rcfg.get("transcription_model"):
        audio_in["transcription"] = {"model": rcfg["transcription_model"]}
    return {"type": "session.update",
            "session": {"audio": {"input": audio_in, "output": {"language": rcfg["target_language"]}}}}


def classify_handshake(exc: BaseException) -> str | None:
    """握手被拒绝：401/403 = key 不对；429 = 额度用完 / 限流；400/404 = 地址或模型名不对。别的算临时故障。"""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "quota"
    if status in (400, 404):
        return "config"
    return None


def classify_error_event(err, before_ready: bool = False) -> str | None:
    """服务器发来的 error 事件要不要当成「不用再试」。官方说多数 error 不会断开会话，所以只认明确的几类。"""
    err = err if isinstance(err, dict) else {"message": str(err)}
    blob = " ".join(str(err.get(k) or "") for k in ("code", "type", "message")).lower()
    if any(w in blob for w in ("credit", "quota", "billing", "insufficient")):
        return "quota"
    if any(w in blob for w in ("invalid_api_key", "incorrect api key", "authentication", "permission", "unauthorized")):
        return "auth"
    if before_ready and any(w in blob for w in ("invalid", "unknown", "unsupported", "not_found", "not found",
                                                 "param", "missing")):
        return "config"          # 配置还没生效就说参数不对：多半是语言代码 / 模型名不认
    return None


async def _resolve_ipv4(host: str, port: int, timeout: float) -> str:
    """自己查域名（只要 IPv4）。

    不用 asyncio 自带的查法：那个跑在它的线程池里，查域名卡住时超时取消不掉，
    asyncio.run() 收尾和进程退出都会被它拖住。这里用一条随时可以扔掉的线程。
    """
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def work():
        try:
            res = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            err = None
        except Exception as e:
            res, err = None, e

        def done():
            if not fut.done():
                fut.set_exception(err) if err else fut.set_result(res)
        try:
            loop.call_soon_threadsafe(done)
        except RuntimeError:
            pass
    threading.Thread(target=work, name="rt-dns", daemon=True).start()
    return await asyncio.wait_for(fut, timeout)


async def _connect(rcfg: dict, api_key: str):
    import websockets
    url = rcfg["url"] + ("&" if "?" in rcfg["url"] else "?") + "model=" + rcfg["model"]
    u = urlsplit(url)
    port = u.port or (443 if u.scheme == "wss" else 80)
    timeout = float(rcfg["connect_timeout"])
    t0 = time.monotonic()
    # 这台机器连 OpenAI 走 IPv6 会握手超时，所以只查 IPv4、只连 IPv4
    ip = await _resolve_ipv4(u.hostname, port, timeout)
    return await websockets.connect(
        url, additional_headers={"Authorization": f"Bearer {api_key}"}, max_size=None,
        host=ip, port=port, family=socket.AF_INET,
        proxy=None,                            # 直连：自己指定了 IP，和 websockets 的自动代理不能同时用
        open_timeout=max(1.0, timeout - (time.monotonic() - t0)), close_timeout=0.5,
        ping_interval=20, ping_timeout=20)


async def _await_ready(ws, timeout: float):
    """等到 session.updated（配置生效）。这之前的 error 一律算不用再试。"""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise asyncio.TimeoutError("等 session.updated 超时")
        raw = await asyncio.wait_for(ws.recv(), timeout=left)
        ev = json.loads(raw)
        if ev.get("type") == "error":
            reason = classify_error_event(ev.get("error"), before_ready=True)
            if reason:
                raise RtFatal(reason, scrub(ev.get("error")))
            raise ConnectionError(f"服务器报错：{scrub(ev.get('error'))}")      # 临时故障：按断线重试
        if ev.get("type") == "session.updated":
            return


async def _probe(rcfg: dict, api_key: str):
    ws = await _connect(rcfg, api_key)
    try:
        await ws.send(json.dumps(session_update(rcfg)))
        await _await_ready(ws, float(rcfg["connect_timeout"]))
        await ws.send(json.dumps({"type": "session.close"}))
        try:                                    # 礼貌地等一下 session.closed（一共最多 1 秒），等不到也无所谓
            async with asyncio.timeout(1.0):
                while json.loads(await ws.recv()).get("type") != "session.closed":
                    pass
        except Exception:
            pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass


def probe(rcfg: dict, api_key: str) -> tuple[bool, str, str]:
    """握手试一次：连上 → 配置生效 → 马上关。不发声音，所以不花钱。返回 (成不成, 原因, 细节)。"""
    register_secret(api_key)
    try:
        async def bounded():
            async with asyncio.timeout(float(rcfg["connect_timeout"]) + 1.0):    # 整个试连一共只给这么久
                await _probe(rcfg, api_key)
        asyncio.run(bounded())
        return True, "", ""
    except RtFatal as e:
        return False, e.reason, e.detail
    except Exception as e:
        return False, classify_handshake(e) or "disconnected", scrub(f"{type(e).__name__}: {e}")


class RealtimeClient:
    def __init__(self, rcfg: dict, api_key: str, emit, meter, log: logging.Logger | None = None,
                 finish_wait: float = 15.0):
        self.rcfg = rcfg
        self.api_key = api_key
        register_secret(api_key)
        self.emit = emit
        self.meter = meter
        self.log = log or logging.getLogger("livesubs.rt")
        self.finish_wait = finish_wait
        self.idle_close_secs = float(rcfg["idle_close_secs"])
        self.preroll_frames = max(0, int(round(float(rcfg["preroll_secs"]) / FRAME_SECS)))
        self.max_failures = max(1, int(rcfg["max_failures"]))
        # 60 秒内最多开几次会话。正常的「空闲断开 → 有人声再连」每轮至少隔 idle_close_secs 秒，
        # 所以把 idle_close_secs 调得很小的时候上限要跟着放宽，免得把正常使用判成故障。
        n = max(1, int(rcfg.get("max_sessions_per_minute", 6)))
        if self.idle_close_secs > 0:
            n = max(n, int(SESSION_WINDOW_SECS // self.idle_close_secs) + 3)
        self.max_sessions_per_minute = n
        self.max_soft_errors = max(1, int(rcfg.get("max_soft_errors", 5)))
        self.state = "standby"
        self.sessions = 0               # 一共开过几次会话
        self.sent_secs = 0.0            # 这次运行一共发了多少秒
        self.dropped_frames = 0
        self.last_error = ""
        self._inbox: deque = deque()                     # engine 线程放、网络线程取
        self._pending: deque = deque()                   # 等着发的帧：(声音, 这帧结束的时间)
        self._triggered = False         # 听到人声了，该连 / 正连着
        self._latest_t = 0.0
        self._last_voiced_t = -1e9
        self._base_t: float | None = None                # 这次会话第一帧声音在 engine 时间轴上的开始时间
        self._got_delta = False
        self._session_opens: deque = deque()             # 最近几次会话是什么时候开的（真实时间）
        self._live_at = 0.0                              # 这次会话什么时候连上的
        self._sent_at_open = 0.0                         # 这次会话连上时 sent_secs 是多少
        self._soft_errors = 0                            # 服务器连着回了几个普通 error（出字就清零）
        self._soft_error_logged = -1e9
        self._soft_error_muted = 0
        self._last_frame_wall = time.monotonic()         # 最后一次有声音帧进来的真实时间
        self._stop = False
        self._stop_wait = 0.6
        self._finishing = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self._thread = threading.Thread(target=self._run, name="rt-client", daemon=True)

    # ------------------------------------------------------------ engine 线程调的
    def start(self):
        self._thread.start()

    def alive(self) -> bool:
        return self._thread.is_alive()

    def feed(self, frame: bytes, t: float, speaking: bool):
        if self._stop or self._finishing or not self._thread.is_alive():
            return
        if len(self._inbox) > MAX_PENDING_SECS / FRAME_SECS:
            self.dropped_frames += 1
            return
        self._inbox.append((frame, t, speaking))
        self._poke()

    def finish(self):
        """声音没有了（文件放完）：把会话正常收尾，收完会发 done。不等，马上返回。"""
        self._finishing = True
        self._poke()

    def close(self, wait: float = 0.6):
        """停：正常关会话最多等 wait 秒，然后不管怎样都让线程退出（最坏 wait + 1 秒）。"""
        self._stop_wait = wait
        self._stop = True
        self._poke()
        if not self._thread.is_alive():
            return
        self._thread.join(wait + 0.6)
        if self._thread.is_alive() and self._loop and self._task:
            try:
                self._loop.call_soon_threadsafe(self._task.cancel)
            except RuntimeError:
                pass
            self._thread.join(0.4)

    def _poke(self):
        loop, wake = self._loop, self._wake
        if loop and wake:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass                    # 线程已经退出了

    # ------------------------------------------------------------ 网络线程
    def _run(self):
        try:
            asyncio.run(self._main())
        except BaseException as e:      # 线程里不能把异常漏出去
            self.log.error("实时同传线程出错退出：%s", scrub(e))
            if not self._stop:          # 意料之外地死了：也要让 engine 退回普通链路，不能字幕一直空着
                self.emit({"type": "fatal", "reason": "disconnected", "detail": scrub(e)})
        finally:
            try:
                self.meter.save()
            finally:
                self._set_state("stopped")
                self.emit({"type": "done"})

    def _set_state(self, state: str):
        if state != self.state:
            self.state = state
            self.emit({"type": "state", "state": state})

    def _drain(self):
        """把 engine 送来的帧挪进待发队列。没在连的时候只留最近 preroll 那一小段。"""
        cap = int(MAX_PENDING_SECS / FRAME_SECS)
        while self._inbox:
            frame, t, speaking = self._inbox.popleft()
            self._latest_t = t
            self._last_frame_wall = time.monotonic()
            if speaking:
                self._last_voiced_t = t
                self._triggered = True
            self._pending.append((frame, t))
            limit = cap if self._triggered else self.preroll_frames
            while len(self._pending) > limit:
                self._pending.popleft()
                if self._triggered:
                    self.dropped_frames += 1

    async def _main(self):
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._task = asyncio.current_task()
        failures = 0
        try:
            while await self._wait_voice():
                if self.meter.over_limit():
                    raise self._limit_fatal()
                now = time.monotonic()
                while self._session_opens and now - self._session_opens[0] >= SESSION_WINDOW_SECS:
                    self._session_opens.popleft()
                if len(self._session_opens) >= self.max_sessions_per_minute:
                    raise RtFatal("disconnected", f"{SESSION_WINDOW_SECS:.0f} 秒内已经开了 "
                                                  f"{len(self._session_opens)} 次会话，不再重连")
                try:
                    await self._session()
                    failures = 0
                except RtFatal:
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    reason = classify_handshake(e)
                    if reason:
                        raise RtFatal(reason, scrub(e)) from e
                    if self._stop:
                        break
                    if self._session_was_healthy():
                        failures = 0            # 这次会话好好用过一阵：重新数。只出过一个字就断的不算
                    failures += 1
                    self.last_error = scrub(f"{type(e).__name__}: {e}")
                    self.log.warning("实时同传断了（连续第 %d 次）：%s", failures, self.last_error)
                    if failures >= self.max_failures:
                        raise RtFatal("disconnected", self.last_error) from e
                    self._set_state("retry")
                    await self._nap(RETRY_DELAYS[min(failures, len(RETRY_DELAYS)) - 1])
                    self._drop_stale_backlog()
        except RtFatal as e:
            self.last_error = e.detail or e.reason
            self.log.error("实时同传不能用了：%s %s", FATAL_TEXT.get(e.reason, e.reason), e.detail)
            self.emit({"type": "fatal", "reason": e.reason, "detail": e.detail})
        except asyncio.CancelledError:
            pass

    def _limit_fatal(self) -> RtFatal:
        broken = getattr(self.meter, "broken", None)
        return RtFatal("usage_broken", broken) if broken else RtFatal("daily_limit")

    def _session_was_healthy(self) -> bool:
        """刚断掉的这次会话算不算「好好用过一阵」：出过字，并且连得够久或发得够多。"""
        if not self._got_delta or not self._live_at:
            return False
        return (time.monotonic() - self._live_at >= HEALTHY_LIVE_SECS
                or self.sent_secs - self._sent_at_open >= HEALTHY_SENT_SECS)

    def _drop_stale_backlog(self):
        """断线重连之前：如果早就没人说话了（按空闲断开的标准），就别连了，回到待命。

        不然重连上去会把断线期间攒着的静音也发出去（白花钱）。只留 preroll 那一小段。
        """
        self._drain()
        if not self._triggered or self.idle_close_secs <= 0 or self._finishing:
            return
        if self._latest_t - self._last_voiced_t >= self.idle_close_secs:
            self._triggered = False
            while len(self._pending) > self.preroll_frames:
                self._pending.popleft()
            self.log.info("断线期间一直没人声：不重连，回到待命")

    async def _nap(self, secs: float):
        end = time.monotonic() + secs
        while not self._stop and time.monotonic() < end:
            await asyncio.sleep(0.05)

    async def _wait_voice(self) -> bool:
        """等到有人声（True）或者该退出了（False）。"""
        while True:
            self._drain()
            if self._stop:
                return False
            if self._triggered:
                return True         # 文件刚好放完但还有没发的人声：也要连上发完再收尾
            if self._finishing:
                return False
            self._set_state("standby")
            self._wake.clear()
            await self._wake.wait()

    async def _session(self):
        self._set_state("connecting")
        self._got_delta = False
        self._live_at = 0.0
        self._base_t = None
        why = "error"
        t_conn = time.monotonic()
        ws = await _connect(self.rcfg, self.api_key)
        try:
            await ws.send(json.dumps(session_update(self.rcfg)))
            await _await_ready(ws, float(self.rcfg["connect_timeout"]))
            self.sessions += 1
            self._live_at = self._last_frame_wall = time.monotonic()
            self._sent_at_open = self.sent_secs
            self._session_opens.append(self._live_at)
            self.log.info("实时同传连上了（第 %d 次会话，握手 %.0f 毫秒，先补发 %.1f 秒声音）", self.sessions,
                          (time.monotonic() - t_conn) * 1000, len(self._pending) * FRAME_SECS)
            self._set_state("live")
            recv = asyncio.ensure_future(self._receiver(ws))
            try:
                why = await self._sender(ws, recv)
                self._set_state("closing")
                await ws.send(json.dumps({"type": "session.close"}))
                wait = {"stop": self._stop_wait, "finish": self.finish_wait}.get(why, IDLE_CLOSE_WAIT)
                try:
                    await asyncio.wait_for(asyncio.shield(recv), timeout=wait)
                except asyncio.TimeoutError:
                    self.log.info("等了 %.1f 秒没收到 session.closed，直接断开", wait)
                except RtFatal:
                    raise
                except Exception as e:      # 反正正在关：收尾时连接断了不算一次断线
                    self.log.info("收尾时连接断了：%s", scrub(e))
            finally:
                if not recv.done():
                    recv.cancel()
                    try:
                        await recv
                    except (asyncio.CancelledError, Exception):
                        pass
        finally:
            try:
                await ws.close()
            except Exception:
                pass
            self.meter.save()
            self.log.info("实时同传会话结束（%s），这次运行累计发了 %.1f 秒", why, self.sent_secs)
        if why == "limit":
            raise self._limit_fatal()
        self._triggered = False

    async def _sender(self, ws, recv) -> str:
        """一直发声音，直到：stop / finish（文件放完）/ idle（太久没人声）/ stall（声音源停了）/ limit（到每日上限）。"""
        rs = Resampler()
        buf = bytearray()
        n = 0

        async def send_buf():
            nonlocal n
            secs = len(buf) / 2 / 16000
            await ws.send(json.dumps({"type": "session.input_audio_buffer.append",
                                      "audio": base64.b64encode(rs(bytes(buf))).decode("ascii")}))
            buf.clear()
            n = 0
            self.sent_secs += secs
            self.meter.add(secs)

        while True:
            self._drain()
            while self._pending:
                if self._stop:
                    return "stop"
                frame, t = self._pending.popleft()
                if self._base_t is None:
                    self._base_t = t - FRAME_SECS
                buf += frame
                n += 1
                if n >= CHUNK_FRAMES:
                    await send_buf()
                    if self.meter.over_limit():
                        return "limit"
                    if recv.done():
                        break
            if recv.done():
                # 我们没要求关，服务器那边却结束了：有错就把错抛出来，没错也算断线
                recv.result()
                raise ConnectionError("服务器关闭了会话")
            if self._stop:
                return "stop"
            if self._finishing:
                self._drain()               # finish() 前一刻刚放进来的帧也要发完
                if self._pending:
                    continue
                if buf:
                    await send_buf()
                return "finish"
            if self.idle_close_secs > 0 and self._latest_t - self._last_voiced_t >= self.idle_close_secs:
                return "idle"
            # 「没人声」是按声音帧的时间算的：声音源自己停了（没有帧进来）它就不走。这里再按真实时间兜一层底
            stall_left = STALL_CLOSE_SECS - (time.monotonic() - self._last_frame_wall)
            if stall_left <= 0:
                return "stall"
            self._wake.clear()
            waker = asyncio.ensure_future(self._wake.wait())
            try:
                await asyncio.wait({waker, recv}, timeout=stall_left + 0.01, return_when=asyncio.FIRST_COMPLETED)
            finally:
                waker.cancel()

    async def _receiver(self, ws):
        async for raw in ws:
            ev = json.loads(raw)
            kind = ev.get("type")
            if kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
                self._got_delta = True
                self._soft_errors = 0
                ms = ev.get("elapsed_ms")
                if ms is not None and self._base_t is not None:
                    t = self._base_t + float(ms) / 1000
                else:
                    t = self._latest_t
                self.emit({"type": "delta", "k": "ja" if "input" in kind else "zh",
                           "text": ev.get("delta") or "", "t": t})
            elif kind == "error":
                reason = classify_error_event(ev.get("error"))
                detail = scrub(json.dumps(ev.get("error"), ensure_ascii=False))
                if reason:
                    raise RtFatal(reason, detail)
                # 普通 error 官方说不会断开会话，所以先继续；但一直报错、一个字不出就是白发声音白花钱
                self._soft_errors += 1
                if self._soft_errors >= self.max_soft_errors:
                    raise RtFatal("disconnected", f"服务器连续报错 {self._soft_errors} 次、中间没有出字：{detail}")
                now = time.monotonic()
                if now - self._soft_error_logged >= SOFT_ERROR_LOG_EVERY:
                    more = f"（另有 {self._soft_error_muted} 条没记）" if self._soft_error_muted else ""
                    self.log.warning("实时同传服务器报错（没断开，继续）：%s%s", detail, more)
                    self._soft_error_logged, self._soft_error_muted = now, 0
                else:
                    self._soft_error_muted += 1
            elif kind == "session.closed":
                return
            # session.output_audio.delta（合成的中文语音）等其它事件：不要，直接丢
