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
    ("Read", re.compile(r"^(cat|head|tail|less|more)(\s|$)")),
    ("Grep", re.compile(r"^(grep|egrep|rg|ag)(\s|$)")),
    ("Glob", re.compile(r"^(find|ls|fd)(\s|$)")),
]

# 修正・やり直し・意図ズレを示す表現。
ERROR_RE = re.compile(
    r"違う|ちがう|そうじゃな|そうではな|やめて|止めて|戻して|元に戻|取り消|やり直|なおして|直して|修正して"
    r"|間違|まちが|じゃなくて|ではなくて|勝手に|余計な|不要な|いらない|消して"
    r"|\b(wrong|revert|undo)\b",  # no / stop は --no-verify などに当たるので入れない
    re.I,
)

# 人の指示ではない、システムが差し込んだ user メッセージ。
NOT_HUMAN_PREFIX = ("<", "This session is being continued", "Stop hook feedback", "Caveat:", "[Request interrupted")

PATH_RE = re.compile(r"https?://\S+|[~/][\w./\-]+")
IDLE_GAP = timedelta(minutes=30)  # これより長い間隔は離席とみなし、稼働時間に数えない

SECRET_PREFIX = ("sk-", "ghp_", "gho_", "akia", "xox")  # API キー・トークンの接頭辞（小文字で比べる）

STOPWORDS = set("the and for this that with from you are have not but ください してほしい ほしい こと もの ため".split())


def mask(text, limit=80):
    """公開前提なので、ホームのパスや秘密っぽい値を伏せ、短く切る。"""
    text = text.replace(HOME, "~")
    text = re.sub(r"/(?:Users|home)/[^/\s]+", "~", text)
    text = re.sub(r"(?i)((?:token|secret|password|passwd|api[_-]?key|auth)[\w-]*\s*[=:]\s*(?:(?:Bearer|Basic)\s+)?)\S+", r"\1***", text)
    text = re.sub(r"AKIA[0-9A-Z]{16}", "***", text)  # AWS のアクセスキー ID は 20 文字なので下の長さ判定に掛からない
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
    words = [w.lower() for w in words if len(w) < 32 and not w.lower().startswith(SECRET_PREFIX)]  # トークンらしき語は捨てる
    return [w for w in words if w not in STOPWORDS and not w.startswith("-")]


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
    # 定型の依頼文（3 回以上繰り返されたもの）は文面に「直して」等を含んでも意図ズレではないので除く
    errors = [dict(h, hit=m.group(0)) for h in humans
              if repeated[normalize(h["text"])] < 3 and (m := ERROR_RE.search(h["text"]))]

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


# ---- HTML ----

COLORS = ["var(--s1)", "var(--s2)", "var(--s3)", "var(--s4)"]  # 分類色は固定順で使う
TOKEN_LABELS = {"input_tokens": "入力", "output_tokens": "出力",
                "cache_creation_input_tokens": "キャッシュ作成", "cache_read_input_tokens": "キャッシュ読み込み"}
CSS = """
:root{color-scheme:light;--bg:#f6f6f4;--surface:#fff;--text:#191919;--muted:#666;--grid:#e4e4e4;
--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#111;--surface:#191919;--text:#efefef;--muted:#9c9c9c;
--grid:#333;--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05}}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 -apple-system,"Hiragino Sans",sans-serif}
main{max-width:1100px;margin:auto;padding:24px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:32px 0 8px}h3{font-size:14px;margin:16px 0 4px}
.muted{color:var(--muted)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-top:16px}
.card,.panel{background:var(--surface);border-radius:8px;padding:14px 16px}
.card b{display:block;font-size:26px}.panel{margin-top:12px;overflow-x:auto}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px}.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px}
svg{width:100%;height:auto;display:block}svg text{fill:var(--muted);font-size:10px}svg .grid{stroke:var(--grid)}
svg rect:hover{opacity:.75}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--grid);vertical-align:top}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
code{font-size:12px;word-break:break-all}
.bar{height:10px;background:var(--s1);border-radius:0 2px 2px 0}
details summary{cursor:pointer;color:var(--muted);font-size:12px;margin-top:6px}
"""


