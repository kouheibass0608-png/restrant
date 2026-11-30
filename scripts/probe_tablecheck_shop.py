#!/usr/bin/env python3
"""TableCheck の店舗ごとの予約ページの作りを調べる (読み取り専用・GETのみ)。

ロブション/ロオジエの予約ページ (旧UI: /shops/{slug}/reserve) が使う
available/timetable は、新しい予約アプリ (booking-cdn.tablecheck.com の React アプリ、
URLは /{locale}/{slug}/reserve/...) に移行した店舗では {"status": "disabled"} を返す。
このスクリプトは、予約アプリのJSから空き状況の取得に使うAPIを探すための調査用。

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
BOOKING_JS = "https://booking-cdn.tablecheck.com/production/static/booking/js/"
# 予約アプリのJSから探すキーワード
API_HINT = re.compile(r"(?i)avail|slot|timetable|calendar|search|vacan|time_?table")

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


def squash(text: str, limit: int = 1500) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit] + " …(truncated)"


def show(label: str, url: str, status: int, body: str, limit: int = 1500) -> None:
    print(f"\n--- {label} ---\nGET {url}\nHTTP {status}")
    body = body.strip()
    if body[:1] in "{[":
        try:
            print(squash(json.dumps(json.loads(body), ensure_ascii=False), limit))
            return
        except json.JSONDecodeError:
            pass
    print(squash(body, 600))


def context_dump(label: str, text: str, pattern: str, width: int = 250, limit: int = 8) -> None:
    print(f"\n--- 文脈: {label} ---")
    hits = 0
    last_end = -1
    for m in re.finditer(pattern, text):
        if m.start() < last_end:  # 直前の表示範囲と重なるものは飛ばす
            continue
        start, end = max(0, m.start() - width), min(len(text), m.end() + width)
        last_end = end
        print(f"  [{hits}] …{squash(text[start:end], width * 2 + 200)}…")
        hits += 1
        if hits >= limit:
            print("  (上限に達したので省略)")
            break
    if not hits:
        print("  (なし)")


def analyze_booking_js(name: str, js: str) -> None:
    """予約アプリのJSから、API呼び出しらしき文字列と文脈を表示する。"""
    paths = sorted(
        {
            p
            for p in re.findall(r"[\"'`]((?:https?://[\w.\-]+)?/[\w\-./:${}?=&]*)[\"'`]", js)
            if API_HINT.search(p) or "/api" in p or "/v1" in p or "/v2" in p or "/v3" in p
        }
    )
    print(f"\n[{name}] API らしきパス {len(paths)}件:")
    for p in paths[:150]:
        print(f"  {p}")
    hosts = sorted(set(re.findall(r"https?://[\w.\-]*tablecheck[\w.\-]*", js)))
    print(f"[{name}] tablecheck のホスト: {hosts}")

    # APIクライアントの定義: name:e({},"POST","/booking/...",(function(e){...}))
    defs = list(re.finditer(r'(\w+):\w+\(\{[^{}]{0,80}\},"(GET|POST|PUT|PATCH|DELETE)","([^"]+)"', js))
    print(f"\n[{name}] APIクライアントの定義 {len(defs)}件:")
    for m in defs:
        print(f"  {m.group(1)}: {m.group(2)} {m.group(3)}")
    for m in defs:
        if re.search(r"(?i)availab|calendar|csrf", m.group(3)):
            print(f"\n  ▼ {m.group(1)} {m.group(2)} {m.group(3)}")
            print(f"    {squash(js[m.start():m.end() + 1800], 1900)}")
    context_dump(f"{name}: base URL", js, r"production-booking\.tablecheck\.com/v2", width=700, limit=3)
    context_dump(f"{name}: csrf", js, r"(?i)csrf", width=400, limit=6)
    context_dump(f"{name}: availab", js, r"(?i)availab[a-z_]*[\"'`/?]", width=300, limit=12)
    context_dump(f"{name}: slot", js, r"(?i)[\"'`/][a-z_]*time_?slots?[\"'`/?]", width=300, limit=8)
    context_dump(f"{name}: calendar", js, r"(?i)[\"'`/]calendar[a-z_]*[\"'`/?]", width=300, limit=6)
    context_dump(f"{name}: /api/", js, r"[\"'`][^\"'`]{0,40}/api/", width=250, limit=12)
    context_dump(f"{name}: graphql", js, r"(?i)graphql", width=250, limit=4)


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    slug = sys.argv[1]
    today = dt.datetime.now(JST).date()
    target = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else (today + dt.timedelta(days=14)).isoformat()

    # ------------------------------------------------------------------ 予約ページ
    page_url = f"https://www.tablecheck.com/ja/shops/{slug}/reserve"
    st, html, final_url = fetch(page_url, accept="text/html", xhr=False)
    print(f"=== 予約ページ === HTTP {st} ({len(html)} bytes)\nGET {page_url}\n最終URL: {final_url}")
    is_booking_app = "booking-cdn.tablecheck.com" in html
    print(f"予約アプリ(新UI): {is_booking_app}")

    # 旧UIの timetable (ロブション方式) が使えるか
    params = {
        "reservation[start_date]": target,
        "reservation[num_people_adult]": 2,
        "reservation[num_people_child]": 0,
    }
    url = f"https://www.tablecheck.com/ja/shops/{slug}/available/timetable?{urllib.parse.urlencode(params)}"
    show("旧UIのタイムテーブルAPI", url, *fetch(url)[:2])

    # 店舗設定 (HTMLに埋め込まれたJSON) のうち、予約枠の表示に関わりそうな値
    print("\n=== 店舗設定 (HTML埋め込み) ===")
    for key in (
        "show_timetable",
        "show_availability",
        "calendar_availability_mode",
        "min_num_people",
        "max_num_people",
        "time_interval",
        "max_advance_days",
        "max_advance_booking",
        "min_advance",
        "max_advance",
        "require_menu",
        "input_service_category",
        "show_service_categories",
        "enable_waitlist",
        "waitlist",
    ):
        for m in list(re.finditer(rf'"({re.escape(key)}[a-z_]*)":\s*("[^"]*"|[^,}}\]]+)', html))[:3]:
            print(f"  {m.group(1)}: {m.group(2)}")

    print("\n=== インラインscript の window.* ===")
    for m in re.finditer(r"window\.([A-Za-z_$][\w$]*)\s*=", html):
        print(f"  window.{m.group(1)}")
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
    for i, s in enumerate(inline):
        if "initialI18nStore" in s:
            continue
        print(f"  inline[{i}] ({len(s)} bytes): {squash(s, 3000)}")
    context_dump("HTML: show_timetable 周辺 (店舗設定)", html, r'"show_timetable"', width=1200, limit=1)
    context_dump("HTML: api/host 設定らしき値", html, r'(?i)"[a-z_]*(?:api|host|endpoint)[a-z_]*"\s*:\s*"[^"]+"', width=120, limit=15)

    # ------------------------------------------------------------------ 予約アプリのJS
    srcs = [
        "https:" + s if s.startswith("//") else s
        for s in re.findall(r'<script[^>]+src="([^"]+)"', html)
    ]
    # APIクライアントは client.*.js にまとまっている (ページ別の chunk は画面部品のみ)
    booking_srcs = [s for s in srcs if s.startswith(BOOKING_JS + "client.")]
    print(f"\n=== 予約アプリのscript ({len(booking_srcs)}件) ===")
    loaded: set[str] = set()
    client_js = ""
    for src in booking_srcs:
        st_js, js, _ = fetch(src, accept="*/*", xhr=False)
        loaded.add(src)
        name = src.rsplit("/", 1)[-1]
        print(f"\n=== {name} -> HTTP {st_js} ({len(js)} bytes) ===")
        if st_js != 200:
            continue
        if name.startswith("client."):
            client_js = js
        analyze_booking_js(name, js)

    # client.js の chunk 対応表から、予約・空き状況まわりのページの chunk も読む
    if client_js:
        chunk_map = dict(re.findall(r'"((?:Pages|Components|Features)[\w\-]*)":"([0-9a-f]{6,})"', client_js))
        print(f"\n=== chunk 対応表 ({len(chunk_map)}件) ===")
        print("  " + ", ".join(sorted(chunk_map)))
        wanted = [
            n
            for n in sorted(chunk_map)
            if re.search(r"(?i)reserv|avail|landing|time|date|calendar|search|booking|slot|shop", n)
        ]
        for n in wanted[:12]:
            src = f"{BOOKING_JS}{n}.{chunk_map[n]}.chunk.js"
            if src in loaded:
                continue
            st_js, js, _ = fetch(src, accept="*/*", xhr=False)
            print(f"\n=== {n} -> HTTP {st_js} ({len(js)} bytes) ===")
            if st_js == 200:
                analyze_booking_js(n, js)

    print("\nprobe done")


if __name__ == "__main__":
    main()
