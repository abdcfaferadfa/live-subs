""".jsonl / .srt 字幕记录。"""
from __future__ import annotations

import json
from pathlib import Path


def srt_time(secs: float) -> str:
    ms = int(round(max(secs, 0) * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def jsonl_to_srt(rows: list[dict], min_secs: float = 1.2, linger: float = 2.0) -> str:
    """每条两行（日语、中文）。被丢的句子不写。时间是相对开始的时间。"""
    keep = [r for r in rows if not str(r.get("status", "")).startswith("dropped") and (r.get("ja") or r.get("zh"))]
    keep.sort(key=lambda r: (r["t0"], r["id"]))
    out = []
    for i, r in enumerate(keep):
        start = r["t0"]
        end = max(r["t1"] + linger, start + min_secs)
        if i + 1 < len(keep):
            end = min(end, max(keep[i + 1]["t0"], start + 0.3))
        lines = [r["ja"]] if r.get("ja") else []      # realtime 档有「只有中文、没配上日语」的行
        if r.get("zh"):
            lines.append(r["zh"])
        out.append(f"{i + 1}\n{srt_time(start)} --> {srt_time(end)}\n" + "\n".join(lines) + "\n")
    return "\n".join(out)


class Recorder:
    def __init__(self, jsonl_path: Path, srt_path: Path | None = None):
        self.jsonl_path = Path(jsonl_path)
        self.srt_path = Path(srt_path) if srt_path else self.jsonl_path.with_suffix(".srt")
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self.rows: list[dict] = []
        self._f = open(self.jsonl_path, "w", encoding="utf-8")

    def write(self, row: dict):
        self.rows.append(row)
        self._f.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._f.flush()

    def close(self):
        if self._f.closed:
            return
        self._f.close()
        # 边跑边写的顺序是「谁先出结果谁先写」（被丢掉的句子会排到前面去）；收尾时按时间重排一遍
        ordered = sorted(self.rows, key=lambda r: (r.get("t0", 0), r.get("id", 0)))
        if ordered != self.rows:
            self.rows = ordered
            tmp = self.jsonl_path.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ordered), encoding="utf-8")
            tmp.replace(self.jsonl_path)
        self.srt_path.write_text(jsonl_to_srt(self.rows), encoding="utf-8")
