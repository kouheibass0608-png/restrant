#!/usr/bin/env python3
"""TableCheck の店舗の予約ページがどの方式で空席を出しているかを調べる (読み取り専用)。

ロブション/ロオジエの予約ページ (旧UI: /shops/{slug}/reserve) が使う
available/timetable は、新しい予約アプリ (/{locale}/{slug}/reserve/...) に移行した
店舗では {"status": "disabled"} を返す (例: ブレストンコート ユカワタン, 2026-12)。
新しい予約アプリは https://production-booking.tablecheck.com/v2 の
    POST /booking/availability_v5/grid  … start_at の前後約3時間の「空いている枠」
    POST /booking/meals_v2              … その日にWeb予約で選べる時間枠 (空き有無は無関係)
    POST /booking/calendar              … 月カレンダーの休業日など
で空席を表示している。どれも予約ページの閲覧時に呼ばれるもので、予約やカート (仮押さえ) は作らない。

このスクリプトは上記の応答と、予約アプリのJSにあるAPI定義の一覧を表示する。
監視が「チェックが失敗しています」になったときの原因調査や、新しい店舗の監視前の確認に使う。
(availability_v5/dates も存在するが、ユカワタンでは空きのある日でも常に空を返したため使わない)

使い方:
    python scripts/probe_tablecheck_shop.py <shop_slug> [YYYY-MM-DD] [人数]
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
BOOKING_API = "https://production-booking.tablecheck.com/v2"
BOOKING_JS = "https://booking-cdn.tablecheck.com/production/static/booking/js/"

_last_request = 0.0


def request(
    url: str, *, body: dict | None = None, accept: str = "application/json", headers: dict | None = None
) -> tuple[int, str, str]:
    """(HTTPステータス, 本文, 最終URL) を返す。body があれば JSON で POST する。"""
    global _last_request
    wait = WAIT_SECONDS - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.monotonic()

    h = {"User-Agent": UA, "Accept": accept, "Accept-Language": "ja,en;q=0.8", "Accept-Encoding": "gzip"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data else "GET")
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
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            text = "<unreadable>"
        return e.code, text, url
    except Exception as e:
        return -1, f"<{type(e).__name__}: {e}>", url


def squash(text: str, limit: int = 1200) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit] + " …(truncated)"


def jst_hhmm(raw: str) -> tuple[str, str]:
    """"2026-12-25T09:00:00Z" → ("2026-12-25", "18:00") (JST)。"""
    value = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    local = value.astimezone(JST)
    return local.date().isoformat(), local.strftime("%H:%M")


def post_booking(label: str, path: str, body: dict, slug: str) -> object:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Booking-Page-Version": "v2",
        "Origin": "https://www.tablecheck.com",
        "Referer": f"https://www.tablecheck.com/ja/{slug}/reserve/landing",
    }
    status, text, _ = request(f"{BOOKING_API}{path}", body=body, headers=headers)
    print(f"\n--- {label} ---\nPOST {BOOKING_API}{path}\nbody: {json.dumps(body, ensure_ascii=False)}")
    print(f"HTTP {status}: {squash(text)}")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    slug = sys.argv[1]
    today = dt.datetime.now(JST).date()
    target = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else (today + dt.timedelta(days=14)).isoformat()
    people = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else 2
    target_d = dt.date.fromisoformat(target)
    pax = {"pax_adult": people, "pax_senior": 0, "pax_child": 0, "pax_baby": 0}

    # ------------------------------------------------------------------ 予約ページ
    page_url = f"https://www.tablecheck.com/ja/shops/{slug}/reserve"
    st, page, final_url = request(page_url, accept="text/html")
    print(f"=== 予約ページ === HTTP {st} ({len(page)} bytes)\nGET {page_url}\n最終URL: {final_url}")
    print(f"新しい予約アプリ: {'booking-cdn.tablecheck.com' in page}")

    params = {
        "reservation[start_date]": target,
        "reservation[num_people_adult]": people,
        "reservation[num_people_child]": 0,
    }
    url = f"https://www.tablecheck.com/ja/shops/{slug}/available/timetable?{urllib.parse.urlencode(params)}"
    st, text, _ = request(url, headers={"X-Requested-With": "XMLHttpRequest"})
    print(f"\n=== 旧UIのタイムテーブルAPI (api.mode = \"timetable\") ===\nGET {url}\nHTTP {st}: {squash(text, 300)}")
    try:
        day_slots = ((json.loads(text).get("data") or {}).get("slots") or {}).get(target) or {}
        row = sorted(
            (int(v["seconds"]), bool(v.get("available")), v.get("meal"))
            for v in day_slots.values()
            if isinstance(v, dict) and "seconds" in v
        )
        print(f"  {target}: " + " ".join(f"{sec // 3600:02d}:{sec % 3600 // 60:02d}{'○' if ok else '×'}({meal})" for sec, ok, meal in row))
    except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
        pass

    print("\n=== 店舗設定 (予約ページに埋め込み) ===")
    for key in (
        "show_timetable",
        "show_availability",
        "input_service_category",
        "min_num_people",
        "max_num_people",
        "time_interval",
    ):
        m = re.search(rf'"{key}":\s*("[^"]*"|[^,}}\]]+)', page)
        print(f"  {key}: {m.group(1) if m else '(なし)'}")

    # ------------------------------------------------------------------ 新しい予約アプリのAPI
    print(f"\n=== 新しい予約アプリの空席API (api.mode = \"booking\") {target}・{people}名 ===")
    meals = post_booking(
        "meals_v2 (その日の時間枠)",
        "/booking/meals_v2",
        {
            "shop_id": slug,
            "date": target,
            "bookable_menu_item_ids": [],
            "bookable_menu_list_ids": [],
            "voucher_ids": [],
            "menu_item_ids": [],
            **pax,
        },
        slug,
    )
    all_times: set[str] = set()
    if isinstance(meals, dict) and isinstance(meals.get("meals"), dict):
        for slots in meals["meals"].values():
            for s in slots if isinstance(slots, list) else []:
                if isinstance(s, dict) and s.get("t"):
                    day, hhmm = jst_hhmm(s["t"])
                    if day == target:
                        all_times.add(hhmm)

    open_times: set[str] = set()
    for anchor in ("12:00", "18:00"):
        h, mi = map(int, anchor.split(":"))
        grid = post_booking(
            f"availability_v5/grid ({anchor} の前後)",
            "/booking/availability_v5/grid",
            {
                "shop_id": slug,
                "start_at": dt.datetime.combine(target_d, dt.time(h, mi), tzinfo=JST).isoformat(),
                **pax,
                "service_category_ids": [],
                "voucher_ids": [],
                "orders": [],
                "use_experience_page": False,
            },
            slug,
        )
        data = (grid or {}).get("availability_grid", {}).get("data") if isinstance(grid, dict) else None
        for s in data if isinstance(data, list) else []:
            if isinstance(s, dict) and s.get("a") and s.get("t"):
                day, hhmm = jst_hhmm(s["t"])
                if day == target:
                    open_times.add(hhmm)

    # input_service_category = "required" の店舗は、席の種類 (サービスカテゴリ) を指定しないと
    # grid が空になることがある。booking_pages からカテゴリを取り、カテゴリごとに試す。
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Booking-Page-Version": "v2",
        "Origin": "https://www.tablecheck.com",
        "Referer": f"https://www.tablecheck.com/ja/{slug}/reserve/landing",
    }
    url = f"{BOOKING_API}/booking/booking_pages?shop_slug={slug}&locale=ja"
    st_bp, text_bp, _ = request(url, headers=headers)
    print(f"\n--- booking_pages (店舗設定) ---\nGET {url}\nHTTP {st_bp}")
    categories: list[tuple[str, str]] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                if k == "service_categories" and isinstance(v, list):
                    for item in v:
                        if isinstance(item, dict) and item.get("id"):
                            name = next(
                                (
                                    t.get("translation")
                                    for t in item.get("name_translations") or []
                                    if isinstance(t, dict) and t.get("locale") == "ja"
                                ),
                                item.get("name") or "",
                            )
                            pair = (str(item["id"]), str(name))
                            if pair not in categories:
                                categories.append(pair)
                                brief = {kk: vv for kk, vv in item.items() if not kk.endswith("_translations")}
                                print(f"  カテゴリ {pair[0]} {pair[1]!r}: {squash(json.dumps(brief, ensure_ascii=False), 400)}")
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    try:
        walk(json.loads(text_bp))
    except json.JSONDecodeError:
        print(squash(text_bp, 400))
    if not categories:
        print("  サービスカテゴリなし")

    by_category: dict[str, set[str]] = {}
    for cid, name in categories[:6]:
        found: set[str] = set()
        for anchor in ("12:00", "18:00"):
            h, mi = map(int, anchor.split(":"))
            grid = post_booking(
                f"grid {anchor} カテゴリ {name}",
                "/booking/availability_v5/grid",
                {
                    "shop_id": slug,
                    "start_at": dt.datetime.combine(target_d, dt.time(h, mi), tzinfo=JST).isoformat(),
                    **pax,
                    "service_category_ids": [cid],
                    "voucher_ids": [],
                    "orders": [],
                    "use_experience_page": False,
                },
                slug,
            )
            data = (grid or {}).get("availability_grid", {}).get("data") if isinstance(grid, dict) else None
            for slot in data if isinstance(data, list) else []:
                if isinstance(slot, dict) and slot.get("a") and slot.get("t"):
                    day, hhmm = jst_hhmm(slot["t"])
                    if day == target:
                        found.add(hhmm)
        by_category[name] = found

    month_start = target_d.replace(day=1)
    month_end = (month_start + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    cal = post_booking(
        "calendar (月の休業日など)",
        "/booking/calendar",
        {
            "shop_id": slug,
            "start_date": month_start.isoformat(),
            "end_date": month_end.isoformat(),
            "bookable_menu_list_ids": [],
            "bookable_menu_item_ids": [],
            "voucher_ids": [],
            "menu_item_ids": [],
            **pax,
        },
        slug,
    )
    day_flags = (cal or {}).get("calendar", {}).get(target) if isinstance(cal, dict) else None

    print(f"\n=== まとめ {target}・{people}名 (○=空き ×=満席) ===")
    print(f"  カレンダー: {day_flags}")
    if all_times | open_times:
        print("  カテゴリ指定なし: " + " ".join(f"{t}{'○' if t in open_times else '×'}" for t in sorted(all_times | open_times)))
    else:
        print("  Web予約の時間枠がありません (休業日・受付期間外など)")
    for name, found in by_category.items():
        times = sorted(all_times | found)
        print(f"  カテゴリ {name}: " + " ".join(f"{t}{'○' if t in found else '×'}" for t in times))

    # ------------------------------------------------------------------ 参考: API定義
    srcs = re.findall(r'<script[^>]+src="([^"]+)"', page)
    client = next((s for s in srcs if s.startswith(BOOKING_JS + "client.")), None)
    if client:
        st_js, js, _ = request(client, accept="*/*")
        print(f"\n=== 予約アプリのAPI定義 ({client.rsplit('/', 1)[-1]} HTTP {st_js}) ===")
        for m in re.finditer(r'(\w+):\w+\(\{[^{}]{0,80}\},"(GET|POST|PUT|PATCH|DELETE)","([^"]+)"', js):
            if re.search(r"(?i)availab|meals|calendar|booking_pages|closest_open", m.group(3)):
                print(f"  {m.group(1)}: {m.group(2)} {m.group(3)}")

    print("\nprobe done")


if __name__ == "__main__":
    main()
