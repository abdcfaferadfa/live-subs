"""启动前检查 + 自检。"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from . import config as config_mod
from . import paths, procs


def needed_backends(cfg: dict, draft: bool = True) -> list[str]:
    """这个档位启动时就要开着的后端。"""
    prof = cfg["profiles"][cfg["profile"]]
    names = [prof["final"]]
    fin_local = "launch" in cfg["backend"][prof["final"]]
    if prof.get("draft") and (draft or not fin_local):
        names.append(prof["draft"])
    return list(dict.fromkeys(names))


def model_check(cfg: dict, name: str) -> str | None:
    launch = cfg["backend"][name].get("launch")
    if not launch:
        return None
    model = Path(launch["model"])
    if not model.is_absolute():
        model = paths.ROOT / model
    want = config_mod.MODEL_SIZES.get(model.name)
    url = config_mod.MODEL_URLS.get(model.name, "<下载地址>")
    optional = model.name in config_mod.OPTIONAL_MODELS
    script = "./install.sh --with-7b" if optional else "./install.sh"
    fix = f"重新下载：curl -L -C - -o '{model}' '{url}'（或者运行 {script}）"
    if not model.exists():
        if optional:
            msg = f"7B 翻译模型还没下载（{model}）。{config_mod.MODEL_7B_HELP}。不想下载就用默认档：livesubs start"
            prof = cfg["profile"]
            if prof != "local7b" and name in config_mod.profile_backends(cfg):
                msg += (f"。（现在用的是 {prof} 档，是配置文件 {paths.CONFIG_FILE} 里的 [profiles.{prof}] 让它用 7B 的；"
                        "如果那是旧版配置留下的，把这一段删掉就用回小模型）")
            return msg
        return f"翻译模型文件不存在：{model}。{fix}"
    size = model.stat().st_size
    if want and size != want:
        return f"翻译模型文件不完整：{model}（{size} 字节，应为 {want}）。{fix}"
    return None


def asr_pack_installed(locale: str) -> bool | None:
    asrd = paths.BIN / "asrd"
    if not asrd.exists():
        return None
    try:
        return subprocess.run([str(asrd), locale, "--check"], timeout=30, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL).returncode == 0
    except Exception:
        return None


def asr_pack_problem(cfg: dict) -> str:
    """语音包没装时给用户看的话。"""
    lang = config_mod.lang_of(cfg)
    try:
        rc = subprocess.run([str(paths.BIN / "asrd"), lang.locale, "--check"], timeout=30, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    except Exception:
        rc = None
    if rc == 4:
        return f"苹果的识别听不了{lang.name}（{lang.locale}）。运行 livesubs langs 看能用哪些语言"
    return (f"{lang.name}语音包没装。请先运行 livesubs setup{setup_flag(cfg)}"
            f"（会下载苹果的{lang.name}语音包，约 350 MB）")


def setup_flag(cfg: dict) -> str:
    """命令后面要不要跟 --lang：和配置文件里写的（或默认的）一样就不用。"""
    lang = config_mod.lang_of(cfg)
    try:
        same = config_mod.lang_of(config_mod.load()) == lang
    except config_mod.ConfigError:
        same = False
    if same:
        return ""
    from .lang import LANGS
    return f" --lang {lang.code if LANGS[lang.code] == lang else lang.locale}"


def list_locales() -> list[dict] | None:
    """苹果能听的语言：[{locale, installed, dictation}]。识别程序没编译 / 太旧时返回 None。"""
    try:
        r = subprocess.run([str(paths.BIN / "asrd"), "--list"], timeout=30, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return json.loads(r.stdout)["locales"] if r.returncode == 0 else None
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None


def websockets_problem() -> str | None:
    """realtime 档连 OpenAI 要用 websockets 这个 Python 包（15 以上）。缺了 / 太旧就返回给用户看的话。"""
    try:
        import websockets
    except ImportError:
        return ("缺少 websockets 这个 Python 包，realtime 档（实时同传）用不了。"
                "请重新运行 ./install.sh 把它装上")
    ver = str(getattr(websockets, "__version__", "") or "")
    try:
        major = int(ver.split(".")[0])
    except ValueError:
        return None
    if major < 15:
        return f"websockets 这个 Python 包太旧了（现在是 {ver}，realtime 档要 15 以上）。请重新运行 ./install.sh"
    return None


def preflight(cfg: dict, file_mode: bool = False, no_overlay: bool = False, draft: bool = True,
              check_ports: bool = True) -> tuple[list[str], list[str]]:
    """返回 (不能启动的原因, 警告)。"""
    errors: list[str] = []
    warnings: list[str] = []
    need_bins = ["asrd"] + ([] if file_mode else ["syscap"]) + ([] if no_overlay else ["overlay"])
    for b in need_bins:
        if not (paths.BIN / b).exists():
            errors.append(f"还没编译 {b}。请先运行 ./install.sh（或 livesubs setup）")
    if file_mode and not shutil.which("ffmpeg"):
        errors.append("没找到 ffmpeg，请先运行 brew install ffmpeg")
    if cfg["profile"] == "realtime":
        msg = websockets_problem()      # 不先查的话，缺包会被当成「连不上」悄悄退回 gpt 档
        if msg:
            errors.append(msg)
    names = needed_backends(cfg, draft)
    if any("launch" in cfg["backend"][n] for n in names) and not shutil.which("llama-server"):
        errors.append("没找到 llama-server，请先运行 brew install llama.cpp")
    for n in names:
        msg = model_check(cfg, n)
        if msg:
            errors.append(msg)
        launch = cfg["backend"][n].get("launch")
        if launch and check_ports and procs.port_in_use(launch["port"]):
            errors.append(f"{launch['port']} 端口被别的程序占着（{procs.port_owner(launch['port'])}）。"
                          "请关掉它，或在配置里换端口")
    if (paths.BIN / "asrd").exists():
        ok = asr_pack_installed(cfg["asr"]["locale"])
        if ok is False:
            msg = asr_pack_problem(cfg)
            if cfg["profile"] == "realtime":        # 实时同传用不到语音包，只有断线退回时才要
                warnings.append("实时同传能用，但万一断线就退不回普通识别，字幕会停：" + msg)
            else:
                errors.append(msg)
    if any(config_mod.model_name(cfg, n) == config_mod.MODEL_7B for n in names):
        warnings.append(procs.memory_warning_7b())
    return errors, warnings


def run_doctor(cfg: dict, gpt: bool = False, realtime: bool = False) -> int:
    ok_all = True

    def line(ok, text, fix=None):
        nonlocal ok_all
        mark = "✓" if ok else ("✗" if ok is False else "–")
        print(f" {mark} {text}")
        if ok is False:
            ok_all = False
            if fix:
                print(f"     怎么修：{fix}")

    print("live-subs 自检")
    for b in ("syscap", "asrd", "overlay"):
        line((paths.BIN / b).exists(), f"程序 {b}", "运行 ./install.sh")
    line(bool(shutil.which("llama-server")), "llama-server（跑本地翻译模型）", "brew install llama.cpp")
    line(bool(shutil.which("ffmpeg")), "ffmpeg（--file 模式要用）", "brew install ffmpeg")
    all_local = [n for n, b in cfg["backend"].items() if "launch" in b]
    in_use = config_mod.profile_backends(cfg)
    local_names = []                 # 要认真查的：现在这个档位用得到的，或者文件已经在的
    for name in all_local:
        msg = model_check(cfg, name)
        optional = config_mod.model_name(cfg, name) in config_mod.OPTIONAL_MODELS
        if msg is not None and optional and name not in in_use:
            # 可选的 7B 没下载、现在的档位也用不到它：不算问题
            print(f" – 翻译模型 {name}（7B，可选）：没下载，只有 --profile local7b 才用得到。"
                  "想用就运行 ./install.sh --with-7b（约 5.1 GB）")
            continue
        local_names.append(name)
        line(msg is None, f"翻译模型 {name}" + ("" if msg is None else f"：{msg}"))
    pack = asr_pack_installed(cfg["asr"]["locale"])
    line(pack, f"苹果{config_mod.lang_of(cfg).name}语音包（配置里的语言）", "运行 livesubs setup")
    running = procs.engine_pid()
    for name in local_names:
        launch = cfg["backend"][name]["launch"]
        busy = procs.port_in_use(launch["port"])
        if busy and running:
            line(True, f"端口 {launch['port']}：字幕服务自己在用")
        else:
            line(not busy, f"端口 {launch['port']} 空闲" if not busy else
                 f"端口 {launch['port']} 被占（{procs.port_owner(launch['port'])}）", "关掉占用的程序，或在配置里换端口")
    mem = procs.memory_status()
    w = procs.memory_tight(mem)
    print(f" {'!' if w else '✓'} 内存：空闲 {mem['free_pct']}%，交换内存已用 {mem['swap_used_gb']} GB"
          + ("（偏紧：字幕可能变慢，可以先关掉几个不用的程序）" if w else ""))
    n = len(procs.orphans())
    line(n == 0, "没有上次遗留的进程" if n == 0 else f"上次没关干净，还有 {n} 个遗留进程", "运行 livesubs stop")
    if running:
        print(" – 抓声音自测：字幕服务正在运行，跳过（看 livesubs status）")
    elif (paths.BIN / "syscap").exists():
        print("   正在做抓声音自测（会放一声很小的测试音）…")
        res = procs.capture_selftest()
        if res.get("ok"):
            line(True, f"抓声音自测：抓到了（{res['nonzero']} 个非 0 采样点）")
        else:
            line(False, "抓声音自测：没抓到声音", res.get("error") or procs.PERMISSION_HELP)
    from .translate.backend import Backend, load_api_key
    key = load_api_key(cfg["backend"].get("openai", {}).get("api_key_env", "OPENAI_API_KEY"), paths.OPENAI_ENV)
    if gpt:
        if not key:
            line(False, "GPT：没找到 API key",
                 f"去 platform.openai.com 建一个 API key（不是 ChatGPT 会员），写进 {paths.OPENAI_ENV}：OPENAI_API_KEY=sk-...")
        else:
            from .translate import prompts
            b = Backend("openai", cfg["backend"]["openai"], api_key=key)
            try:
                text, info = b.stream(prompts.build("generic", "今日はいい天気ですね。"), timeout_scale=3)
                line(True, f"GPT 能用：「{text.strip()}」（{info['total_s']:.2f} 秒）")
            except Exception as e:
                line(False, f"GPT 调用失败：{e}", "检查 key、余额，以及配置里 [backend.openai] 的 model 和 params")
    else:
        print(f" – GPT key：{'有（livesubs doctor --gpt 可以真调一次试试）' if key else '没有（只用本地模型的话不需要）'}")
    if realtime:
        from . import rt_client, rt_usage
        r = cfg["realtime"]
        rkey = load_api_key(r["api_key_env"], paths.OPENAI_ENV)
        ws_msg = websockets_problem()
        usage = rt_usage.summary(paths.RT_USAGE_FILE, r["price_per_minute"])
        if usage.get("broken"):
            line(False, "实时同传：" + usage["broken"], f"rm '{paths.RT_USAGE_FILE}'")
        if ws_msg:
            line(False, "实时同传：" + ws_msg, "重新运行 ./install.sh")
        elif not rkey:
            line(False, "实时同传：没找到 API key", f"写进 {paths.OPENAI_ENV}：OPENAI_API_KEY=sk-...")
        else:
            import time
            t0 = time.monotonic()
            ok, reason, detail = rt_client.probe(r, rkey)
            if ok:
                line(True, f"实时同传能连上（{r['model']}，握手 {time.monotonic() - t0:.1f} 秒；只握手没发声音，不花钱）")
            else:
                line(False, f"实时同传连不上：{rt_client.FATAL_TEXT.get(reason, reason)}（{detail}）",
                     "检查 key、余额、网络，以及配置里 [realtime] 的 url / model / target_language")
    print("全部正常。" if ok_all else "有问题，见上面的 ✗。")
    return 0 if ok_all else 1
