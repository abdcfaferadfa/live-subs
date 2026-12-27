"""运行时文件都要放在仓库里的 data/ 下；测试用的是临时目录，不碰真的 data/。"""
import os
import subprocess
import sys
from pathlib import Path

from livesubs import config, paths

ROOT = Path(__file__).resolve().parent.parent


def test_tests_do_not_touch_real_data():
    assert paths.DATA == Path(os.environ["LIVESUBS_DATA_OVERRIDE"])
    assert ROOT not in paths.DATA.parents and paths.DATA != ROOT / "data"


def test_everything_lives_under_data():
    for p in (paths.CONFIG_FILE, paths.OPENAI_ENV, paths.STATE_DIR, paths.LOG_DIR, paths.RECORDS_DIR,
              paths.DEFAULT_RUNS_DIR, paths.PID_FILE, paths.STATE_FILE, paths.POS_FILE, paths.RT_USAGE_FILE,
              paths.SELFTEST_WAV):
        assert paths.DATA in p.parents, p


def test_default_data_dir_is_inside_repo():
    # 不带测试开关时：data/ 就在仓库文件夹里，不在用户主目录的系统文件夹里
    env = {k: v for k, v in os.environ.items() if k != "LIVESUBS_DATA_OVERRIDE"}
    out = subprocess.run([sys.executable, "-c", "from livesubs import paths; print(paths.DATA)"],
                         cwd=str(ROOT), env=env, capture_output=True, text=True, check=True).stdout.strip()
    assert Path(out) == ROOT / "data"


def test_record_dir_default_and_custom():
    assert config.DEFAULTS["record_dir"] == "data/records"
    assert paths.record_dir(config.DEFAULTS["record_dir"]) == paths.RECORDS_DIR
    assert paths.record_dir("my/subs") == paths.ROOT / "my/subs"            # 相对路径从仓库文件夹算起
    assert paths.record_dir("/tmp/x") == Path("/tmp/x")                     # 用户自己写的绝对路径照用
    assert paths.record_dir("~/subs") == Path.home() / "subs"


def test_no_system_dirs_in_code():
    bad = ("Application Support", "Library/Logs", ".config/livesubs", "Path.home()", "NSTemporaryDirectory",
           "UserDefaults")
    files = list((ROOT / "livesubs").glob("**/*.py")) + list((ROOT / "swift").glob("**/*.swift")) + \
        [ROOT / "install.sh", ROOT / "build.sh", ROOT / "bin" / "livesubs"]
    for f in files:
        text = f.read_text(encoding="utf-8")
        for word in bad:
            assert word not in text, f"{f} 里出现了 {word}"
