import pytest

from livesubs import config


def test_defaults():
    cfg = config.merge({})
    assert cfg["profile"] == "local" and cfg["draft"] is True and cfg["record"] is False
    assert cfg["vad"]["merge_gap_ms"] == 400 and cfg["asr"]["mode"] == "dual"
    assert cfg["profiles"]["local"] == {"final": "sr", "draft": "sr"}
    assert cfg["profiles"]["gpt"] == {"final": "openai", "draft": "sr", "fallback": "sr"}
    assert set(cfg["profiles"]) == {"local", "local7b", "gpt", "realtime"}
    assert set(cfg["backend"]) == {"sr", "hy7", "openai"}
    assert cfg["backend"]["sr"]["launch"]["port"] == 8092
    assert cfg["backend"]["sr"]["params"]["repeat_penalty"] == 1.0


def test_override():
    cfg = config.merge({"profile": "gpt", "vad": {"start_threshold": 0.6}, "overlay": {"zh_font_size": 32}})
    assert cfg["profile"] == "gpt" and cfg["vad"]["start_threshold"] == 0.6
    assert cfg["vad"]["pause_ms"] == 400 and cfg["overlay"]["zh_font_size"] == 32
    assert config.DEFAULTS["profile"] == "local"                     # 默认值没被改


def test_lite_is_alias_of_default(tmp_path):
    # 配置文件里写 lite、命令行给 --profile lite，都当成默认档
    assert config.merge({"profile": "lite"})["profile"] == "local"
    p = tmp_path / "config.toml"
    p.write_text('profile = "gpt"\n', encoding="utf-8")
    cfg = config.load(p, {"profile": "lite"})
    assert cfg["profile"] == "local" and cfg["profiles"]["local"] == {"final": "sr", "draft": "sr"}
    # 自己定义了叫 lite 的档位：用自己的
    cfg = config.merge({"profile": "lite", "profiles": {"lite": {"final": "openai"}}})
    assert cfg["profile"] == "lite"


def test_unknown_keys_rejected():
    for bad in ({"nope": 1}, {"vad": {"nope": 1}}, {"backend": {"sr": {"nope": 1}}},
                {"profiles": {"x": {"nope": "sr"}}}, {"backend": {"sr": {"launch": {"nope": 1}}}}):
        with pytest.raises(config.ConfigError, match="不认识"):
            config.merge(bad)


def test_wrong_type_rejected():
    for bad in ({"draft": "yes"}, {"vad": {"pause_ms": "400"}}, {"overlay": {"show_ja": 1}},
                {"backend": {"sr": {"base_url": 5}}}):
        with pytest.raises(config.ConfigError, match="类型不对"):
            config.merge(bad)


def test_bad_values_rejected():
    with pytest.raises(config.ConfigError):
        config.merge({"profile": "nothere"})
    with pytest.raises(config.ConfigError):
        config.merge({"asr": {"mode": "triple"}})
    with pytest.raises(config.ConfigError):
        config.merge({"vad": {"hard_flush_secs": 5}})
    with pytest.raises(config.ConfigError):
        config.merge({"profiles": {"mine": {"final": "ghost"}}})


def test_custom_backend_and_profile():
    cfg = config.merge({
        "profile": "mine",
        "backend": {"gemma": {"base_url": "http://127.0.0.1:9000/v1", "prompt_style": "generic"}},
        "profiles": {"mine": {"final": "gemma", "draft": "sr", "fallback": "sr"}}})
    assert cfg["profiles"]["mine"]["final"] == "gemma"


