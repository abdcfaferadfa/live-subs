"""OpenAI 兼容接口的统一客户端（流式）。本地 llama-server 和 OpenAI 用同一份代码。"""
from __future__ import annotations

import json
import os
import threading
import time

import httpx


class TranslateError(Exception):
    def __init__(self, kind: str, msg: str = ""):
        super().__init__(f"{kind}: {msg}" if msg else kind)
        self.kind = kind          # connect / first_token_timeout / total_timeout / http / broken / cancelled
        self.msg = msg


class Cancel:
    """抢占用：cancel() 之后正在跑的请求会尽快断开。"""

    def __init__(self):
        self.flag = threading.Event()
        self._resp = None
        self._lock = threading.Lock()

    def attach(self, resp):
        with self._lock:
            self._resp = resp

    def cancel(self):
        self.flag.set()
        with self._lock:
            r = self._resp
        if r is not None:
            # 光 close() 打断不了另一个线程里正卡着的读（实测要等到超时，白等 2 秒）；
            # 直接把底下的 socket 关掉，读那边会立刻出错返回，llama-server 也会停止生成。
            try:
                import socket as _socket
                sock = r.extensions["network_stream"].get_extra_info("socket")
                sock.shutdown(_socket.SHUT_RDWR)
            except Exception:
                try:
                    r.close()
                except Exception:
                    pass


def load_api_key(env_name: str, env_file=None) -> str | None:
    """环境变量优先，其次 ~/.config/livesubs/openai.env 里的一行 NAME=值。"""
    if not env_name:
        return None
    v = os.environ.get(env_name)
    if v:
        return v.strip()
    if env_file and os.path.exists(env_file):
        for line in open(env_file, encoding="utf-8"):
            line = line.strip()
            if line.startswith(env_name + "="):
                return line.split("=", 1)[1].strip().strip("\"'") or None
    return None


class Backend:
    def __init__(self, name: str, cfg: dict, api_key: str | None = None):
        self.name = name
        self.base_url = cfg["base_url"].rstrip("/")
        self.model = cfg.get("model", name)
        self.style = cfg.get("prompt_style", "generic")
        self.context_sentences = int(cfg.get("context_sentences", 4))
        self.params = dict(cfg.get("params", {}))
        self.first_token_timeout = float(cfg.get("first_token_timeout", 5))
        self.total_timeout = float(cfg.get("total_timeout", 10))
        self.is_local = "launch" in cfg
        self.api_key = api_key
        self.needs_key = bool(cfg.get("api_key_env"))
        # 云端接口强制走 IPv4：实测这台机器上 httpx 新建连接先试 IPv6 会卡几秒到一分钟才退回 IPv4，
        # 每句翻译从 0.7 秒拖到 5 秒以上。本地 llama-server 不受影响，保持原样。
        transport = None if self.is_local else httpx.HTTPTransport(local_address="0.0.0.0", retries=1)
        self._client = httpx.Client(timeout=httpx.Timeout(self.first_token_timeout, connect=2.0), transport=transport)

    def close(self):
        self._client.close()

    def stream(self, messages: list[dict], on_delta=None, cancel: Cancel | None = None,
               timeout_scale: float = 1.0) -> tuple[str, dict]:
        """发一次请求，边收边调 on_delta(目前为止的全文)。返回 (全文, {"first_s","total_s"})。"""
        body = {"model": self.model, "messages": messages, "stream": True, **self.params}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        ftt = self.first_token_timeout * timeout_scale
        total = self.total_timeout * timeout_scale
        t0 = time.monotonic()
        first = None
        text = ""
        finish = None           # 模型说的结束原因：stop / length / …
        done = False            # 见到了 [DONE]
        try:
            with self._client.stream("POST", self.base_url + "/chat/completions", json=body, headers=headers,
                                     timeout=httpx.Timeout(ftt, connect=2.0)) as resp:
                if cancel is not None:
                    cancel.attach(resp)
                    if cancel.flag.is_set():
                        raise TranslateError("cancelled")
                if resp.status_code != 200:
                    detail = resp.read().decode("utf-8", "replace")[:500]
                    raise TranslateError("http", f"{resp.status_code} {detail}")
                for line in resp.iter_lines():
                    if cancel is not None and cancel.flag.is_set():
                        raise TranslateError("cancelled")
                    now = time.monotonic()
                    if now - t0 > total:
                        raise TranslateError("total_timeout")
                    if first is None and now - t0 > ftt:
                        raise TranslateError("first_token_timeout")
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done = True
                        break
                    try:
                        d = json.loads(data)
                    except ValueError:
                        continue
                    for c in d.get("choices") or []:
                        if c.get("finish_reason"):
                            finish = c["finish_reason"]
                        piece = (c.get("delta") or {}).get("content") or ""
                        if piece:
                            if first is None:
                                first = time.monotonic() - t0
                            text += piece
                            if on_delta:
                                on_delta(text)
        except TranslateError:
            raise
        except httpx.ConnectError as e:
            raise TranslateError("connect", str(e)) from e
        except httpx.TimeoutException as e:
            if cancel is not None and cancel.flag.is_set():
                raise TranslateError("cancelled") from e
            raise TranslateError("first_token_timeout" if first is None else "total_timeout", str(e)) from e
        except (httpx.HTTPError, OSError, ValueError, AttributeError) as e:
            if cancel is not None and cancel.flag.is_set():
                raise TranslateError("cancelled") from e
            raise TranslateError("broken", str(e)) from e
        finally:
            if cancel is not None:
                cancel.attach(None)
        if cancel is not None and cancel.flag.is_set():
            raise TranslateError("cancelled")
        if not done and finish is None:
            # 连接半路被对方正常关掉：手上只有半句，不能当成翻完了
            raise TranslateError("broken", "流没有正常结束（没有 [DONE]）")
        dt = time.monotonic() - t0
        return text, {"first_s": first if first is not None else dt, "total_s": dt, "finish": finish}

    def health(self, timeout: float = 1.0) -> bool:
        """本地 llama-server 的 /health。"""
        root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        try:
            r = httpx.get(root + "/health", timeout=timeout)
            return r.status_code == 200
        except httpx.HTTPError:
            return False
