import logging
import threading
import time
from types import SimpleNamespace

from livesubs.engine import ASR_READY_SECS, Engine


def _engine(ready, rc, age):
    ev = threading.Event()
    if ready:
        ev.set()
    e = SimpleNamespace(asr=SimpleNamespace(ready=ev, proc=SimpleNamespace(poll=lambda: rc)),
                        child_started={"asrd": time.monotonic() - age}, log=logging.getLogger("t"), restarts=0)
    e.restart_asr = lambda: setattr(e, "restarts", e.restarts + 1)
    return e


def test_file_is_read_only_when_recognizer_is_ready():
    late = ASR_READY_SECS + 1
    for ready, rc, age, ok, restarts in ((True, None, 1, True, 0), (True, None, late, True, 0), (False, None, 1, False, 0),
                                         (False, None, late, False, 1), (True, -9, 1, False, 0), (False, -9, late, False, 0)):
        e = _engine(ready, rc, age)
        assert Engine._asr_ready(e) is ok and e.restarts == restarts, (ready, rc, age)
    assert Engine._asr_ready(SimpleNamespace(asr=None))
