#!/usr/bin/env python3
"""TableCheck の店舗ごとの予約ページの作りを調べる (読み取り専用・GETのみ)。

タイムテーブルAPI (available/timetable) が {"status": "disabled"} を返す店舗
(例: ブレストンコート ユカワタン) について、予約ページが代わりに
どのAPI・パラメータで空き枠を取得しているかを特定するための調査用。

使い方:
    python scripts/probe_tablecheck_shop.py <shop_slug> [YYYY-MM-DD]
"""

from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
WAIT_SECONDS = 1.0  # リクエスト間の待機 (サーバーへの配慮)
MAX_PRINT = 1500

_last_request = 0.0


def fetch(url: str, accept: str = "application/json", xhr: bool = True) -> tuple[int, str, str]:
    """(HTTPステータス, 本文, 最終URL) を返す。"""
    global _last_request
    wait = WAIT_SECONDS - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.monotonic()

    headers = {
        "User-Agent": UA,
        "Accept": accept,
        "Accept-Language": "ja,en;q=0.8",
        "Accept-Encoding": "gzip",
    }
    if xhr:
        headers["X-Requested-With"] = "XMLHttpRequest"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
            return resp.status, raw.decode("utf-8", errors="replace"), resp.geturl()
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            if e.headers.get("Content-Encoding") == "gzip":
                raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
            body = raw.decode("utf-8", errors="replace")
        except Exception:
            body = "<unreadable>"
        return e.code, body, url
    except Exception as e:
        return -1, f"<{type(e).__name__}: {e}>", url


def squash(text: str, limit: int = MAX_PRINT) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit] + " …(truncated)"


def show(label: str, url: str, status: int, body: str) -> None:
    print(f"\n--- {label} ---\nGET {url}\nHTTP {status}")
    body = body.strip()
    if body[:1] in "{[":
        try:
            pretty = json.dumps(json.loads(body), ensure_ascii=False)
            print(squash(pretty))
            return
        except json.JSONDecodeError:
            pass
    print(squash(body, 600))


def context_dump(label: str, text: str, pattern: str, width: int = 250, limit: int = 8) -> None:
    print(f"\n--- 文脈: {label} ---")
    hits = 0
    for m in re.finditer(pattern, text):
        start, end = max(0, m.start() - width), min(len(text), m.end() + width)
        print(f"  [{hits}] …{squash(text[start:end], width * 2 + 200)}…")
        hits += 1
        if hits >= limit:
            print("  (上限に達したので省略)")
            break
    if not hits:
        print("  (なし)")


