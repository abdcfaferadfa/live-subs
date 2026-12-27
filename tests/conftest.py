import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 测试不许碰真的 data/：在 import livesubs 之前，把数据目录换成一个临时文件夹
_TMP_DATA = tempfile.TemporaryDirectory(prefix="livesubs-test-data-")
os.environ["LIVESUBS_DATA_OVERRIDE"] = _TMP_DATA.name
