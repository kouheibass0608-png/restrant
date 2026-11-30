#!/usr/bin/env python3
"""TableCheck の店舗ごとの予約ページの作りを調べる (読み取り専用)。

ロブション/ロオジエの予約ページ (旧UI: /shops/{slug}/reserve) が使う
available/timetable は、新しい予約アプリ (booking-cdn.tablecheck.com の React アプリ、
URLは /{locale}/{slug}/reserve/...) に移行した店舗では {"status": "disabled"} を返す。

新しい予約アプリは https://production-booking.tablecheck.com/v2 の
    POST /booking/availability_v5/dates  (日付範囲の空き枠)
    POST /booking/availability_v5/grid   (指定日時まわりの空き枠)
    POST /booking/calendar               (月カレンダーの休業日/満席日)
で空き状況を取得している (予約ページが閲覧時に呼ぶものと同じ。予約・カート作成はしない)。
このスクリプトは、それらの応答と、予約アプリのJSにあるAPI定義を表示する。

使い方:
    python scripts/probe_tablecheck_shop.py <shop_slug> [YYYY-MM-DD]
"""

from __future__ import annotations

import datetime as dt
import gzip
import html as html_lib
import http.cookiejar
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
BOOKING_API = "https://production-booking.tablecheck.com/v2"
BOOKING_JS = "https://booking-cdn.tablecheck.com/production/static/booking/js/"

_opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
)
_last_request = 0.0


def request(
    url: str,
    *,
    body: dict | None = None,
    accept: str = "application/json",
    headers: dict | None = None,
) -> tuple[int, str, str]:
    """(HTTPステータス, 本文, 最終URL) を返す。body があれば JSON で POST する。"""
    global _last_request
    wait = WAIT_SECONDS - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.monotonic()

    h = {
        "User-Agent": UA,
        "Accept": accept,
        "Accept-Language": "ja,en;q=0.8",
        "Accept-Encoding": "gzip",
    }
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data else "GET")
    try:
        with _opener.open(req, timeout=30) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
            return resp.status, raw.decode("utf-8", errors="replace"), resp.geturl()
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            if e.headers.get("Content-Encoding") == "gzip":
                raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            text = "<unreadable>"
        return e.code, text, url
    except Exception as e:
        return -1, f"<{type(e).__name__}: {e}>", url


def squash(text: str, limit: int = 1500) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit] + " …(truncated)"


def find_json_values(text: str, key: str) -> list:
    """埋め込みJSONから "key": の値 (配列/オブジェクト) を取り出す。"""
    out = []
    decoder = json.JSONDecoder()
    for source in (text, html_lib.unescape(text)):
        for m in re.finditer(rf'"{re.escape(key)}"\s*:\s*(?=[\[{{])', source):
            try:
                value, _ = decoder.raw_decode(source, m.end())
            except json.JSONDecodeError:
                continue
            out.append(value)
        if out:
            break
    return out


def ja_name(item: dict) -> str:
    for t in item.get("name_translations") or []:
        if isinstance(t, dict) and t.get("locale") == "ja" and t.get("translation"):
            return str(t["translation"])
    return str(item.get("name") or item.get("name_ja") or "")


def slot_dicts(value: object) -> list[dict]:
    """応答の中から {"t": 日時, "a": 空き} 形式の枠を再帰的に集める。"""
    found: list[dict] = []
    if isinstance(value, dict):
        if "t" in value and "a" in value:
            found.append(value)
        for v in value.values():
            found.extend(slot_dicts(v))
    elif isinstance(value, list):
        for v in value:
            found.extend(slot_dicts(v))
    return found