def esc(x):
    return html.escape(str(x))


def fmt(n):
    return f"{n:,}"


def short(n):
    for unit, d in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= d:
            return f"{n / d:.1f}{unit}"
    return str(round(n))


def legend(series):
    if len(series) < 2:
        return ""
    return '<div class="legend">' + "".join(f'<span><i style="background:{c}"></i>{esc(n)}</span>' for n, c, _ in series) + "</div>"


def table(head, rows, numeric=()):
    th = "".join(f'<th class="{"n" if i in numeric else ""}">{esc(h)}</th>' for i, h in enumerate(head))
    trs = "".join("<tr>" + "".join(f'<td class="{"n" if i in numeric else ""}">{c}</td>' for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f"<table><tr>{th}</tr>{trs}</table>"


def bars(labels, series, tick_every=1):
    """積み上げ棒グラフを素の SVG で描く。series は [(名前, 色, 値のリスト)]。棒ごとに <title> でツールチップを出す。"""
    W, H, L, B, T = 720, 200, 44, 22, 8
    pw, ph = W - L - 4, H - B - T
    top = max([sum(s[2][i] for s in series) for i in range(len(labels))] + [1])
    bw = pw / max(len(labels), 1)
    out = [f'<svg viewBox="0 0 {W} {H}" role="img">']
    for frac in (0, 0.5, 1):
        y = T + ph * (1 - frac)
        out.append(f'<line class="grid" x1="{L}" x2="{W}" y1="{y:.1f}" y2="{y:.1f}"/><text x="{L - 4}" y="{y + 3:.1f}" text-anchor="end">{short(top * frac)}</text>')
    for i, lab in enumerate(labels):
        x, y = L + i * bw + 1, T + ph
        tip = esc(lab) + "&#10;" + "&#10;".join(f"{esc(n)}: {fmt(v[i])}" for n, _, v in series)
        out.append(f"<g><title>{tip}</title>")
        for _, color, vals in series:
            h = ph * vals[i] / top
            if h > 0:
                y -= h
                out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(bw - 2, 1):.1f}" height="{max(h - 1, .5):.1f}" fill="{color}" rx="1.5"/>')
        out.append(f'<rect x="{x:.1f}" y="{T}" width="{bw:.1f}" height="{ph}" fill="transparent"/></g>')  # 当たり判定を棒より広く
        if i % tick_every == 0:
            out.append(f'<text x="{x + bw / 2:.1f}" y="{H - 6}" text-anchor="middle">{esc(lab)}</text>')
    out.append("</svg>")
    return legend(series) + "".join(out)


def chart_with_table(title, labels, series, tick_every=1, note=""):
    rows = [[esc(l)] + [fmt(v[i]) for _, _, v in series] for i, l in enumerate(labels)]
    tbl = table([""] + [n for n, _, _ in series], rows, numeric=range(1, len(series) + 1))
    return (f'<div class="panel"><h3>{esc(title)}</h3>{note}{bars(labels, series, tick_every)}'
            f"<details><summary>表で見る</summary>{tbl}</details></div>")


def hbars(items, total=None):
    """頻度分布を横棒つきの表で出す。"""
    top = max([n for _, n in items] + [1])
    total = total or sum(n for _, n in items) or 1
    rows = [[f"<code>{esc(k)}</code>", fmt(n), f"{n / total:.1%}", f'<div style="width:240px"><div class="bar" style="width:{n / top * 100:.0f}%"></div></div>'] for k, n in items]
    return table(["名前", "回数", "比率", ""], rows, numeric=(1, 2))


def dur(td):
    m = int(td.total_seconds() // 60)
    return f"{m // 60}時間{m % 60:02d}分"


def render(s):
    t, days = s["totals"], s["days"]
    dget = lambda k: [s["daily"].get(d, {}).get(k, 0) for d in days]  # noqa: E731
    dlabels = [d[5:] for d in days]
    every = max(1, len(days) // 15)
    hours = [f"{h}" for h in range(24)]
    parts = [f"<h1>Claude Code 活動レポート</h1><div class='muted'>{s['start']:%Y-%m-%d} 〜 {s['end'] - timedelta(days=1):%Y-%m-%d}（{len(days)} 日間、ローカル時刻）</div>"]

    cards = [("セッション", t["sessions"]), ("人の指示", t["human"]), ("assistant 応答", t["assistant"]),
             ("ツール使用", t["tools"]), ("プロジェクト", t["projects"]),
             ("出力トークン", t["output_tokens"])]
    parts.append('<div class="cards">' + "".join(f'<div class="card"><span class="muted">{esc(k)}</span><b>{fmt(v)}</b></div>' for k, v in cards) + "</div>")

    parts.append("<h2>日別アクティビティ</h2>")
    parts.append(chart_with_table("セッション数", dlabels, [("セッション", COLORS[0], dget("sessions"))], every))
    parts.append(chart_with_table("メッセージ数", dlabels, [("人の指示", COLORS[0], dget("human")), ("assistant 応答", COLORS[1], dget("assistant"))], every))

    parts.append("<h2>時間帯別分布</h2>")
    parts.append(chart_with_table("時刻ごとのメッセージ数", hours, [("人の指示", COLORS[0], [h["human"] for h in s["hourly"]]),
                                                       ("assistant 応答", COLORS[1], [h["assistant"] for h in s["hourly"]])]))

    parts.append("<h2>トークン使用量（サブエージェント含む）</h2>")
    parts.append(table(["種類", "合計"], [[TOKEN_LABELS[k], fmt(t[k])] for k in TOKEN_KINDS], numeric=(1,)))
    # キャッシュ読み込みは桁が大きく入出力が潰れるため、グラフを分ける（二軸にはしない）
    parts.append(chart_with_table("入力・出力", dlabels, [(TOKEN_LABELS[k], COLORS[i], dget(k)) for i, k in enumerate(TOKEN_KINDS[:2])], every))
    parts.append(chart_with_table("キャッシュ作成・読み込み", dlabels, [(TOKEN_LABELS[k], COLORS[i + 2], dget(k)) for i, k in enumerate(TOKEN_KINDS[2:])], every))

    parts.append("<h2>ツール効率</h2>")
    bash_n = s["tools"].get("Bash", 0)
    alt_rows = [[esc(k), fmt(len(v)), "<br>".join(f"<code>{esc(mask(c))}</code>" for c in v[:3])]
                for k, v in sorted(s["bash_alt"].items(), key=lambda kv: -len(kv[1]))]
    parts.append(f'<div class="panel"><h3>専用ツールで代替できる Bash</h3><div class="muted">Bash {fmt(bash_n)} 回のうち。パイプ先頭のコマンドだけを見る（<code>… | grep</code> は数えない）。</div>'
                 + table(["代替ツール", "件数", "例"], alt_rows, numeric=(1,)) + "</div>")
    st_rows = [[f"<code>{esc(k)}</code>", fmt(v["runs"]), fmt(v["max"])] for k, v in sorted(s["streaks"].items(), key=lambda kv: -kv[1]["runs"])[:15]]
    parts.append('<div class="panel"><h3>同じツールの連続使用（3 回以上）</h3>' + table(["ツール", "連続の回数", "最長"], st_rows, numeric=(1, 2)) + "</div>")
    parts.append('<div class="panel"><h3>ツールの頻度分布（上位 20）</h3>' + hbars(s["tools"].most_common(20), t["tools"]) + "</div>")

    parts.append("<h2>指示パターン</h2>")
    rep_rows = [[f"<code>{esc(mask(k, 60))}</code>", fmt(n)] for k, n in s["repeated"]]
    parts.append('<div class="panel"><h3>繰り返された指示</h3><div class="muted">パス・数字を潰した先頭 40 文字が一致するものを束ねる。</div>'
                 + (table(["指示（先頭）", "回数"], rep_rows, numeric=(1,)) if rep_rows else "<p>なし</p>") + "</div>")
    parts.append('<div class="panel"><h3>頻出キーワード</h3><div class="muted">指示ごとに 1 回として数える。</div>'
                 + hbars([(mask(k), n) for k, n in s["keywords"][:30]], s["human_count"]).replace("<th class=\"\">名前", "<th>キーワード") + "</div>")

    parts.append("<h2>エラーパターン（修正・やり直し・意図ズレ）</h2>")
    hits = Counter(e["hit"].lower() for e in s["errors"])
    err_rate = len(s["errors"]) / (s["human_count"] or 1)
    parts.append(f'<div class="panel"><div>該当する指示 <b>{fmt(len(s["errors"]))}</b> 件（人の指示の {err_rate:.1%}）</div>'
                 + hbars(hits.most_common(15), len(s["errors"]))
                 + "<h3>例（新しい順に 10 件）</h3>"
                 + table(["日付", "プロジェクト", "指示"], [[e["day"], esc(e["project"]), esc(mask(e["text"], 70))] for e in s["errors"][-10:][::-1]])
                 + "</div>")

    parts.append("<h2>プロジェクト横断</h2>")
    prows = []
    for name, p in sorted(s["projects"].items(), key=lambda kv: -(kv[1]["human"] + kv[1]["assistant"]))[:20]:
        tn = sum(p["tools"].values())
        top3 = ", ".join(f"{k} {n / tn:.0%}" for k, n in p["tools"].most_common(3)) if tn else ""
        prows.append([esc(name), fmt(p["human"]), fmt(p["assistant"]), fmt(tn),
                      f"{(p['human'] + p['assistant']) / ((t['human'] + t['assistant']) or 1):.1%}", esc(top3)])
    parts.append('<div class="panel"><h3>メッセージ数の上位 20 プロジェクト</h3>'
                 + table(["プロジェクト", "人の指示", "応答", "ツール", "メッセージ比率", "ツール上位 3"], prows, numeric=(1, 2, 3, 4)) + "</div>")

    parts.append("<h2>セッション効率</h2>")
    lrows = [[f"{x['start']:%m-%d %H:%M}", f"{x['end']:%m-%d %H:%M}", dur(x["active"]), dur(x["end"] - x["start"]), fmt(x["msgs"]), esc(x["project"])]
             for x in s["long_sessions"]]
    parts.append('<div class="panel"><h3>長時間セッション TOP10</h3><div class="muted">稼働時間はメッセージ間隔が 30 分未満の区間の合計。期間は再開を含む最初と最後の差。</div>'
                 + table(["開始", "終了", "稼働時間", "期間", "メッセージ", "プロジェクト"], lrows, numeric=(2, 3, 4)) + "</div>")

    body = "\n".join(parts)
    return (f'<!doctype html><html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>Claude Code 活動レポート</title><style>{CSS}</style></head><body><main>{body}"
            f'<p class="muted">生成: {datetime.now():%Y-%m-%d %H:%M}。ローカルのログだけから作成した。</p></main></body></html>')


def main(argv=None):
    ap = argparse.ArgumentParser(description="Claude Code のローカルログを集計し HTML に出力する")
    ap.add_argument("--days", type=int, default=30, help="今日を含む直近何日を集計するか（既定 30）")
    ap.add_argument("--out", default="report.html", help="出力する HTML のパス")
    ap.add_argument("--logs", default="~/.claude/projects", help="ログのディレクトリ")
    ap.add_argument("--exclude", action="append", default=[], help="cwd にこの文字列を含むログを除く（複数指定可）")
    a = ap.parse_args(argv)
    end = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    start = end - timedelta(days=a.days)
    stats = aggregate(iter_records(a.logs, start), start, end, a.exclude)
    Path(a.out).write_text(render(stats), encoding="utf-8")
    print(f"{a.out} に出力した（セッション {stats['totals']['sessions']}、人の指示 {stats['totals']['human']}）")


if __name__ == "__main__":
    main()
