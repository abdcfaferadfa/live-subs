"""livesubs 命令：setup / doctor / langs / start / stop / status。"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import config as config_mod
from . import doctor, paths, procs
from .lang import LANGS, resolve


PROFILE_LABELS = {"local": "本地小模型", "local7b": "本地 7B", "gpt": "GPT", "realtime": "实时同传"}


def _load_cfg(args) -> dict:
    overrides = {}
    if getattr(args, "profile", None):
        overrides["profile"] = args.profile
    if getattr(args, "no_draft", False):
        overrides["draft"] = False
    if getattr(args, "record", False):
        overrides["record"] = True
    return config_mod.load(overrides=overrides)


def _overrides(args) -> dict:
    o = {}
    if args.profile:
        o["profile"] = args.profile
    if args.no_draft:
        o["draft"] = False
    if args.record:
        o["record"] = True
    return o


def _section_overrides(args) -> dict:
    out: dict = {}
    for item in args.set or []:
        try:
            key, val = item.split("=", 1)
            section, name = key.split(".", 1)
            default = config_mod.DEFAULTS[section][name]
        except (ValueError, KeyError):
            raise config_mod.ConfigError(f"--set 写法不对：{item}（例子：--set vad.merge_gap_ms=400）")
        try:
            if isinstance(default, bool):
                v = val.lower() in ("1", "true", "yes")
            elif isinstance(default, int):
                v = int(val)
            elif isinstance(default, float):
                v = float(val)
            else:
                v = val
        except ValueError:
            raise config_mod.ConfigError(f"--set 的值不对：{item}（这一项要填数字）")
        out.setdefault(section, {})[name] = v
    if getattr(args, "zh_only", False):
        out.setdefault("overlay", {})["show_ja"] = False
    if getattr(args, "lang", None):
        out.setdefault("asr", {})["locale"] = _resolve_lang(args.lang)
    return out


def _resolve_lang(s: str) -> str:
    try:
        return resolve(s).locale
    except ValueError as e:
        raise config_mod.ConfigError(f"--lang：{e}") from e


def cmd_start(args) -> int:
    try:
        cfg = _load_cfg(args)
        section_overrides = _section_overrides(args)
        for sec, kv in section_overrides.items():
            cfg[sec].update(kv)
        config_mod.validate(cfg)
    except config_mod.ConfigError as e:
        print(f"配置有问题：{e}")
        return 2
    if args.fast and not args.file:
        print("--fast 只能和 --file 一起用")
        return 2
    if cfg["profile"] == "realtime":
        from .translate.backend import load_api_key
        if args.fast:
            print("realtime 档要按真实速度把声音发给 OpenAI，不支持 --fast（去掉 --fast 就行）")
            return 2
        if not load_api_key(cfg["realtime"]["api_key_env"], paths.OPENAI_ENV):
            print(f"realtime 档需要 OpenAI 的 API key：写进 {paths.OPENAI_ENV}（一行 OPENAI_API_KEY=sk-...）")
            return 2

    if args.file:
        running = procs.engine_pid()
    else:
        # 这一小段要互斥：查有没有在跑 → 清遗留 → 占住 PID 文件
        with procs.control_lock():
            running = procs.engine_pid()
            if running is None:
                n = procs.cleanup_orphans()
                if n:
                    print(f"清理了上次没关干净的 {n} 个进程")
                if args.foreground:
                    procs.write_pid_file(os.getpid())       # 前台模式：engine 就在本进程里
            res = _start_live(args, cfg, section_overrides, running)
        # 下面这些要等很久，放在锁外面
        if res is _RUN_FOREGROUND:
            from . import engine
            print("前台运行中，按 Ctrl-C 停止。")
            if cfg["profile"] == "realtime":
                print(RT_PRIVACY_NOTE)
                print(_rt_lang_note(config_mod.lang_of(cfg).name))
            return engine.run(cfg, _opts(args, section_overrides))
        if isinstance(res, int):
            return res
        return _wait_started(res)
    return _start_file(args, cfg, section_overrides, running)


def _opts(args, section_overrides) -> dict:
    return {
        "overrides": _overrides(args), "section_overrides": section_overrides,
        "file": os.path.abspath(args.file) if args.file else None, "fast": args.fast,
        "no_overlay": args.no_overlay, "out": args.out, "reset_position": args.reset_position,
        "debug": args.debug, "foreground": args.foreground or bool(args.file), "tag": args.tag,
        "quiet": args.quiet, "snapshot": args.snapshot, "snapshot_after": args.snapshot_after,
    }


def _start_file(args, cfg, section_overrides, running) -> int:
    opts = _opts(args, section_overrides)
    if not os.path.exists(args.file):
        print(f"找不到文件：{args.file}")
        return 2
    if running:
        # 实时服务在跑：另起一套（端口 +10）
        opts["port_offset"] = 10
        config_mod.shift_ports(cfg, 10)
        if config_mod.uses_7b(cfg):
            print("注意：实时字幕服务正在运行，再开一个本地 7B 模型内存会很挤。"
                  "建议先 livesubs stop，或者去掉 --profile local7b 用默认档。")
    errors, warnings = doctor.preflight(cfg, file_mode=True, no_overlay=args.no_overlay or args.fast,
                                        draft=cfg["draft"] and not args.fast)
    if errors:
        for e in errors:
            print("✗ " + e)
        return 2
    for w in warnings:
        print("! " + w)
    from . import engine
    code = engine.run(cfg, opts)
    out = Path(args.out or paths.DEFAULT_RUNS_DIR)
    stem = Path(args.file).stem + (f".{args.tag}" if args.tag else "")
    if code == 0:
        print(f"完成。字幕：{out / (stem + '.srt')}\n      记录：{out / (stem + '.jsonl')}\n"
              f"      统计：{out / (stem + '.metrics.json')}")
    else:
        print("没跑成，看上面的报错。")
    return code


def _start_live(args, cfg, section_overrides, running) -> int:
    """在 control_lock 里被调：返回前要么已经占住 PID 文件，要么确定不启动。"""
    opts = _opts(args, section_overrides)
    if running:
        print(f"字幕服务已经在运行了（pid {running}）。要重启请先 livesubs stop。")
        return 0
    errors, warnings = doctor.preflight(cfg, file_mode=False, no_overlay=args.no_overlay, draft=cfg["draft"])
    if errors:
        for e in errors:
            print("✗ " + e)
        if args.foreground:
            procs.remove_pid_file(os.getpid())
        return 2
    for w in warnings:
        print("! " + w)

    if args.foreground:
        return _RUN_FOREGROUND

    paths.ensure_dirs()
    procs.write_state({"running": True, "ready": False, "phase": "正在启动", "children": []})
    log = open(paths.LOG_DIR / "engine.out", "ab")
    p = subprocess.Popen([sys.executable, "-m", "livesubs.engine", json.dumps(opts)], cwd=str(paths.ROOT),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    log.close()
    procs.write_pid_file(p.pid)      # 马上占住：engine 自己起来后还会再写一遍（内容一样）
    return p


_RUN_FOREGROUND = object()
RT_PRIVACY_NOTE = "注意：这一档会把电脑放出的声音发给 OpenAI，按分钟收费。打电话、开会前记得 stop。"


def _rt_lang_note(name: str) -> str:
    return f"放什么语言会自动判断。万一断线要退回普通识别，会按{name}听；看别的语言请加 --lang（代码看 livesubs langs）。"


def _wait_started(p) -> int:
    print("正在启动字幕服务", end="", flush=True)
    last_phase = None
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        time.sleep(0.5)
        st = procs.read_state()
        if st.get("ready") and st.get("pid") == p.pid:
            print()
            label = PROFILE_LABELS.get(st.get("profile"), st.get("profile"))
            rt = st.get("profile") == "realtime" and not st.get("rt_fallback")
            heard = "自动判断语言" if rt else st.get("lang")
            print(f"字幕已开启 · {label} · {heard}（pid {p.pid}）。停止：livesubs stop；查看：livesubs status")
            if rt:
                print(RT_PRIVACY_NOTE)
                print(_rt_lang_note(st.get("lang")))
            for w in st.get("warnings") or []:
                print("! " + w)
            return 0
        if p.poll() is not None or st.get("failed"):
            print()
            print("启动失败：" + (st.get("failed") or f"engine 退出了（返回码 {p.returncode}）"))
            print(f"日志：{paths.LOG_DIR / 'engine.log'}")
            procs.cleanup_orphans()
            return 1
        if st.get("phase") and st.get("phase") != last_phase:
            last_phase = st["phase"]
            print(f"\n  {last_phase}", end="", flush=True)
        else:
            print(".", end="", flush=True)
    print("\n启动超时。运行 livesubs stop 清理，再看日志：" + str(paths.LOG_DIR / "engine.log"))
    return 1


def cmd_stop(args) -> int:
    with procs.control_lock():
        return _stop_locked()


def _stop_locked() -> int:
    pid = procs.engine_pid()
    if pid is None:
        n = procs.cleanup_orphans()
        print(f"清理了上次没关干净的 {n} 个进程。" if n else "字幕服务没有在运行。")
        return 0
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None
    os.kill(pid, signal.SIGTERM)
    end = time.monotonic() + 8
    while time.monotonic() < end:
        if procs.proc_info(pid) is None:
            break
        time.sleep(0.1)
    else:
        # engine 启动时自成一个进程组，里面只有它和它启动的子进程
        if pgid == pid:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.3)
    n = procs.cleanup_orphans()
    procs.remove_pid_file(pid)
    st = procs.read_state()
    print("字幕服务已停止。" + (f"（另外清理了 {n} 个遗留进程）" if n else ""))
    if st.get("record"):
        print(f"字幕记录：{st['record']}（同名 .srt 也在）")
    return 0


def _fmt_secs(s: float) -> str:
    s = int(s)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h} 小时 {m} 分" if h else (f"{m} 分 {s} 秒" if m else f"{s} 秒")


RT_STATE_TEXT = {"standby": "待命（没人说话，没连着，不花钱）", "connecting": "正在连接", "live": "连着，正在发声音",
                 "closing": "正在断开", "retry": "断线了，正在重连", "stopped": "已停"}


def _rt_usage_line() -> str | None:
    """今天 realtime 档用了多少（没用过就不显示）。"""
    from . import rt_usage
    try:
        r = config_mod.load()["realtime"]
    except config_mod.ConfigError:
        r = config_mod.DEFAULTS["realtime"]
    u = rt_usage.summary(paths.RT_USAGE_FILE, r["price_per_minute"])
    if u.get("broken"):
        return "实时同传的" + u["broken"]
    if u["minutes"] <= 0:
        return None
    cap = f"，每日上限 {r['max_minutes_per_day']:g} 分钟" if r["max_minutes_per_day"] > 0 else ""
    return f"实时同传今天已用 {u['minutes']:.1f} 分钟，约 ${u['usd']:.2f}{cap}"


def cmd_status(args) -> int:
    pid = procs.engine_pid()
    st = procs.read_state()
    if args.json:
        from . import rt_usage
        st["engine_alive"] = pid is not None
        try:
            price = config_mod.load()["realtime"]["price_per_minute"]
        except config_mod.ConfigError:
            price = config_mod.DEFAULTS["realtime"]["price_per_minute"]
        st["rt_today"] = rt_usage.summary(paths.RT_USAGE_FILE, price)
        print(json.dumps(st, ensure_ascii=False, indent=1))
        return 0
    usage = _rt_usage_line()
    if pid is None:
        print("字幕服务没有在运行。")
        if usage:
            print(usage + "。")
        if procs.orphans():
            print(f"上次没关干净（还有 {len(procs.orphans())} 个遗留进程），请执行 livesubs stop")
        return 0
    label = PROFILE_LABELS.get(st.get("profile"), st.get("profile"))
    if not st.get("ready"):
        print(f"字幕服务正在启动（pid {pid}）：{st.get('phase') or ''}")
        return 0
    print(f"字幕服务运行中（pid {pid}），已运行 {_fmt_secs(time.time() - st.get('started', time.time()))}")
    heard = "自动判断" if st.get("profile") == "realtime" and not st.get("rt_fallback") else st.get("lang", "日语")
    print(f"  档位：{label}{'' if st.get('draft') else '（不出半句）'}，语言：{heard}"
          + ("，GPT 连不上，正在用本地回退" if st.get("degraded") else ""))
    cap = st.get("capture") or {}
    if cap:
        if cap.get("zero_secs", 0) == 0:
            sound = f"有声音（音量 {cap.get('rms', 0):.4f}）"
        elif cap.get("playing") and st.get("capture_proven"):
            sound = f"有程序开着声音输出，但已 {cap['zero_secs']} 秒是静音（之前抓到过声音，权限没问题）"
        elif cap.get("playing"):
            sound = f"有程序在放，但已 {cap['zero_secs']} 秒没抓到声音"
        else:
            sound = "现在没有程序在出声"
        print(f"  声音：{sound}；{'有人在说话' if st.get('speaking') else '没有人声'}"
              f"；重建 {cap.get('rebuilds', 0)} 次，丢失 {cap.get('dropped', 0)} 秒")
    print(f"  已出字幕 {st.get('sentences', 0)} 句" + (f"，过滤掉 {sum((st.get('dropped') or {}).values())} 句"
                                                  if st.get("dropped") else ""))
    if st.get("zh_median_ms") is not None:
        print(f"  最近 20 句延迟（中位数）：原文定稿 {st.get('ja_median_ms')} 毫秒，中文整句 {st['zh_median_ms']} 毫秒")
    rss = st.get("rss_mb") or {}
    if rss:
        print("  内存：" + "，".join(f"{k} {v:.0f} MB" for k, v in rss.items() if v))
        if "llama-hy7" in rss:
            print("    （7B 模型主要放在显卡内存里，上面的数字看不全：开着它实际一共约 7 GB）")
    rs = st.get("restarts") or {}
    if any(rs.values()):
        print("  子进程重启过：" + "，".join(f"{k} {v} 次" for k, v in rs.items() if v))
    if st.get("record"):
        print(f"  字幕记录：{st['record']}")
    if st.get("profile") == "realtime" and not st.get("rt_fallback"):
        print(f"  实时同传：{RT_STATE_TEXT.get(st.get('rt_state'), st.get('rt_state'))}")
    if usage:
        print("  " + usage)
    if st.get("has_openai_key") and st.get("profile") not in ("gpt", "realtime"):
        print("  提示：检测到 OpenAI key，想用 GPT 翻译可以 livesubs stop 后 livesubs start --profile gpt")
    for w in st.get("warnings") or []:
        print("  ! " + w)
    return 0


def cmd_setup(args) -> int:
    paths.ensure_dirs()
    print("1/5 编译 Swift 程序")
    r = subprocess.run([str(paths.ROOT / "build.sh")])
    if r.returncode != 0:
        print("编译失败。需要 Xcode Command Line Tools：xcode-select --install")
        return 1
    print("2/5 检查翻译模型")
    try:
        cfg = config_mod.load()
        if args.lang:
            cfg["asr"]["locale"] = _resolve_lang(args.lang)
    except config_mod.ConfigError as e:
        print(f"配置有问题：{e}")
        return 2
    lang, flag = config_mod.lang_of(cfg), doctor.setup_flag(cfg)
    missing = False
    for name in (n for n, b in cfg["backend"].items() if "launch" in b):
        msg = doctor.model_check(cfg, name)
        if (msg is not None and config_mod.model_name(cfg, name) in config_mod.OPTIONAL_MODELS
                and name not in config_mod.profile_backends(cfg)):
            # 可选的 7B 没下载不算没装好
            print(f"  – {name}（7B，可选）没下载。想用 --profile local7b 再运行 ./install.sh --with-7b（约 5.1 GB）")
            continue
        print("  ✓ " + name if msg is None else "  ✗ " + msg)
        missing |= msg is not None
    import shutil
    print("3/5 检查 llama-server / ffmpeg")
    for exe, fix in (("llama-server", "brew install llama.cpp"), ("ffmpeg", "brew install ffmpeg")):
        ok = bool(shutil.which(exe))
        print(f"  {'✓' if ok else '✗'} {exe}" + ("" if ok else f"（请运行 {fix}）"))
        missing |= not ok
    print(f"4/5 检查苹果{lang.name}语音包")
    ok = doctor.asr_pack_installed(cfg["asr"]["locale"])
    if ok:
        print("  ✓ 已装")
    else:
        print("  没装，正在下载（约 350 MB，由系统保管，不用 sudo）…")
        r = subprocess.run([str(paths.BIN / "asrd"), cfg["asr"]["locale"], "--install"])
        if r.returncode == 4:
            print(f"  ✗ 苹果的识别听不了{lang.name}。运行 livesubs langs 看能用哪些语言")
        else:
            print("  ✓ 装好了" if r.returncode == 0 else f"  ✗ 没装成，稍后再运行一次 livesubs setup{flag}")
        missing |= r.returncode != 0
    print("5/5 配置文件和测试音")
    wrote = config_mod.write_default(paths.CONFIG_FILE, cfg["asr"]["locale"])
    flag = doctor.setup_flag(cfg)            # 配置里已经是这种语言的话，启动时就不用再加 --lang
    if paths.OPENAI_ENV.exists():
        os.chmod(paths.OPENAI_ENV, 0o600)        # key 文件只让自己读
    print(f"  {'写了一份默认配置' if wrote else '配置已存在，没动'}：{paths.CONFIG_FILE}")
    procs.make_selftest_wav()
    print()
    if missing:
        print("还有没准备好的东西（见上面的 ✗）。补好后再运行一次。")
        return 1
    print("准备好了。开字幕：" + str(paths.BIN / "livesubs") + " start" + flag)
    if flag:
        print(f"（想每次都听{lang.name}、不用加 --lang：把 {paths.CONFIG_FILE} 里 [asr] 的 locale 改成 \"{lang.locale}\"）")
    print("想少打字可以自己加个别名（不会自动改你的 shell 配置）：")
    print(f"  echo \"alias livesubs='{paths.BIN / 'livesubs'}'\" >> ~/.zshrc")
    print("  （加完要新开一个终端窗口才能用）")
    return 0


def cmd_langs(args) -> int:
    """列出能听的语言。"""
    rows = doctor.list_locales()
    if rows is None:
        print("查不到。识别程序还没编译，或者是旧版的：请先运行 livesubs setup")
        return 1
    found: dict[str, list[dict]] = {}
    for r in rows:
        try:
            found.setdefault(resolve(r["locale"]).code, []).append(r)
        except ValueError:
            pass            # 普通话不用翻；苹果列表里几个没有中文名的方言也不列
    print("能听的语言（用法：livesubs start --lang 代码）")
    for installed in (True, False):
        print("\n已经能用：" if installed else "\n要先下载语音包（livesubs setup --lang 代码，每种约 350 MB）：")
        for code in LANGS:
            rs = found.get(code, [])
            if not rs or any(r["installed"] for r in rs) != installed:
                continue
            regions = [r["locale"] for r in rs if r["installed"] or not installed]
            # 只写 en 用的是默认地区 en-US；装的是别的地区（en-GB）时，要把地区写全才能用
            use = regions[0] if installed and LANGS[code].locale not in regions else code
            print(f"  {use:<4} {LANGS[code].name}" + (f"（{' '.join(regions)}）" if len(regions) > 1 else "")
                  + ("  *" if all(r["dictation"] for r in rs) else ""))
    print("\n带 * 的用的是系统「听写」那个识别器：原文标点很少，准确率可能差一些。")
    print("realtime 档（--profile realtime）会自动判断语言，不用下载语音包。")
    return 0


def cmd_doctor(args) -> int:
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as e:
        print(f"配置有问题：{e}")
        return 2
    return doctor.run_doctor(cfg, gpt=args.gpt, realtime=args.realtime)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="livesubs", description="把电脑正在放的外语声音变成「原文 + 中文」双行字幕（默认听日语）")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("start", help="开字幕（后台运行）")
    s.add_argument("--profile", help="档位：local（本地小模型，默认；写 lite 也一样）/ local7b（本地 7B，好一点但卡，要先 ./install.sh --with-7b）/ gpt / realtime（实时同传，按分钟收费）")
    s.add_argument("--lang", metavar="代码", help="听什么语言：en / ko / fr …，默认日语（livesubs langs 看全部；想一直这样：配置里 [asr] locale）")
    s.add_argument("--no-draft", action="store_true", help="不出半句中文")
    s.add_argument("--zh-only", action="store_true", help="字幕条只显示中文，不显示原文（想一直这样：配置里 [overlay] show_ja = false）")
    s.add_argument("--record", action="store_true", help="把字幕存成 .jsonl 和 .srt")
    s.add_argument("--foreground", action="store_true", help="不进后台，Ctrl-C 停")
    s.add_argument("--file", help="离线模式：读一个音频/视频文件，出双语 .srt")
    s.add_argument("--fast", action="store_true", help="只和 --file 一起用：尽快跑完，不开字幕窗")
    s.add_argument("--no-overlay", action="store_true", help="不开字幕窗")
    s.add_argument("--out", help="--file 模式的结果放哪个目录")
    s.add_argument("--tag", help="--file 模式：结果文件名后面加个标记")
    s.add_argument("--reset-position", action="store_true", help="字幕窗回默认位置")
    s.add_argument("--debug", action="store_true", help="日志里写字幕内容")
    s.add_argument("--quiet", action="store_true", help="--file 模式不在终端打日志")
    s.add_argument("--snapshot", metavar="PNG", help="调试：启动一会儿后把字幕窗的内容存成图片")
    s.add_argument("--snapshot-after", type=float, default=20, help="--snapshot 等多少秒再存")
    s.add_argument("--set", action="append", metavar="段.项=值", help="临时改一个配置项，如 vad.merge_gap_ms=400")
    s.set_defaults(fn=cmd_start)
    s = sub.add_parser("stop", help="关字幕")
    s.set_defaults(fn=cmd_stop)
    s = sub.add_parser("status", help="看运行状态")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("setup", help="一次性准备（可重复运行）")
    s.add_argument("--lang", metavar="代码", help="下载哪种语言的语音包，默认是配置里写的那种")
    s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("langs", help="列出能听的语言")
    s.set_defaults(fn=cmd_langs)
    s = sub.add_parser("doctor", help="自检")
    s.add_argument("--gpt", action="store_true", help="真调一次 GPT 试试")
    s.add_argument("--realtime", action="store_true", help="试连一次实时同传（只握手，不发声音，不花钱）")
    s.set_defaults(fn=cmd_doctor)
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 0
    try:
        return args.fn(args)
    except procs.LockBusy:
        print("另一条 livesubs start / stop 命令还没跑完，等它结束再试。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
