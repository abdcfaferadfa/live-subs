"""各种文件放哪。

规矩：运行时写的东西（配置、key、状态、日志、字幕记录）全部放在仓库里的 data/ 下，
不往 ~/Library、~/.config 这些系统目录里写。data/ 整个被 .gitignore 忽略，不会进 git。
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
MODELS = ROOT / "models"
VAD_ONNX = Path(__file__).resolve().parent / "data" / "silero_vad.onnx"

# LIVESUBS_DATA_OVERRIDE 只给测试用：把 data/ 换到别处，测试就不会碰真的数据
DATA = Path(os.environ.get("LIVESUBS_DATA_OVERRIDE") or ROOT / "data")
CONFIG_FILE = DATA / "config.toml"
OPENAI_ENV = DATA / "openai.env"
STATE_DIR = DATA / "state"
LOG_DIR = DATA / "logs"
RECORDS_DIR = DATA / "records"
DEFAULT_RUNS_DIR = DATA / "runs"
PID_FILE = STATE_DIR / "engine.pid"
STATE_FILE = STATE_DIR / "state.json"
POS_FILE = STATE_DIR / "overlay-pos.json"
RT_USAGE_FILE = STATE_DIR / "realtime-usage.json"     # realtime 档每天用了多少秒
SELFTEST_WAV = STATE_DIR / "selftest.wav"


def ensure_dirs():
    for d in (DATA, STATE_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)


def record_dir(p: str) -> Path:
    """配置里 record_dir 写的路径：默认值就是 data/records；~ 开头或绝对路径照用；别的相对路径从仓库文件夹算起。"""
    if p == "data/records":
        return RECORDS_DIR
    path = Path(os.path.expanduser(p))
    return path if path.is_absolute() else ROOT / path
