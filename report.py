#!/usr/bin/env python3
"""Claude Code のローカルログ（~/.claude/projects/**/*.jsonl）を集計し、1 枚の HTML に出力する。

標準ライブラリだけで動く。ログを読むだけで、どこにも送信しない。
    python3 report.py --days 30 --out report.html
"""
import argparse
import html
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

HOME = str(Path.home())
TOKEN_KINDS = ["input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"]

# Bash で打たれたが専用ツールで代替できるコマンド。パイプの先頭コマンドだけを見る（`… | grep` は正当な絞り込みなので数えない）。
BASH_ALT = [
    ("Write", re.compile(r"^(echo|printf|cat)\b[^|]*?(?<![0-9&])>{1,2}\s*(?!/dev/null|&)\S")),
    ("Edit", re.compile(r"^(sed\s+(-\w*\s+)*-i|perl\s+-\w*i|awk\s+-i\s+inplace)\b")),
    ("Read", re.compile(r"^(cat|head|tail|less|more)\b")),
    ("Grep", re.compile(r"^(grep|egrep|rg|ag)\b")),
    ("Glob", re.compile(r"^(find|ls|fd)\b")),
]

# 修正・やり直し・意図ズレを示す表現。
ERROR_RE = re.compile(
    r"違う|ちがう|そうじゃな|そうではな|やめて|止めて|戻して|元に戻|取り消|やり直|なおして|直して|修正して"
    r"|間違|まちが|じゃなくて|ではなくて|勝手に|余計な|不要な|いらない|消して"
    r"|\b(no|wrong|revert|undo|stop|don't|instead)\b",
    re.I,
)

# 人の指示ではない、システムが差し込んだ user メッセージ。
NOT_HUMAN_PREFIX = ("<", "This session is being continued", "Stop hook feedback", "Caveat:", "[Request interrupted")

PATH_RE = re.compile(r"https?://\S+|[~/][\w./\-]+")
IDLE_GAP = timedelta(minutes=30)  # これより長い間隔は離席とみなし、稼働時間に数えない

STOPWORDS = set("the and for this that with from you are have not but ください してほしい ほしい こと もの ため".split())


