"""读配置：内置默认值 + 仓库里的 data/config.toml 覆盖。不认识的项直接报错。"""
from __future__ import annotations

import copy
import tomllib
from pathlib import Path

from .lang import Lang, resolve

DEFAULT_TOML = '''\
# live-subs 配置。改完要重启（livesubs stop 再 livesubs start）才生效。
# 删掉某一行 = 用默认值。

profile = "local"            # local = 本地 1.8B 小模型（默认；旧写法 lite 也认，是同一档） / local7b = 本地 7B 大模型（好一点但卡，要先 ./install.sh --with-7b） / gpt = OpenAI 翻文字 / realtime = OpenAI 实时同传（声音直接发过去，按分钟收费）
draft = true                 # 话还没说完时，先出一版灰色的「半句中文」
record = false               # 是否把字幕存成文件
record_dir = "data/records"   # 字幕文件放哪。相对路径从 live-subs 这个文件夹算起；也可以写别的绝对路径

[capture]
selftest = true              # 启动时放一声 1% 音量的测试音，检查有没有抓声音的权限
zero_rebuild_secs = 10       # 有别的程序在放、却连续多少秒抓不到声音就重建抓取；0 = 关
pids = []                    # 实验：只抓这些进程；空 = 抓全部

[vad]
start_threshold = 0.5        # 背景音乐多、老是误触发时调到 0.6
end_threshold = 0.35
pause_ms = 400               # 句尾停顿多久算一句说完
pause_ms_after_6s = 250
pause_ms_after_10s = 150
force_flush_secs = 12        # 说满这么久后，一有小间隙就定稿
hard_flush_secs = 15         # 说满这么久还没间隙，硬定稿
merge_gap_ms = 400           # 设成 800：话没说完的片段多等 0.4 秒，能接上后面就合成一条（独白好一点，多人对话会把两个人的话粘在一起）
min_speech_ms = 250

[asr]
locale = "ja-JP"             # 听什么语言：ja / en / ko / fr …（livesubs langs 看全部）。只想这一次换：start --lang en
mode = "dual"                # dual = 快的出临时字 + 准的出定稿；fast_only = 只开快的
feed_ms = 96
split_over_chars = 40        # 这里和下面的「几个字」都按日语字算；英语等字母文字自动换算（1 个字约等于 2.2 个字母）

[translate]
context_window_secs = 90
draft_min_new_chars = 6
slow_pause_draft_ms = 3500   # 最近 10 句中文延迟中位数超过它，就停发半句 60 秒
backlog_skip_secs = 12

[backend.sr]
base_url = "http://127.0.0.1:8092/v1"
prompt_style = "hymt_stream"
context_sentences = 5
first_token_timeout = 2
total_timeout = 4
params = { temperature = 0, top_k = 1, max_tokens = 160, cache_prompt = true, repeat_penalty = 1.0 }
launch = { model = "models/Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf", port = 8092, ctx = 2048 }

[backend.hy7]                # 可选的 7B 大模型，只有 local7b 档用。模型文件默认不下载：./install.sh --with-7b
base_url = "http://127.0.0.1:8091/v1"
prompt_style = "hymt"
context_sentences = 4
first_token_timeout = 5
total_timeout = 10
params = { temperature = 0, top_k = 1, max_tokens = 160, cache_prompt = true }
launch = { model = "models/Hy-MT3-7B-Q4_K_M.gguf", port = 8091, ctx = 4096 }

[backend.openai]
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"
model = "gpt-6.1-terra"
prompt_style = "generic"
context_sentences = 6
first_token_timeout = 3
total_timeout = 8
params = { temperature = 0.2, max_completion_tokens = 200, reasoning_effort = "none" }

[profiles.local]
final = "sr"
draft = "sr"

[profiles.local7b]           # 定稿用 7B（质量好一点，占约 5.7 GB 内存，16G 的机器上会卡），半句还是小模型
final = "hy7"
draft = "sr"

[profiles.gpt]
final = "openai"
draft = "sr"
fallback = "sr"              # GPT 连续连不上时，先整体换成本地小模型

[profiles.realtime]          # 这三项是 realtime 档出问题时退回去用的链路（和 gpt 档一样）
final = "openai"
draft = "sr"
fallback = "sr"

[realtime]                   # --profile realtime：把电脑放出的声音直接发给 OpenAI 实时同传，原文和中文都由它出；自动判断是什么语言
url = "wss://api.openai.com/v1/realtime/translations"
model = "gpt-realtime-translate"
transcription_model = "gpt-realtime-whisper"   # 出原文用的模型
target_language = "zh"
api_key_env = "OPENAI_API_KEY"
idle_close_secs = 45.0       # 省钱：连续这么多秒没有人声就断开，再有人说话自动连上；0 = 一直连着
preroll_secs = 1.5           # 重新连上时，把之前留着的这么多秒声音先补发过去，免得丢句首
max_minutes_per_day = 240.0  # 省钱：一天最多发这么多分钟声音（240 分钟约 8 美元），到了就退回 gpt 档；0 = 不限
price_per_minute = 0.034     # 每分钟多少美元（只用来算 status 里的花费）
connect_timeout = 6.0
max_failures = 3             # 连续断线这么多次就退回 gpt 档
max_sessions_per_minute = 6  # 60 秒内最多连这么多次，超了就退回 gpt 档（防止服务器一连上就断、反复重连）
ja_max_chars = 44            # 一句原文最多这么多字，超了在逗号处切开（ja 开头的几项管的都是「原文」，不只是日语）
zh_max_chars = 34
pair_lag_secs = 1.5          # 写记录时原文和中文配对：中文一般比原文晚这么多秒

[overlay]
ja_font_size = 22
zh_font_size = 28
width_ratio = 0.7
max_width = 1400
bottom_margin = 60
max_entries = 2
linger_secs = 5
idle_hide_secs = 6
show_ja = true               # 要不要显示原文；关掉就只显示中文
click_through = false        # true = 鼠标能穿过字幕条点到下面的视频（但字幕条就拖不动了）
'''