def clean(html_text: str) -> str:
    return squash(re.sub(r"<[^>]+>", "", html_text), 80)


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    slug = sys.argv[1]
    today = dt.datetime.now(JST).date()
    target = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else (today + dt.timedelta(days=14)).isoformat()
    near = (today + dt.timedelta(days=7)).isoformat()
    base = f"https://www.tablecheck.com/ja/shops/{slug}"

    # ------------------------------------------------------------------ 予約ページ
    page_url = f"{base}/reserve"
    st, html, final_url = fetch(page_url, accept="text/html", xhr=False)
    print(f"=== 予約ページ === HTTP {st} ({len(html)} bytes)\nGET {page_url}\n最終URL: {final_url}")
    title = re.search(r"<title>(.*?)</title>", html, re.S)
    print(f"title: {clean(title.group(1)) if title else '(なし)'}")

    for m in re.finditer(r"<form[^>]*>", html):
        print(f"form: {squash(m.group(0), 400)}")

    print("\n=== reservation[...] のフォーム項目 ===")
    for name in sorted(set(re.findall(r'name="(reservation\[[^"]+)"', html))):
        print(f"  {name}")

    selects: dict[str, list[tuple[str, str]]] = {}
    print("\n=== セレクトボックスの選択肢 ===")
    for m in re.finditer(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', html, re.S):
        opts = re.findall(r'<option[^>]*value="([^"]*)"[^>]*>(.*?)</option>', m.group(2), re.S)
        selects[m.group(1)] = [(v, clean(t)) for v, t in opts]
        print(f"  {m.group(1)}: {selects[m.group(1)][:40]}")

    print("\n=== 気になる data-* 属性 ===")
    seen = set()
    for m in re.finditer(
        r'data-[a-z0-9_-]*(?:timetable|course|menu|service|categor|avail|disable|online|time|date)'
        r'[a-z0-9_-]*="[^"]{0,300}"',
        html,
        re.I,
    ):
        if m.group(0) not in seen:
            seen.add(m.group(0))
            print(f"  {squash(m.group(0), 300)}")
            if len(seen) >= 40:
                break

    print("\n=== インラインscript (キーワードを含むもの) ===")
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
    for i, s in enumerate(inline):
        if re.search(r"timetable|course|menu|service_categor|avail|disabled|setting|shop", s, re.I):
            print(f"  inline[{i}] ({len(s)} bytes): {squash(s, 2500)}")

    context_dump("HTML: timetable", html, r"(?i)timetable")
    context_dump("HTML: course", html, r"(?i)course", limit=6)
    context_dump("HTML: menu_item", html, r"menu_item", limit=6)
    context_dump("HTML: service_categor", html, r"service_categor", limit=6)
    context_dump("HTML: 電話/受付/クリスマス", html, r"お電話|電話|受付|クリスマス|Christmas", limit=10)

    # ------------------------------------------------------------------ JSバンドル
    print("\n=== script src ===")
    srcs = re.findall(r'<script[^>]+src="([^"]+)"', html)
    for s in srcs:
        print(f"  {s}")
    endpoints: set[str] = set()
    for src in srcs:
        if src.startswith("//"):
            src = "https:" + src
        elif src.startswith("/"):
            src = "https://www.tablecheck.com" + src
        if "tablecheck" not in src or not re.search(r"\.js(\?|$)", src):
            continue
        st_js, js, _ = fetch(src, accept="*/*", xhr=False)
        print(f"\n=== bundle {src} -> HTTP {st_js} ({len(js)} bytes) ===")
        if st_js != 200:
            continue
        found = set(re.findall(r"available/[a-z_]+", js))
        endpoints |= found
        print(f"  available/* の文字列: {sorted(found)}")
        if found or "timetable" in js:
            context_dump("available/timetable", js, r"available/timetable", width=700, limit=3)
            context_dump("'disabled'", js, r"['\"]disabled['\"]", width=350, limit=6)
            context_dump("'/available'", js, r"['\"`]/available['\"`]", width=500, limit=3)
            for ep in sorted(found - {"available/timetable"})[:6]:
                context_dump(ep, js, re.escape(ep), width=450, limit=2)

    # ------------------------------------------------------------------ API候補
    def q(params: dict) -> str:
        return urllib.parse.urlencode(params, doseq=True)

    def tt(date_s: str, **extra: object) -> str:
        params = {
            "reservation[start_date]": date_s,
            "reservation[num_people_adult]": 2,
            "reservation[num_people_child]": 0,
        }
        params.update(extra)
        return f"{base}/available/timetable?{q(params)}"

    print("\n=== タイムテーブルAPI (ロブションで使っていた形式) ===")
    for d in (target, near):
        url = tt(d)
        show(f"timetable {d}", url, *fetch(url)[:2])

    # 予約ページのセレクト項目 (人数・日時以外) を付けると有効になるかを試す
    tries = 0
    for name, opts in selects.items():
        if not name.startswith("reservation[") or re.search(r"num_people|start_|date", name):
            continue
        for value, label in [(v, t) for v, t in opts if v][:3]:
            url = tt(target, **{name: value})
            show(f"timetable + {name}={value} ({label})", url, *fetch(url)[:2])
            tries += 1
            if tries >= 9:
                break
        if tries >= 9:
            break

    print(f"\n=== 時刻指定の空き確認 (/available) {target} ===")
    d = dt.date.fromisoformat(target)
    for hhmm in ("11:30", "12:00", "17:30", "18:00", "18:30", "19:00"):
        h, m = map(int, hhmm.split(":"))
        epoch = int(dt.datetime.combine(d, dt.time(h, m), tzinfo=JST).timestamp())
        url = f"{base}/available?{q({'start_at_epoch': epoch, 'num_people_adult': 2})}"
        show(f"/available {target} {hhmm}", url, *fetch(url)[:2])
    epoch = int(dt.datetime.combine(d, dt.time(18, 0), tzinfo=JST).timestamp())
    url = f"{base}/available?{q({'reservation[start_at_epoch]': epoch, 'reservation[num_people_adult]': 2, 'reservation[num_people_child]': 0})}"
    show(f"/available reservation[...] 形式 {target} 18:00", url, *fetch(url)[:2])

    print("\n=== バンドルで見つかった available/* を日付+人数で試す ===")
    for ep in sorted(endpoints - {"available/timetable"})[:8]:
        url = f"{base}/{ep}?" + q(
            {
                "reservation[start_date]": target,
                "reservation[num_people_adult]": 2,
                "reservation[num_people_child]": 0,
            }
        )
        show(ep, url, *fetch(url)[:2])

    print("\nprobe done")


if __name__ == "__main__":
    main()
