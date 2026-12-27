import json

import pytest

from livesubs.rt_usage import UsageMeter, read_usage, read_usage_checked, summary


def test_accumulates_and_persists(tmp_path):
    f = tmp_path / "u.json"
    m = UsageMeter(f, max_minutes_per_day=10, price_per_minute=0.034, save_every_secs=5, today=lambda: "2026-12-27")
    m.add(3.0)
    assert not f.exists()                          # 还没攒够 5 秒，不写盘
    m.add(3.0)
    assert read_usage(f) == {"2026-12-27": 6.0}
    m.add(1.0)
    m.save()
    assert read_usage(f) == {"2026-12-27": 7.0}
    assert abs(m.minutes_today() - 7 / 60) < 1e-9 and abs(m.cost_today() - 7 / 60 * 0.034) < 1e-9
    # 下次启动接着累计
    m2 = UsageMeter(f, today=lambda: "2026-12-27")
    assert m2.seconds_today() == 7.0 and m2.session_secs == 0


def test_daily_limit(tmp_path):
    m = UsageMeter(tmp_path / "u.json", max_minutes_per_day=1, today=lambda: "2026-12-27")
    m.add(59.0)
    assert not m.over_limit()
    m.add(1.0)
    assert m.over_limit()
    assert not UsageMeter(tmp_path / "x.json", max_minutes_per_day=0).over_limit()      # 0 = 不限


def test_new_day_starts_from_zero(tmp_path):
    day = ["2026-12-27"]
    f = tmp_path / "u.json"
    m = UsageMeter(f, max_minutes_per_day=1, today=lambda: day[0])
    m.add(61.0)
    assert m.over_limit()
    day[0] = "2026-12-28"
    assert m.seconds_today() == 0 and not m.over_limit()
    m.add(2.0)
    m.save()
    assert read_usage(f) == {"2026-12-27": 61.0, "2026-12-28": 2.0}


def test_two_processes_do_not_overwrite_each_other(tmp_path):
    f = tmp_path / "u.json"
    a = UsageMeter(f, today=lambda: "2026-12-27")
    b = UsageMeter(f, today=lambda: "2026-12-27")
    a.add(10.0)
    b.add(20.0)
    a.add(10.0)
    assert read_usage(f) == {"2026-12-27": 40.0}
    assert a.seconds_today() == 40.0


def test_summary_and_broken_file(tmp_path):
    f = tmp_path / "u.json"
    f.write_text(json.dumps({"2026-12-27": 120.0}))
    assert summary(f, 0.034, day="2026-12-27") == {"minutes": 2.0, "usd": 0.068}
    f.write_text("{oops")
    s = summary(f, 0.034, day="2026-12-27")
    assert s["minutes"] == 0.0 and "损坏" in s["broken"] and str(f) in s["broken"]      # 0 不可信，要说出来


@pytest.mark.parametrize("content", ["{oops", "", "[1, 2]", '{"2026-12-27": "abc"}', '{"2026-12-27": -5}',
                                     '{"2026-12-27": true}', '{"2026-12-27": NaN}', '{"2026-12-26": null}'])
def test_broken_file_at_start_counts_as_over_limit(tmp_path, content):
    f = tmp_path / "u.json"
    f.write_text(content)
    assert read_usage_checked(f)[1]
    m = UsageMeter(f, max_minutes_per_day=240, today=lambda: "2026-12-27")
    assert m.over_limit()                                # 不知道用了多少：按已到上限处理，不当成 0
    why = m.limit_reason()
    assert "损坏" in why and str(f) in why and "删掉" in why
    m.add(6.0)
    m.save()
    assert f.read_text() == content                      # 不悄悄把坏文件盖掉 / 清零
    assert m.over_limit()
    # 用户删掉文件 = 重置：下次启动从 0 开始
    f.unlink()
    m2 = UsageMeter(f, max_minutes_per_day=240, today=lambda: "2026-12-27")
    assert not m2.over_limit() and m2.seconds_today() == 0 and m2.broken is None


def test_missing_file_is_zero_not_broken(tmp_path):
    f = tmp_path / "nope.json"
    assert read_usage_checked(f) == ({}, None)
    m = UsageMeter(f, max_minutes_per_day=1, today=lambda: "2026-12-27")
    assert not m.over_limit() and m.broken is None
    assert "上限" in UsageMeter(f, max_minutes_per_day=1, today=lambda: "2026-12-27").limit_reason()


def test_midnight_save_failure_still_reads_new_day_from_file(tmp_path, monkeypatch):
    day = ["2026-12-27"]
    f = tmp_path / "u.json"
    m = UsageMeter(f, max_minutes_per_day=1, save_every_secs=100, today=lambda: day[0])
    m.add(10.0)                                          # 昨天的，还没存盘
    # 别的进程已经在新的一天记了 59 秒
    f.write_text(json.dumps({"2026-12-28": 59.0}))
    day[0] = "2026-12-28"
    monkeypatch.setattr(m, "_save_locked", lambda: None)  # 存盘一直失败（比如抢不到锁）
    assert m.seconds_today() == 59.0                     # 以前这里返回 0
    assert not m.over_limit()
    m.add(2.0)                                           # 换天后我又发了 2 秒：也要算进今天
    assert m.seconds_today() == 61.0 and m.over_limit()
    monkeypatch.undo()                                   # 存盘恢复
    assert m.seconds_today() == 59.0 and read_usage(f)["2026-12-27"] == 12.0     # 没存成的那 12 秒记在昨天名下


def test_midnight_save_failure_with_broken_file_is_over_limit(tmp_path, monkeypatch):
    day = ["2026-12-27"]
    f = tmp_path / "u.json"
    m = UsageMeter(f, max_minutes_per_day=1, save_every_secs=100, today=lambda: day[0])
    m.add(10.0)
    f.write_text("{oops")
    day[0] = "2026-12-28"
    monkeypatch.setattr(m, "_save_locked", lambda: None)
    assert m.over_limit() and "损坏" in m.limit_reason()


def test_broken_file_is_kept_and_todays_count_survives(tmp_path):
    f = tmp_path / "u.json"
    m = UsageMeter(f, save_every_secs=1, today=lambda: "2026-12-27")
    m.add(30.0)
    f.write_text("{oops, 这个文件坏了")
    m.add(5.0)
    assert read_usage(f) == {"2026-12-27": 35.0}            # 今天已经用掉的不会归零
    assert (tmp_path / "u.bad").exists()


def test_other_process_spending_counts_toward_limit(tmp_path):
    f = tmp_path / "u.json"
    a = UsageMeter(f, max_minutes_per_day=1, save_every_secs=1, today=lambda: "2026-12-27")
    b = UsageMeter(f, max_minutes_per_day=1, save_every_secs=1, today=lambda: "2026-12-27")
    b.reread_every = 0
    a.add(61.0)                                   # 另一个进程把今天的额度用完了
    assert b.over_limit()