DEFAULTS = tomllib.loads(DEFAULT_TOML)

BACKEND_FIELDS = {
    "base_url": str, "api_key_env": str, "model": str, "prompt_style": str,
    "context_sentences": int, "first_token_timeout": (int, float), "total_timeout": (int, float),
    "params": dict, "launch": dict,
}
LAUNCH_FIELDS = {"model": str, "port": int, "ctx": int}
PROFILE_FIELDS = {"final": str, "draft": str, "fallback": str}
PROMPT_STYLES = ("hymt", "hymt_stream", "generic")
PROFILE_ALIASES = {"lite": "local"}    # 以前的小模型档叫 lite，现在它就是默认档；旧写法继续能用
MODEL_7B = "Hy-MT3-7B-Q4_K_M.gguf"
MODEL_SIZES = {
    MODEL_7B: 5_145_531_232,
    "Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf": 1_133_080_672,
}
MODEL_SHA256 = {             # install.sh 下载完会核对（和 install.sh 里写的是同一组数，有单元测试看着）
    MODEL_7B: "e08a5098918c6615e1a84fbe714637237bfdc832e17761bdde4bb65878eb17c9",
    "Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf": "857a2c94c3026d19f4e207863182ccddc8cc5a8adabaee8ecca351b1a8947597",
}
# 可选的模型：install.sh 默认不下载，没有它别的档位照常用
OPTIONAL_MODELS = {MODEL_7B}
MODEL_7B_HELP = ("7B 模型是可选的，默认不下载。想用就运行 ./install.sh --with-7b"
                 "（约 5.1 GB；用的时候占内存约 5.7 GB，16G 内存的电脑上会明显变卡）")
MODEL_URLS = {
    MODEL_7B: "https://huggingface.co/tencent/Hy-MT3-7B-GGUF/resolve/main/Hy-MT3-7B-Q4_K_M.gguf",
    "Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf": "https://huggingface.co/febilly/Hy-MT3-1.8B-StreamRevise-GGUF/resolve/main/Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf",
}


class ConfigError(Exception):
    pass


def _type_ok(value, default):
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, type(default))


