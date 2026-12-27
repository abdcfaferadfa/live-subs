"""各种文件放哪。"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
MODELS = ROOT / "models"
VAD_ONNX = Path(__file__).resolve().parent / "data" / "silero_vad.onnx"

HOME = Path(os.environ.get("LIVESUBS_HOME_OVERRIDE") or Path.home())
CONFIG_DIR = HOME / ".config" / "livesubs"
CONFIG_FILE = CONFIG_DIR / "config.toml"
OPENAI_ENV = CONFIG_DIR / "openai.env"
STATE_DIR = HOME / "Library" / "Application Support" / "livesubs"
LOG_DIR = HOME / "Library" / "Logs" / "livesubs"
PID_FILE = STATE_DIR / "engine.pid"
STATE_FILE = STATE_DIR / "state.json"
POS_FILE = STATE_DIR / "overlay-pos.json"
RT_USAGE_FILE = STATE_DIR / "realtime-usage.json"     # realtime 档每天用了多少秒
SELFTEST_WAV = STATE_DIR / "selftest.wav"
DEFAULT_RUNS_DIR = HOME / "workspace" / "outputs" / "live-subs-2026-12" / "tmp" / "runs"


def ensure_dirs():
    for d in (CONFIG_DIR, STATE_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)