def mask(text, limit=80):
    """公開前提なので、ホームのパスや秘密っぽい値を伏せ、短く切る。"""
    text = text.replace(HOME, "~")
    text = re.sub(r"/Users/[^/\s]+", "~", text)
    text = re.sub(r"(?i)((?:token|secret|password|passwd|api[_-]?key|auth)[\w-]*\s*[=:]\s*)\S+", r"\1***", text)
    text = re.sub(r"[A-Za-z0-9+/_\-]{32,}", "***", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def project_of(cwd):
    """cwd からプロジェクト名を決める。worktree 配下は worktrees/<repo> の repo 名にまとめる。"""
    # ponytail: パス規約での推定。git root を引けば正確になるが、ログだけで完結させるため割り切る。
    if not cwd:
        return "(不明)"
    parts = Path(cwd).parts
    if "worktrees" in parts and parts.index("worktrees") + 1 < len(parts):
        return parts[parts.index("worktrees") + 1]
    return parts[-1] if cwd != HOME else "~"


def human_text(rec):
    """user レコードが人の指示ならその本文を、そうでなければ None を返す。"""
    if rec.get("isSidechain") or rec.get("isMeta") or rec.get("promptSource") in ("sdk", "system"):
        return None
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(b.get("type") == "tool_result" for b in content if isinstance(b, dict)):
            return None
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    content = content.strip()
    if not content or content.startswith(NOT_HUMAN_PREFIX):
        return None
    return content


def bash_alternatives(command):
    """Bash コマンドのうち専用ツールで代替できるものを (ツール名, 該当部分) で返す（ツールごとに 1 件）。"""
    found = []
    for seg in re.split(r"&&|\|\||;|\n", command):
        head = seg.split("|")[0].strip()
        head = re.sub(r"^(sudo|command|env)\s+", "", head)
        for tool, pat in BASH_ALT:
            if pat.search(head):
                if tool not in [t for t, _ in found]:
                    found.append((tool, head))
                break
    return found


def keywords(text):
    """日本語向けの簡易キーワード抽出。カタカナ・漢字の連続と英単語を拾う（形態素解析の代わり）。"""
    text = PATH_RE.sub(" ", text)
    words = re.findall(r"[ァ-ヴー]{2,}|[一-龥々]{2,}|[A-Za-z][A-Za-z0-9_\-]{2,}", text)
    return [w.lower() for w in words if w.lower() not in STOPWORDS and not w.startswith("-")]


def normalize(text):
    """似た指示を束ねるための正規化。パス・URL・数字・空白を潰して先頭 40 文字を鍵にする。"""
    # ponytail: 先頭一致での近似。言い換えまで拾うなら文字 n-gram の Jaccard に替える。
    t = PATH_RE.sub("<path>", text)
    t = re.sub(r"\d+", "0", t)
    return " ".join(t.split())[:40]


def iter_records(root, start):
    """root 配下の jsonl（サブエージェント含む）から user / assistant レコードを順に返す。"""
    start_ts = start.timestamp()
    for path in sorted(Path(root).expanduser().rglob("*.jsonl")):
        try:
            if path.stat().st_mtime < start_ts:
                continue  # 期間より前に最終更新されたファイルは読まない
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"type":"user"' not in line and '"type":"assistant"' not in line:
                        continue  # 大きいログを速く読むための前段フィルタ
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("type") in ("user", "assistant") and rec.get("timestamp"):
                        rec["_file"] = str(path)
                        yield rec
        except OSError:
            continue


def aggregate(records, start, end, exclude=()):
    """レコード列を集計して dict を返す。start / end はローカル時刻の aware datetime。"""
    sessions = {}  # sessionId -> {start, end, msgs, project}
    daily = defaultdict(lambda: {"sessions": set(), "human": 0, "assistant": 0, **{k: 0 for k in TOKEN_KINDS}})
    hourly = [{"human": 0, "assistant": 0} for _ in range(24)]
    tools = Counter()
    seen_msg, seen_tool = set(), set()
    bash_alt = {}
    runs = defaultdict(list)  # (file) -> tool 名の並び
    humans = []
    projects = defaultdict(lambda: {"human": 0, "assistant": 0, "tools": Counter()})

    for rec in records:
        cwd = rec.get("cwd") or ""
        if any(x in cwd for x in exclude):
            continue
        ts = datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).astimezone()
        if not (start <= ts < end):
            continue
        day = ts.strftime("%Y-%m-%d")
        proj = project_of(cwd)
        sid = rec.get("sessionId")
        sidechain = rec.get("isSidechain")
        msg = rec.get("message") or {}

        if rec["type"] == "assistant":
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") not in seen_tool:
                    seen_tool.add(b.get("id"))
                    _count_tool(b, rec, proj, tools, projects, bash_alt, runs)
            # 1 メッセージが content ブロックごとに複数行に分かれ、同じ usage を持って記録される
            mid = msg.get("id") or rec.get("uuid")
            if mid in seen_msg:
                continue
            seen_msg.add(mid)
            usage = msg.get("usage") or {}
            for k in TOKEN_KINDS:
                daily[day][k] += usage.get(k) or 0
            if sidechain:
                continue
            kind = "assistant"
        else:
            text = human_text(rec)
            if text is None:
                continue
            humans.append({"text": text, "day": day, "project": proj})
            kind = "human"

        daily[day][kind] += 1
        daily[day]["sessions"].add(sid)
        hourly[ts.hour][kind] += 1
        projects[proj][kind] += 1
        sessions.setdefault(sid, {"times": [], "project": proj})["times"].append(ts)

    # 同じツールの連続使用（3 回以上の連続をひとかたまりとして数える）
    streaks = defaultdict(lambda: {"runs": 0, "max": 0})
    for seq in runs.values():
        i = 0
        while i < len(seq):
            j = i
            while j < len(seq) and seq[j] == seq[i]:
                j += 1
            if j - i >= 3:
                streaks[seq[i]]["runs"] += 1
                streaks[seq[i]]["max"] = max(streaks[seq[i]]["max"], j - i)
            i = j

    for s in sessions.values():
        t = sorted(s.pop("times"))
        s.update(start=t[0], end=t[-1], msgs=len(t))
        s["active"] = sum((b - a for a, b in zip(t, t[1:]) if b - a < IDLE_GAP), timedelta())

    repeated = Counter(normalize(h["text"]) for h in humans)
    kw = Counter(w for h in humans for w in set(keywords(h["text"])))
    errors = [dict(h, hit=m.group(0)) for h in humans if (m := ERROR_RE.search(h["text"]))]

    days = []
    d = start
    while d < end:
        days.append(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)

    return {
        "start": start, "end": end, "days": days,
        "totals": {
            "sessions": len(sessions),
            "human": sum(v["human"] for v in daily.values()),
            "assistant": sum(v["assistant"] for v in daily.values()),
            "tools": sum(tools.values()),
            "projects": len(projects),
            **{k: sum(v[k] for v in daily.values()) for k in TOKEN_KINDS},
        },
        "daily": {k: {**v, "sessions": len(v["sessions"])} for k, v in daily.items()},
        "hourly": hourly,
        "tools": tools,
        "bash_alt": dict(bash_alt),
        "streaks": dict(streaks),
        "repeated": [(k, n) for k, n in repeated.most_common(15) if n >= 2],
        "keywords": kw.most_common(40),
        "errors": errors,
        "human_count": len(humans),
        "projects": dict(projects),
        "long_sessions": sorted(sessions.values(), key=lambda s: s["active"], reverse=True)[:10],
    }


def _count_tool(block, rec, proj, tools, projects, bash_alt, runs):
    name = block.get("name") or "?"
    tools[name] += 1
    projects[proj]["tools"][name] += 1
    runs[rec["_file"] if "_file" in rec else rec.get("sessionId")].append(name)
    if name == "Bash":
        cmd = str((block.get("input") or {}).get("command") or "")
        for alt, seg in bash_alternatives(cmd):
            bash_alt.setdefault(alt, []).append(seg)
