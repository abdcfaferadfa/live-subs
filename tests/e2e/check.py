"""看一次 --file 运行的结果：字错率（对参考文本）、有没有缺中文、最长的一条。

用法: python tests/e2e/check.py <结果.jsonl> [参考.ref.txt] [对照的识别结果.txt]
需要 jiwer（只是评测用，不是运行依赖）：uv pip install jiwer
"""
import json
import re
import sys
import unicodedata


def norm(s):
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[\s\u3000]", "", s)
    s = "".join(ch for ch in s if unicodedata.category(ch)[0] not in "PSZC" or ch in "ー")
    return s.replace("〜", "").replace("~", "").lower()


def cer(ref, hyp):
    import jiwer
    ref, hyp = norm(ref), norm(hyp)
    if not ref:
        return None
    return jiwer.cer(ref, hyp) if hyp else 1.0


def main():
    rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8")]
    kept = [r for r in rows if not r["status"].startswith("dropped")]
    kept.sort(key=lambda r: (r["t0"], r["id"]))
    res = {
        "rows": len(rows), "kept": len(kept),
        "dropped": [r["status"] for r in rows if r["status"].startswith("dropped")],
        # 留下来的句子里没有中文的（不管是翻译出错、被护栏清空还是积压跳过，都算）
        "no_zh": [r["id"] for r in kept if not r.get("zh")],
        "bad_status": sorted({r["status"] for r in kept if r["status"] not in ("ok", "ok:from_partial")}),
        "status": sorted({r["status"] for r in kept}),
        "max_ja_chars": max((len(r["ja"]) for r in kept), default=0),
        "ends_with_punct_pct": round(100 * sum(r["ja"][-1:] in "。？！?!" for r in kept) / max(len(kept), 1)),
        "avg_secs": round(sum(r["t1"] - r["t0"] for r in kept) / max(len(kept), 1), 2),
    }
    hyp = "".join(r["ja"] for r in kept)
    if len(sys.argv) > 2:
        ref = open(sys.argv[2], encoding="utf-8").read()
        c = cer(ref, hyp)
        res["cer_pct"] = None if c is None else round(c * 100, 1)
        if len(sys.argv) > 3:
            c2 = cer(ref, open(sys.argv[3], encoding="utf-8").read())
            res["baseline_cer_pct"] = None if c2 is None else round(c2 * 100, 1)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
