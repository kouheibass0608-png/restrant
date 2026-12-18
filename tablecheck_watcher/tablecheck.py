"""www.tablecheck.com の予約ウィジェットが使う内部APIのクライアント。

予約ページ (https://www.tablecheck.com/{locale}/shops/{slug}/reserve) の
タイムテーブル表示が呼んでいる
    GET /{locale}/shops/{slug}/available/timetable
を利用する。パラメータは Rails の form 形式で reservation[...] にネストする。
1回のリクエストで queried_date から約1週間分のスロットが返る。

レスポンス例:
    {
      "queried_date": "2026-08-12",
      "data": {
        "slots": {
          "2026-08-12": {
            "1786519800": {"available": false, "seconds": 59400, "meal": "dinner", ...},
            ...
          },
          ...
        }
      }
    }

■ 新しい予約アプリの店舗 (config の api.mode = "booking")
新しい予約アプリ (https://www.tablecheck.com/{locale}/{slug}/reserve) に移行した店舗では
上記の available/timetable が {"status": "disabled"} を返す (例: ブレストンコート ユカワタン)。
その場合は、予約アプリが空席表示に使う
    POST https://production-booking.tablecheck.com/v2/booking/availability_v5/grid
        {"shop_id": slug, "start_at": "2026-12-25T18:00:00+09:00", "pax_adult": 2, ...}
    → {"availability_grid": {"code": "success",
                             "data": [{"t": "2026-12-25T09:00:00Z", "a": true}, ...]}}
を使う。start_at の前後約3時間にある「空いている枠」だけが返り、満席の枠は含まれない
(2026-12 実測)。dry-run の枠一覧には、その日の時間枠の一覧 (meals_v2) を併用する。
どちらも予約ページの閲覧時に呼ばれるもので、予約やカート (仮押さえ) は作らない。
"""

from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from .config import Config

JST = ZoneInfo("Asia/Tokyo")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# fetch_availability 1店舗・1人数あたりのリクエスト数の上限 (暴走防止)。
# 1リクエスト約1週間分のため、20回で「3か月先の月末」までカバーできる。
MAX_REQUESTS_PER_CHECK = 20

# booking 方式で availability_v5/grid を呼ぶ起点時刻 (JST)。
# grid は起点の前後約3時間の空き枠を返すため、12:00 と 18:00 で 9:00〜21:00 をカバーする。
BOOKING_GRID_ANCHORS = ("12:00", "18:00")


class TableCheckError(Exception):
    pass


class TableCheckRateLimitError(TableCheckError):
    pass


def seconds_to_hhmm(seconds: int) -> str:
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"


def parse_timetable_response(data: dict) -> tuple[str, dict[str, list[str]]]:
    """レスポンスを (queried_date, {日付: [空き時刻 "HH:MM", ...]}) に変換する。

    スロットが1件もない日も空リストとして含める (休業日/満席の区別はしない)。
    """
    if not isinstance(data, dict):
        raise TableCheckError(f"想定外のレスポンス形式です: {str(data)[:200]}")
    if "status" in data and "data" not in data:
        # 例: {"status": "disabled"} — パラメータ不備か、オンライン予約停止中
        raise TableCheckError(f"APIがステータス '{data['status']}' を返しました")
    queried = data.get("queried_date")
    slots = (data.get("data") or {}).get("slots")
    if not queried or not isinstance(slots, dict):
        raise TableCheckError(f"想定外のレスポンス形式です: {str(data)[:200]}")

    days: dict[str, list[str]] = {}
    for date, times in slots.items():
        available: list[str] = []
        if isinstance(times, dict):
            for info in times.values():
                if isinstance(info, dict) and info.get("available"):
                    available.append(seconds_to_hhmm(int(info["seconds"])))
        days[str(date)] = sorted(available)
    return str(queried), days


def parse_timetable_grid(data: dict) -> dict[str, dict[str, bool]]:
    """レスポンスを {日付: {"HH:MM": 空きの有無}} に変換する (満席の枠も含む)。

    dry-run の診断用。parse_timetable_response は空き枠しか返さないため、
    「満席」と「そもそもWeb予約の枠が無い日」を区別するのに使う。
    """
    slots = ((data or {}).get("data") or {}).get("slots") or {}
    grid: dict[str, dict[str, bool]] = {}
    for date, times in slots.items():
        row: dict[str, bool] = {}
        if isinstance(times, dict):
            for info in times.values():
                if isinstance(info, dict) and "seconds" in info:
                    hhmm = seconds_to_hhmm(int(info["seconds"]))
                    row[hhmm] = row.get(hhmm, False) or bool(info.get("available"))
        grid[str(date)] = dict(sorted(row.items()))
    return grid