def _check_fields(where, table, fields):
    if not isinstance(table, dict):
        raise ConfigError(f"配置 [{where}] 应该是一个表")
    for k, v in table.items():
        if k not in fields:
            raise ConfigError(f"配置里有不认识的项：[{where}] {k}")
        if not isinstance(v, fields[k]) or isinstance(v, bool):
            raise ConfigError(f"配置项类型不对：[{where}] {k} = {v!r}")


def merge(user: dict) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    for key, val in user.items():
        if key == "backend":
            if not isinstance(val, dict):
                raise ConfigError("配置 [backend] 应该是一个表")
            for name, b in val.items():
                _check_fields(f"backend.{name}", b, BACKEND_FIELDS)
                if "launch" in b:
                    _check_fields(f"backend.{name}.launch", b["launch"], LAUNCH_FIELDS)
                dst = cfg["backend"].setdefault(name, {})
                for k, v in b.items():
                    # launch / params 是小表：只改其中一项时，别的项要留着
                    if k in ("launch", "params") and isinstance(dst.get(k), dict):
                        dst[k] = {**dst[k], **v}
                    else:
                        dst[k] = v
        elif key == "profiles":
            if not isinstance(val, dict):
                raise ConfigError("配置 [profiles] 应该是一个表")
            for name, p in val.items():
                _check_fields(f"profiles.{name}", p, PROFILE_FIELDS)
                cfg["profiles"].setdefault(name, {}).update(p)
        elif key not in DEFAULTS:
            raise ConfigError(f"配置里有不认识的项：{key}")
        elif isinstance(DEFAULTS[key], dict):
            if not isinstance(val, dict):
                raise ConfigError(f"配置 [{key}] 应该是一个表")
            for k, v in val.items():
                if k not in DEFAULTS[key]:
                    raise ConfigError(f"配置里有不认识的项：[{key}] {k}")
                if not _type_ok(v, DEFAULTS[key][k]):
                    raise ConfigError(f"配置项类型不对：[{key}] {k} = {v!r}")
                cfg[key][k] = v
        else:
            if not _type_ok(val, DEFAULTS[key]):
                raise ConfigError(f"配置项类型不对：{key} = {val!r}")
            cfg[key] = val
    validate(cfg)
    return cfg