def test_load_file_and_cli_overrides(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('profile = "gpt"\n[vad]\npause_ms = 500\n', encoding="utf-8")
    cfg = config.load(p, {"profile": "local", "draft": False, "record": None})
    assert cfg["profile"] == "local" and cfg["draft"] is False and cfg["vad"]["pause_ms"] == 500
    p.write_text("profile = \n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="格式有错"):
        config.load(p)


def test_write_default_roundtrip(tmp_path):
    p = tmp_path / "c" / "config.toml"
    assert config.write_default(p) is True
    assert config.write_default(p) is False
    assert config.load(p) == config.merge({})


def test_shift_ports():
    cfg = config.merge({})
    config.shift_ports(cfg, 10)
    assert cfg["backend"]["sr"]["launch"]["port"] == 8102
    assert cfg["backend"]["sr"]["base_url"] == "http://127.0.0.1:8102/v1"
    assert cfg["backend"]["openai"]["base_url"] == "https://api.openai.com/v1"


def test_launch_and_params_merge_one_level_deep():
    cfg = config.merge({"backend": {"sr": {"launch": {"port": 9000}, "params": {"max_tokens": 80}}}})
    launch = cfg["backend"]["sr"]["launch"]
    assert launch["port"] == 9000 and launch["ctx"] == 2048 and launch["model"].endswith(".gguf")
    assert cfg["backend"]["sr"]["params"]["max_tokens"] == 80 and cfg["backend"]["sr"]["params"]["top_k"] == 1
    with pytest.raises(config.ConfigError, match="launch"):
        config.merge({"backend": {"mine": {"base_url": "http://127.0.0.1:9/v1", "launch": {"port": 9}}}})


def test_vad_ranges_checked():
    for bad in ({"start_threshold": 1.5}, {"end_threshold": 0.0}, {"start_threshold": 0.3, "end_threshold": 0.4},
                {"pause_ms": 0}, {"merge_gap_ms": -1}):
        with pytest.raises(config.ConfigError):
            config.merge({"vad": bad})


def test_realtime_url_must_be_tls_unless_loopback():
    import pytest as _pytest
    for bad in ("ws://localhost.example.invalid/x", "ws://api.openai.com/x", "http://x", "wss://user:pw@host/x"):
        with _pytest.raises(config.ConfigError):
            config.merge({"realtime": {"url": bad}})
    config.merge({"realtime": {"url": "ws://127.0.0.1:1234/x"}})
    assert config.merge({})["realtime"]["max_sessions_per_minute"] == 6
    with _pytest.raises(config.ConfigError):
        config.merge({"realtime": {"max_sessions_per_minute": 0}})
    with _pytest.raises(config.ConfigError):
        config.merge({"realtime": {"max_minutes_per_day": float("nan")}})


def test_local7b_profile():
    # 可选的 7B 档：定稿用 7B，半句用小模型；别的档位都碰不到 7B
    cfg = config.merge({"profile": "local7b"})
    assert cfg["profiles"]["local7b"] == {"final": "hy7", "draft": "sr"}
    hy7 = cfg["backend"]["hy7"]
    assert hy7["prompt_style"] == "hymt" and hy7["base_url"] == "http://127.0.0.1:8091/v1"
    assert hy7["launch"] == {"model": "models/Hy-MT3-7B-Q4_K_M.gguf", "port": 8091, "ctx": 4096}
    assert config.uses_7b(cfg) and config.profile_backends(cfg) == ["hy7", "sr"]
    for prof in ("local", "gpt", "realtime", "lite"):
        other = config.merge({"profile": prof})
        assert not config.uses_7b(other), prof
        assert "hy7" not in config.profile_backends(other)
    assert config.DEFAULTS["profile"] == "local"                      # 7B 不是默认
    assert config.merge({})["profiles"]["gpt"]["fallback"] == "sr"    # gpt 档的回退还是小模型


def test_model_tables_and_install_script_agree():
    from pathlib import Path
    assert config.MODEL_7B in config.OPTIONAL_MODELS
    assert "Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf" not in config.OPTIONAL_MODELS
    sh = (Path(__file__).resolve().parent.parent / "install.sh").read_text(encoding="utf-8")
    for name in config.MODEL_SIZES:
        assert f"fetch {name} {config.MODEL_SIZES[name]}" in sh
        assert config.MODEL_SHA256[name] in sh and config.MODEL_URLS[name] in sh
    assert "--with-7b" in sh


def test_old_config_with_hy7_is_accepted():
    # 以前这里会报「配置文件还是旧版的」；7B 恢复成可选档以后，旧配置里写 hy7 是合法的
    old = {"backend": {"hy7": {"base_url": "http://127.0.0.1:8091/v1", "prompt_style": "hymt"}},
           "profiles": {"local": {"final": "hy7", "draft": "sr"}, "gpt": {"fallback": "hy7"}}}
    cfg = config.merge(old)
    assert cfg["profiles"]["local"]["final"] == "hy7" and config.uses_7b(cfg)
    assert cfg["profiles"]["gpt"] == {"final": "openai", "draft": "sr", "fallback": "hy7"}


def test_zh_only_flag_turns_off_japanese_line():
    from types import SimpleNamespace
    from livesubs import cli
    assert cli._section_overrides(SimpleNamespace(set=None, zh_only=True)) == {"overlay": {"show_ja": False}}
    assert cli._section_overrides(SimpleNamespace(set=None, zh_only=False)) == {}
    assert cli._section_overrides(SimpleNamespace(set=["overlay.zh_font_size=30"], zh_only=True)) == {
        "overlay": {"zh_font_size": 30, "show_ja": False}}


def test_locale_accepts_short_codes_and_rejects_chinese():
    assert config.merge({"asr": {"locale": "en"}})["asr"]["locale"] == "en-US"
    assert config.lang_of(config.merge({"asr": {"locale": "ko-KR"}})).name == "韩语"
    assert config.lang_of(config.merge({})).is_ja
    for bad, why in (("zh-CN", "已经是中文"), ("klingon", "不认识")):
        with pytest.raises(config.ConfigError, match=why):
            config.merge({"asr": {"locale": bad}})


def test_lang_flag_reaches_the_engine_options():
    from types import SimpleNamespace
    from livesubs import cli
    ns = SimpleNamespace(set=None, zh_only=False, lang="en")
    assert cli._section_overrides(ns) == {"asr": {"locale": "en-US"}}
    ns.lang = "zh"
    with pytest.raises(config.ConfigError, match="--lang"):
        cli._section_overrides(ns)


def test_first_config_remembers_the_language_chosen_at_install(tmp_path):
    p = tmp_path / "c.toml"
    assert config.write_default(p, "en-US")
    assert config.lang_of(config.load(p)).code == "en"
    assert not config.write_default(p, "ko-KR") and config.lang_of(config.load(p)).code == "en"      # 已有的不动