def show_api(label: str, url: str, body: dict | None, status: int, text: str) -> object:
    print(f"\n--- {label} ---\n{'POST' if body is not None else 'GET'} {url}")
    if body is not None:
        print(f"body: {json.dumps(body, ensure_ascii=False)}")
    print(f"HTTP {status}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        print(squash(text, 800))
        return None
    slots = slot_dicts(data)
    if slots:
        print(f"枠 {len(slots)}件 (t=日時 a=空き sc=カテゴリ exp=体験):")
        for s in slots[:60]:
            print(f"  {json.dumps(s, ensure_ascii=False)}")
    print(f"応答 (先頭): {squash(json.dumps(data, ensure_ascii=False), 2500)}")
    return data


def print_api_definitions(js: str, wanted: str) -> None:
    """予約アプリのAPIクライアント定義 name:e({},"POST","/path",(function(e){...})) を表示する。"""
    defs = list(re.finditer(r'(\w+):\w+\(\{[^{}]{0,80}\},"(GET|POST|PUT|PATCH|DELETE)","([^"]+)"', js))
    print(f"\nAPIクライアントの定義 {len(defs)}件 (うち {wanted!r} に一致するものを表示)")
    for m in defs:
        if re.search(wanted, m.group(1) + " " + m.group(3)):
            print(f"\n  ▼ {m.group(1)}: {m.group(2)} {m.group(3)}")
            print(f"    {squash(js[m.start():m.end() + 900], 1000)}")


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    slug = sys.argv[1]
    today = dt.datetime.now(JST).date()
    target = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else (today + dt.timedelta(days=14)).isoformat()
    target_d = dt.date.fromisoformat(target)

    # ------------------------------------------------------------------ 予約ページ
    page_url = f"https://www.tablecheck.com/ja/shops/{slug}/reserve"
    st, page, final_url = request(page_url, accept="text/html")
    print(f"=== 予約ページ === HTTP {st} ({len(page)} bytes)\nGET {page_url}\n最終URL: {final_url}")
    print(f"新しい予約アプリ: {'booking-cdn.tablecheck.com' in page}")

    print("\n=== 店舗設定 (HTML埋め込み) ===")
    for key in (
        "show_timetable",
        "show_availability",
        "calendar_availability_mode",
        "input_service_category",
        "min_num_people",
        "max_num_people",
        "time_interval",
        "time_zone",
    ):
        m = re.search(rf'"{key}":\s*("[^"]*"|[^,}}\]]+)', page)
        print(f"  {key}: {m.group(1) if m else '(なし)'}")

    # ------------------------------------------------------------------ 空き状況API
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Booking-Page-Version": "v2",
        "Origin": "https://www.tablecheck.com",
        "Referer": f"https://www.tablecheck.com/ja/{slug}/reserve/landing",
    }
    pax = {"pax_adult": 2, "pax_senior": 0, "pax_child": 0, "pax_baby": 0}
    start_at = dt.datetime.combine(target_d, dt.time(0, 0), tzinfo=JST).isoformat()
    common = {
        "shop_id": slug,
        "start_at": start_at,
        **pax,
        "voucher_ids": [],
        "orders": [],
        "use_experience_page": False,
    }

    print("\n=== 店舗設定API (booking_pages) ===")
    url = f"{BOOKING_API}/booking/booking_pages?shop_slug={slug}&locale=ja"
    st_bp, text, _ = request(url, headers=headers)
    print(f"GET {url}\nHTTP {st_bp}")
    categories: list[tuple[str, str]] = []
    try:
        settings = json.loads(text)
    except json.JSONDecodeError:
        settings = None
        print(squash(text, 600))
    if isinstance(settings, dict):
        print(f"トップレベルのキー: {list(settings)[:30]}")
        for k, v in settings.items():
            if isinstance(v, dict):
                print(f"  {k}: {list(v)[:80]}")
        for key in ("service_categories", "booking_services"):
            for value in find_json_values(text, key):
                if not isinstance(value, list):
                    continue
                print(f"\n  [{key}] {len(value)}件")
                for item in value:
                    if not isinstance(item, dict):
                        continue
                    brief = {
                        k: item[k]
                        for k in item
                        if not k.endswith("_translations") and k not in ("cancel_fee_rules", "enquetes")
                    }
                    print(f"    {item.get('id')} {ja_name(item)!r}: {squash(json.dumps(brief, ensure_ascii=False), 700)}")
                    if key == "service_categories" and item.get("id"):
                        pair = (str(item["id"]), ja_name(item))
                        if pair not in categories:
                            categories.append(pair)
    print(f"\nサービスカテゴリ: {categories or '(なし)'}")

    print(f"\n=== 予約アプリの空き状況API ({target}・2名) ===")
    url = f"{BOOKING_API}/booking/availability_v5/dates"
    body = {**common, "service_category_ids": [], "start_date": target, "end_date": target}
    show_api("dates (カテゴリ指定なし)", url, body, *request(url, body=body, headers=headers)[:2])
    for cid, name in categories[:4]:
        body = {**common, "service_category_ids": [cid], "start_date": target, "end_date": target}
        show_api(f"dates (カテゴリ {name})", url, body, *request(url, body=body, headers=headers)[:2])
    near_start = today + dt.timedelta(days=2)
    near_end = today + dt.timedelta(days=8)
    near_common = {
        **common,
        "start_at": dt.datetime.combine(near_start, dt.time(0, 0), tzinfo=JST).isoformat(),
        "start_date": near_start.isoformat(),
        "end_date": near_end.isoformat(),
    }
    body = {**near_common, "service_category_ids": [c for c, _ in categories[:4]]}
    show_api(f"dates 参考: {near_start}〜{near_end} (全カテゴリ)", url, body, *request(url, body=body, headers=headers)[:2])

    url = f"{BOOKING_API}/booking/availability_v5/grid"
    for hhmm in ("12:00", "18:00"):
        h, mi = map(int, hhmm.split(":"))
        at = dt.datetime.combine(target_d, dt.time(h, mi), tzinfo=JST).isoformat()
        body = {**common, "start_at": at, "service_category_ids": [c for c, _ in categories[:4]]}
        show_api(f"grid {hhmm} (全カテゴリ)", url, body, *request(url, body=body, headers=headers)[:2])

    # meals_v2: 指定日の時間枠 (t=UTC日時, a=空き, rr=リクエスト予約可)。
    # a が本当の空き状況か (人数・日付で変わるか) を確かめるため、条件を変えて比べる。
    url = f"{BOOKING_API}/booking/meals_v2"
    checks = [(target, 2), (target, 8), (target, 1)]
    for delta in (-1, 1):
        checks.append(((target_d + dt.timedelta(days=delta)).isoformat(), 2))
    checks.append(((today + dt.timedelta(days=120)).isoformat(), 2))
    for date_s, n in checks:
        body = {
            "shop_id": slug,
            "date": date_s,
            "bookable_menu_item_ids": [],
            "bookable_menu_list_ids": [],
            "voucher_ids": [],
            "menu_item_ids": [],
            "pax_adult": n,
            "pax_senior": 0,
            "pax_child": 0,
            "pax_baby": 0,
        }
        show_api(f"meals_v2 {date_s} {n}名", url, body, *request(url, body=body, headers=headers)[:2])

    # availability_v5 が「満席だから空」なのか「この店では使われていないから空」なのかを、
    # 空きがありそうな先の日付・広い期間で確かめる。chain (系列店の空き) も試す。
    far = today + dt.timedelta(days=45)
    url = f"{BOOKING_API}/booking/availability_v5/dates"
    body = {
        **common,
        "start_at": dt.datetime.combine(today + dt.timedelta(days=2), dt.time(0, 0), tzinfo=JST).isoformat(),
        "service_category_ids": [],
        "start_date": (today + dt.timedelta(days=2)).isoformat(),
        "end_date": (today + dt.timedelta(days=90)).isoformat(),
    }
    show_api("dates 参考: 90日間", url, body, *request(url, body=body, headers=headers)[:2])
    for d_s in (target_d, far):
        at = dt.datetime.combine(d_s, dt.time(18, 0), tzinfo=JST).isoformat()
        url = f"{BOOKING_API}/booking/availability_v5/grid"
        body = {**common, "start_at": at, "service_category_ids": []}
        show_api(f"grid {at}", url, body, *request(url, body=body, headers=headers)[:2])
        url = f"{BOOKING_API}/booking/availability_v5/chain"
        body = {"shop_id": slug, "start_at": at, **pax, "use_experience_page": False, "voucher_ids": []}
        show_api(f"chain {at}", url, body, *request(url, body=body, headers=headers)[:2])

    # 空きがある日の応答形式と、12月の他の日も満席なのかを確認する
    url = f"{BOOKING_API}/booking/availability_v5/dates"
    jan = far.replace(day=10)
    body = {
        **common,
        "start_at": dt.datetime.combine(jan, dt.time(0, 0), tzinfo=JST).isoformat(),
        "service_category_ids": [],
        "start_date": jan.isoformat(),
        "end_date": (jan + dt.timedelta(days=10)).isoformat(),
    }
    show_api(f"dates 参考: {jan}から10日間", url, body, *request(url, body=body, headers=headers)[:2])
    url = f"{BOOKING_API}/booking/availability_v5/grid"
    for d_s, hhmm in (
        (today + dt.timedelta(days=8), "18:00"),
        (today + dt.timedelta(days=15), "18:00"),
        (far, "12:00"),
        (far, "21:00"),
    ):
        h, mi = map(int, hhmm.split(":"))
        at = dt.datetime.combine(d_s, dt.time(h, mi), tzinfo=JST).isoformat()
        body = {**common, "start_at": at, "service_category_ids": []}
        show_api(f"grid {at}", url, body, *request(url, body=body, headers=headers)[:2])

    url = f"{BOOKING_API}/booking/menu_items"
    body = {
        "shop_id": slug,
        "start_date": target,
        "start_at": dt.datetime.combine(target_d, dt.time(18, 0), tzinfo=JST).isoformat(),
        "use_experience_page": False,
        "menu_item_ids": [],
        "menu_list_ids": [],
    }
    show_api(f"menu_items {target}", url, body, *request(url, body=body, headers=headers)[:2])

    # availability_v5 は start_at の書式 (UTC・ミリ秒付き) で結果が変わるか
    at_utc = dt.datetime.combine(target_d, dt.time(18, 0), tzinfo=JST).astimezone(dt.timezone.utc)
    at_s = at_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    url = f"{BOOKING_API}/booking/availability_v5/grid"
    body = {**common, "start_at": at_s, "service_category_ids": []}
    show_api(f"grid {at_s}", url, body, *request(url, body=body, headers=headers)[:2])
    url = f"{BOOKING_API}/booking/availability_v5/dates"
    body = {**common, "start_at": at_s, "service_category_ids": [], "start_date": target, "end_date": target}
    show_api(f"dates {at_s}", url, body, *request(url, body=body, headers=headers)[:2])

    url = f"{BOOKING_API}/booking/calendar"
    month_start = target_d.replace(day=1)
    month_end = (month_start + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    body = {
        "shop_id": slug,
        "start_date": month_start.isoformat(),
        "end_date": month_end.isoformat(),
        "bookable_menu_list_ids": [],
        "bookable_menu_item_ids": [],
        "voucher_ids": [],
        "menu_item_ids": [],
        **pax,
    }
    data = show_api("calendar (月の休業日/満席日)", url, body, *request(url, body=body, headers=headers)[:2])
    if isinstance(data, dict):
        cal = data.get("calendar") or (data.get("data") or {}).get("calendar") or {}
        if isinstance(cal, dict):
            print(f"  {target}: {cal.get(target)}")

    # ------------------------------------------------------------------ 参考: API定義
    srcs = re.findall(r'<script[^>]+src="([^"]+)"', page)
    client = next((s for s in srcs if s.startswith(BOOKING_JS + "client.")), None)
    if client:
        st_js, js, _ = request(client, accept="*/*")
        print(f"\n=== {client.rsplit('/', 1)[-1]} -> HTTP {st_js} ({len(js)} bytes) ===")
        if st_js == 200:
            print_api_definitions(js, r"(?i)availability_v5/(dates|grid)|booking_pages|meals|closest_open")
            # 予約ページURLのクエリ (人数・日時の事前入力) の扱い
            for pat in (r'"num_people"', r'"start_time"', r'"start_date"', r'"pax_adult"'):
                m_ctx = list(re.finditer(pat, js))[:4]
                print(f"\n--- 文脈: {pat} ({len(list(re.finditer(pat, js)))}件) ---")
                for m in m_ctx:
                    print(f"  …{squash(js[max(0, m.start() - 300):m.end() + 300], 700)}…")

    print("\nprobe done")


if __name__ == "__main__":
    main()