def validate(cfg: dict):
    # 旧档位名换成现在的名字（配置里自己定义了同名档位的话，用自己的）
    if cfg["profile"] in PROFILE_ALIASES and cfg["profile"] not in cfg["profiles"]:
        cfg["profile"] = PROFILE_ALIASES[cfg["profile"]]
    prof = cfg["profile"]
    if prof not in cfg["profiles"]:
        raise ConfigError(f"没有这个档位：{prof}（可选：{'、'.join(cfg['profiles'])}）")
    for pname, p in cfg["profiles"].items():
        if "final" not in p:
            raise ConfigError(f"[profiles.{pname}] 缺少 final")
        for role in ("final", "draft", "fallback"):
            if role in p and p[role] not in cfg["backend"]:
                raise ConfigError(f"[profiles.{pname}] {role} = {p[role]!r}，但没有 [backend.{p[role]}]")
    for name, b in cfg["backend"].items():
        if "base_url" not in b:
            raise ConfigError(f"[backend.{name}] 缺少 base_url")
        if b.get("prompt_style", "generic") not in PROMPT_STYLES:
            raise ConfigError(f"[backend.{name}] prompt_style 只能是 {PROMPT_STYLES}")
        if "launch" in b:
            for k in LAUNCH_FIELDS:
                if k not in b["launch"]:
                    raise ConfigError(f"[backend.{name}] launch 里缺少 {k}（要有 model、port、ctx 三项）")
    try:
        cfg["asr"]["locale"] = resolve(cfg["asr"]["locale"]).locale       # en → en-US
    except ValueError as e:
        raise ConfigError(f"[asr] locale：{e}") from e
    if cfg["asr"]["mode"] not in ("dual", "fast_only"):
        raise ConfigError("[asr] mode 只能是 dual 或 fast_only")
    v = cfg["vad"]
    if v["hard_flush_secs"] < v["force_flush_secs"]:
        raise ConfigError("[vad] hard_flush_secs 不能比 force_flush_secs 小")
    for k in ("start_threshold", "end_threshold"):
        if not 0 < v[k] < 1:
            raise ConfigError(f"[vad] {k} 要在 0 和 1 之间（现在是 {v[k]}）")
    if v["end_threshold"] > v["start_threshold"]:
        raise ConfigError("[vad] end_threshold 不能比 start_threshold 大")
    for k in ("pause_ms", "pause_ms_after_6s", "pause_ms_after_10s", "force_flush_secs", "hard_flush_secs",
              "min_speech_ms"):
        if v[k] <= 0:
            raise ConfigError(f"[vad] {k} 要大于 0")
    if v["merge_gap_ms"] < 0:
        raise ConfigError("[vad] merge_gap_ms 不能是负数")
    r = cfg["realtime"]
    for k in ("idle_close_secs", "preroll_secs", "max_minutes_per_day", "price_per_minute", "pair_lag_secs"):
        if r[k] < 0:
            raise ConfigError(f"[realtime] {k} 不能是负数")
    if r["connect_timeout"] <= 0 or r["max_failures"] < 1:
        raise ConfigError("[realtime] connect_timeout 要大于 0，max_failures 至少是 1")
    if r["max_sessions_per_minute"] < 1:
        raise ConfigError("[realtime] max_sessions_per_minute 至少是 1")
    for k in ("ja_max_chars", "zh_max_chars"):
        if r[k] < 8:
            raise ConfigError(f"[realtime] {k} 至少是 8")
    # ws:// 不加密，key 会明文发出去：只允许连本机（测试用）
    from urllib.parse import urlsplit
    u = urlsplit(r["url"])
    if u.username or u.password or not u.hostname or not (
            u.scheme == "wss" or (u.scheme == "ws" and u.hostname in ("127.0.0.1", "localhost"))):
        raise ConfigError("[realtime] url 要以 wss:// 开头")
    import math
    for k in ("idle_close_secs", "preroll_secs", "max_minutes_per_day", "price_per_minute", "connect_timeout"):
        if not math.isfinite(r[k]):
            raise ConfigError(f"[realtime] {k} 要是一个正常的数")
    for sec, keys in (("asr", ("feed_ms", "split_over_chars")),
                      ("translate", ("context_window_secs", "backlog_skip_secs"))):
        for k in keys:
            if cfg[sec][k] <= 0:
                raise ConfigError(f"[{sec}] {k} 要大于 0")


def load(path: Path | None = None, overrides: dict | None = None) -> dict:
    """overrides 是命令行给的顶层覆盖（profile、draft、record）。"""
    from . import paths
    path = path or paths.CONFIG_FILE
    user = {}
    if path.exists():
        try:
            user = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"配置文件 {path} 格式有错：{e}") from e
    cfg = merge(user)
    for k, v in (overrides or {}).items():
        if v is not None:
            cfg[k] = v
    validate(cfg)
    return cfg


def write_default(path: Path, locale: str = "ja-JP") -> bool:
    """没有配置文件时写一份带注释的默认配置（locale：安装时选的语言）。已有就不动。"""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEFAULT_TOML.replace('locale = "ja-JP"', f'locale = "{locale}"', 1), encoding="utf-8")
    return True


def lang_of(cfg: dict) -> Lang:
    """现在听的是什么语言。"""
    return resolve(cfg["asr"]["locale"])


def profile_backends(cfg: dict, profile: str | None = None) -> list[str]:
    """这个档位会用到的所有后端（定稿、半句、回退）。"""
    p = cfg["profiles"][profile or cfg["profile"]]
    return list(dict.fromkeys(p[r] for r in ("final", "draft", "fallback") if p.get(r)))


def model_name(cfg: dict, backend: str) -> str | None:
    launch = cfg["backend"][backend].get("launch")
    return Path(launch["model"]).name if launch else None


def uses_7b(cfg: dict, profile: str | None = None) -> bool:
    return any(model_name(cfg, b) == MODEL_7B for b in profile_backends(cfg, profile))


def shift_ports(cfg: dict, offset: int):
    """--file 模式和实时服务同时开时，本地模型换一组端口。"""
    for b in cfg["backend"].values():
        if "launch" in b:
            old = b["launch"]["port"]
            b["launch"]["port"] = old + offset
            b["base_url"] = b["base_url"].replace(f":{old}/", f":{old + offset}/")