def _booking_slot_time(raw: object) -> dt.datetime:
    """booking API の枠の日時 ("2026-12-25T09:00:00Z" など) を JST に変換する。"""
    try:
        value = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError as e:
        raise TableCheckError(f"枠の日時を解釈できません: {raw!r}") from e
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(JST)


def parse_booking_grid_response(data: dict, date_s: str) -> list[str]:
    """availability_v5/grid の応答から、date_s (JST) の空き時刻 "HH:MM" を返す。"""
    grid = data.get("availability_grid") if isinstance(data, dict) else None
    if not isinstance(grid, dict):
        raise TableCheckError(f"想定外のレスポンス形式です: {str(data)[:200]}")
    if grid.get("code") != "success":
        raise TableCheckError(f"空き状況APIがコード '{grid.get('code')}' を返しました")
    slots = grid.get("data")
    if not isinstance(slots, list):
        raise TableCheckError(f"想定外のレスポンス形式です: {str(data)[:200]}")
    times: set[str] = set()
    for slot in slots:
        if isinstance(slot, dict) and slot.get("a") and slot.get("t"):
            local = _booking_slot_time(slot["t"])
            if local.date().isoformat() == date_s:
                times.add(local.strftime("%H:%M"))
    return sorted(times)


def parse_booking_meals_response(data: dict, date_s: str) -> list[str]:
    """meals_v2 の応答から、date_s (JST) に設定されている時間枠 "HH:MM" を返す。

    meals_v2 の "a" は人数や日付によらず true になる (実際の空きではない) ため、
    空き有無は見ずに「Web予約で選べる時間枠の一覧」としてだけ使う。
    """
    meals = data.get("meals") if isinstance(data, dict) else None
    if not isinstance(meals, dict):
        raise TableCheckError(f"想定外のレスポンス形式です: {str(data)[:200]}")
    times: set[str] = set()
    for slots in meals.values():
        if not isinstance(slots, list):
            continue
        for slot in slots:
            if isinstance(slot, dict) and slot.get("t"):
                local = _booking_slot_time(slot["t"])
                if local.date().isoformat() == date_s:
                    times.add(local.strftime("%H:%M"))
    return sorted(times)


class TableCheckClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._last_post: float | None = None

    def _get_json(self, url: str) -> dict:
        return self._request_json(
            url,
            headers={
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": self.cfg.reserve_page_url,
            },
        )

    def _post_json(self, url: str, body: dict) -> dict:
        """新しい予約アプリと同じ形式で booking API に POST する。"""
        if self.cfg.request_interval > 0 and self._last_post is not None:
            wait = self.cfg.request_interval - (time.monotonic() - self._last_post)
            if wait > 0:
                time.sleep(wait)
        self._last_post = time.monotonic()
        return self._request_json(
            url,
            body=body,
            headers={
                "Accept": "application/json, text/plain, */*",
                "Booking-Page-Version": "v2",
                "Origin": "https://www.tablecheck.com",
                "Referer": f"{self.cfg.reserve_page_url}/landing",
            },
        )

    def _request_json(self, url: str, *, headers: dict, body: dict | None = None) -> dict:
        req_headers = {
            "User-Agent": USER_AGENT,
            "Accept-Language": "ja,en;q=0.8",
            "Accept-Encoding": "gzip",
            **headers,
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            url, data=data, headers=req_headers, method="POST" if data is not None else "GET"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.request_timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                detail = f" (Retry-After: {retry_after}秒)" if retry_after else ""
                raise TableCheckRateLimitError(f"HTTP 429{detail}: {url}") from e
            raise TableCheckError(f"HTTP {e.code}: {url}") from e
        except urllib.error.URLError as e:
            raise TableCheckError(f"接続エラー: {e.reason}") from e
        except OSError as e:
            raise TableCheckError(f"通信エラー: {e}") from e
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise TableCheckError(f"JSONを解析できません: {raw[:200]!r}") from e

    def _timetable_url(self, start_date: str, num_people: int) -> str:
        params = {
            "reservation[start_date]": start_date,
            "reservation[num_people_adult]": num_people,
            "reservation[num_people_child]": 0,
        }
        return (
            f"https://www.tablecheck.com/{self.cfg.locale}/shops/{self.cfg.shop_slug}"
            f"/available/timetable?{urllib.parse.urlencode(params)}"
        )

    def fetch_timetable(
        self, start_date: str, num_people: int
    ) -> tuple[str, dict[str, list[str]]]:
        """start_date からの1週間分の空き状況を取得する。"""
        return parse_timetable_response(self._get_json(self._timetable_url(start_date, num_people)))

    def _booking_pax(self, num_people: int) -> dict:
        return {"pax_adult": num_people, "pax_senior": 0, "pax_child": 0, "pax_baby": 0}

    def fetch_booking_times(self, date_s: str, num_people: int) -> list[str]:
        """booking 方式: date_s (JST) の空き時刻を availability_v5/grid で取得する。"""
        day = dt.date.fromisoformat(date_s)
        times: set[str] = set()
        # 席の種類の選択が必須の店舗は、種類ごとに問い合わせて空き時刻を合わせる
        categories: list[list[str]] = [[c] for c in self.cfg.service_category_ids] or [[]]
        for anchor in BOOKING_GRID_ANCHORS:
            hour, minute = map(int, anchor.split(":"))
            for category_ids in categories:
                body = {
                    "shop_id": self.cfg.shop_slug,
                    "start_at": dt.datetime.combine(
                        day, dt.time(hour, minute), tzinfo=JST
                    ).isoformat(),
                    **self._booking_pax(num_people),
                    "service_category_ids": category_ids,
                    "voucher_ids": [],
                    "orders": [],
                    "use_experience_page": False,
                }
                data = self._post_json(
                    f"{self.cfg.booking_api_base_url}/booking/availability_v5/grid", body
                )
                times.update(parse_booking_grid_response(data, date_s))
        return sorted(times)

    def fetch_booking_meal_times(self, date_s: str, num_people: int) -> list[str]:
        """booking 方式: date_s にWeb予約で選べる時間枠の一覧 (空き有無は問わない)。"""
        body = {
            "shop_id": self.cfg.shop_slug,
            "date": date_s,
            "bookable_menu_item_ids": [],
            "bookable_menu_list_ids": [],
            "voucher_ids": [],
            "menu_item_ids": [],
            **self._booking_pax(num_people),
        }
        data = self._post_json(f"{self.cfg.booking_api_base_url}/booking/meals_v2", body)
        return parse_booking_meals_response(data, date_s)

    def fetch_grid(self, start_date: str, num_people: int) -> dict[str, dict[str, bool]]:
        """start_date からの全枠を、満席の枠も含めて取得する (dry-run の診断用)。

        timetable 方式は1週間分、booking 方式は start_date の1日分を返す。
        """
        if self.cfg.api_mode == "booking":
            open_times = set(self.fetch_booking_times(start_date, num_people))
            all_times = set(self.fetch_booking_meal_times(start_date, num_people)) | open_times
            return {start_date: {t: t in open_times for t in sorted(all_times)}}
        data = self._get_json(self._timetable_url(start_date, num_people))
        parse_timetable_response(data)  # 形式チェック (不正なら TableCheckError)
        return parse_timetable_grid(data)

    def fetch_availability(self, dates: list[str], num_people: int) -> dict[str, list[str]]:
        """指定人数について、対象日付をカバーする範囲の空き状況を取得する。

        週単位のレスポンスを、最終対象日をカバーするまでページングする。
        返り値は {日付: [空き時刻]} (空きのある日のみ)。
        """
        if not dates:
            return {}
        if self.cfg.api_mode == "booking":
            # 1日ずつ問い合わせる (監視日は config で最大 MAX_BOOKING_DATES 日に制限済み)
            found: dict[str, list[str]] = {}
            for date in sorted(dates):
                times = self.fetch_booking_times(date, num_people)
                if times:
                    found[date] = times
            return found
        last = max(dates)
        last_date = dt.date.fromisoformat(last)
        cursor = min(dates)
        result: dict[str, list[str]] = {}

        for i in range(MAX_REQUESTS_PER_CHECK):
            if i > 0 and self.cfg.request_interval > 0:
                time.sleep(self.cfg.request_interval)
            _, window = self.fetch_timetable(cursor, num_people)
            for date, times in window.items():
                if times:
                    result[date] = times

            if window:
                covered_through = max(window)
                if covered_through >= last:
                    break
                next_date = dt.date.fromisoformat(covered_through) + dt.timedelta(days=1)
            else:
                # 休業期間などでは slots 自体が空になることがある。
                # 予約受付期間の終端とは限らないため、次週へ進んで探索を続ける。
                next_date = dt.date.fromisoformat(cursor) + dt.timedelta(days=7)

            cursor_date = dt.date.fromisoformat(cursor)
            if next_date <= cursor_date:
                # APIが要求日より過去のウィンドウを返しても必ず前進させる。
                next_date = cursor_date + dt.timedelta(days=7)
            if next_date > last_date:
                break
            cursor = next_date.isoformat()
        return result
