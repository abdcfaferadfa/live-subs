"""启动前检查：7B 是可选的。没下载时默认档 / gpt / realtime 照常，local7b 给出看得懂的提示。"""
import pytest

from livesubs import config, doctor, procs


@pytest.fixture
def env(tmp_path, monkeypatch):
    """假装工具、语音包、端口都没问题；小模型文件在，7B 文件不在。"""
    monkeypatch.setattr(doctor.shutil, "which", lambda exe: "/usr/bin/" + exe)
    monkeypatch.setattr(doctor, "asr_pack_installed", lambda locale: True)
    monkeypatch.setattr(doctor, "websockets_problem", lambda: None)
    monkeypatch.setattr(procs, "port_in_use", lambda port: False)
    monkeypatch.setattr(procs, "memory_status", lambda: {"free_pct": 60, "swap_used_gb": 0.5})
    monkeypatch.setattr(config, "MODEL_SIZES", {})                  # 假文件不查大小
    small = tmp_path / "Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf"
    small.write_bytes(b"x")
    big = tmp_path / config.MODEL_7B

    def make(profile, **extra):
        user = {"profile": profile, "backend": {"sr": {"launch": {"model": str(small)}},
                                                "hy7": {"launch": {"model": str(big)}}}}
        user.update(extra)
        return config.merge(user)
    make.big = big
    return make


def _about_7b(msgs):
    return [m for m in msgs if "7B" in m]


@pytest.mark.parametrize("profile", ["local", "lite", "gpt", "realtime"])
def test_other_profiles_start_without_7b(env, profile):
    cfg = env(profile)
    assert "hy7" not in doctor.needed_backends(cfg)
    errors, warnings = doctor.preflight(cfg, file_mode=True, no_overlay=True)
    assert _about_7b(errors) == [] and _about_7b(warnings) == []
    assert not any("翻译模型" in e for e in errors)


def test_local7b_without_model_gives_clear_hint(env):
    cfg = env("local7b")
    assert doctor.needed_backends(cfg) == ["hy7", "sr"]
    errors, _ = doctor.preflight(cfg, file_mode=True, no_overlay=True)
    (msg,) = _about_7b(errors)
    for part in ("还没下载", "./install.sh --with-7b", "5.1 GB", "5.7 GB", "16G", "卡", "livesubs start"):
        assert part in msg, part
    assert "配置文件" not in msg            # 是用户自己选的 local7b，不用提配置文件


def test_local7b_no_draft_only_needs_7b(env):
    assert doctor.needed_backends(env("local7b"), draft=False) == ["hy7"]


def test_local7b_with_model_reminds_about_memory(env, monkeypatch):
    env.big.write_bytes(b"x")
    errors, warnings = doctor.preflight(env("local7b"), file_mode=True, no_overlay=True)
    assert _about_7b(errors) == []
    (w,) = warnings
    assert "5.7 GB" in w and "去掉 --profile local7b" in w and "偏紧" not in w
    # 内存已经偏紧时说得更重，带上现在的数字
    monkeypatch.setattr(procs, "memory_status", lambda: {"free_pct": 12, "swap_used_gb": 9.5})
    _, warnings = doctor.preflight(env("local7b"), file_mode=True, no_overlay=True)
    assert "偏紧" in warnings[0] and "12%" in warnings[0] and "9.5 GB" in warnings[0]
    # 默认档不提醒
    assert doctor.preflight(env("local"), file_mode=True, no_overlay=True)[1] == []


def test_old_config_pointing_default_profile_at_7b(env):
    # 旧版配置把默认档指到 7B、而 7B 文件不在：提示里要说是配置文件让它用 7B 的
    cfg = env("local", profiles={"local": {"final": "hy7", "draft": "sr"}})
    errors, _ = doctor.preflight(cfg, file_mode=True, no_overlay=True)
    (msg,) = _about_7b(errors)
    assert "配置文件" in msg and "[profiles.local]" in msg and "./install.sh --with-7b" in msg


def test_incomplete_7b_points_at_with_7b(env, monkeypatch):
    env.big.write_bytes(b"half")
    monkeypatch.setattr(config, "MODEL_SIZES", {config.MODEL_7B: 5_145_531_232})
    msg = doctor.model_check(env("local7b"), "hy7")
    assert "不完整" in msg and "./install.sh --with-7b" in msg


def _asrd_returns(monkeypatch, code, stdout=""):
    from types import SimpleNamespace
    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=code, stdout=stdout))


def test_missing_pack_message_tells_the_right_command(monkeypatch):
    cfg = config.merge({"asr": {"locale": "ko"}})
    _asrd_returns(monkeypatch, 3)
    msg = doctor.asr_pack_problem(cfg)
    assert "韩语语音包没装" in msg and "livesubs setup --lang ko" in msg
    _asrd_returns(monkeypatch, 4)
    assert "听不了韩语" in doctor.asr_pack_problem(cfg)
    _asrd_returns(monkeypatch, 3)
    assert "livesubs setup（" in doctor.asr_pack_problem(config.merge({}))          # 默认语言不用带 --lang
    assert "--lang en-GB" in doctor.asr_pack_problem(config.merge({"asr": {"locale": "en-GB"}}))


def test_list_locales_with_old_asrd(monkeypatch):
    _asrd_returns(monkeypatch, 1, '{"t":"error"}')
    assert doctor.list_locales() is None
    _asrd_returns(monkeypatch, 0, "not json")
    assert doctor.list_locales() is None
    _asrd_returns(monkeypatch, 0, '{"locales":[{"locale":"en-US","installed":true,"dictation":false}]}')
    assert doctor.list_locales()[0]["locale"] == "en-US"


def test_realtime_starts_without_the_speech_pack(monkeypatch, tmp_path):
    """realtime 用不到语音包，只有断线退回时才要：只提醒，不拦着。"""
    (tmp_path / "asrd").touch()                 # 没编译过也能测
    monkeypatch.setattr(doctor.paths, "BIN", tmp_path)
    monkeypatch.setattr(doctor, "asr_pack_installed", lambda locale: False)
    _asrd_returns(monkeypatch, 3)
    for profile, blocked in (("realtime", False), ("local", True)):
        errors, warnings = doctor.preflight(config.merge({"profile": profile, "asr": {"locale": "ko"}}))[:2]
        assert any("韩语语音包没装" in e for e in errors) == blocked
        assert any("韩语语音包没装" in w for w in warnings) != blocked
