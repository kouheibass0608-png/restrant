"""ユアトリップの空室カレンダーで、ホテルミラコスタのスペチアーレの空きを確認する。

https://urtrip.jp/disney-hotel-miracosta-booking-guide/ のHTMLには、カレンダーの
データがそのまま埋め込まれている (2026-12-29 確認):

    window.TDRRoomDataArray = [[部屋番号, 部屋名, 客室タイプ, ホテル], ...]   空きのある部屋だけ
    const calendarEventsArray = [["2027-02-08", "{\"S\":{\"numIds\":\"132\",
        \"vacancies\":\"1\",\"prices\":\"3600\"}}"], ...]                    満室の日は "{}"

室数の 99 は「空きあり (室数の表示なし)」、料金は100円単位。
1回の確認で読み込むのはこのページ1枚だけ。公式の予約サイトには自動アクセスしない
(規約で禁止されているため)。サイトに拒否されたら、間隔を空けるだけで回避はしない。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

from tablecheck_watcher.config import NtfyConfig
from tablecheck_watcher.notify import NotifyError, send_ntfy

PAGE_URL = "https://urtrip.jp/disney-hotel-miracosta-booking-guide/"
CALENDAR_URL = PAGE_URL + "#calendar"
USER_AGENT = "restrant-vacancy-watcher/1.0"
TARGET_DATE = "2027-02-11"
CATEGORY = "スペチアーレ"
JST = dt.timezone(dt.timedelta(hours=9))
FAILURE_THRESHOLD = 4  # 連続でこの回数失敗したら1度だけ知らせる (15分間隔で約1時間)
STALE_HOURS = 24  # カレンダーの更新がこれだけ止まったら1度だけ知らせる
EXIT_BACKOFF = 75  # サイトに拒否された (403/429)。呼び出し側で間隔を空ける


class PageError(Exception):
    """ページを読み込めない、または空室データを読み取れない。"""


class RefusedError(PageError):
    """サイトに拒否された (HTTP 403 / 429)。"""


def fetch_page(timeout: float = 60.0) -> str:
    req = urllib.request.Request(PAGE_URL, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        cls = RefusedError if e.code in (403, 429) else PageError
        raise cls(f"HTTP {e.code}") from e
    except OSError as e:  # URLError・タイムアウト・切断
        raise PageError(f"接続できません: {e}") from e


def _js_array(html: str, name: str) -> list:
    m = re.search(rf"\b{re.escape(name)}\s*=\s*(?=\[)", html)
    if not m:
        raise PageError(f"{name} が見つかりません (ページの作りが変わった可能性)")
    try:
        value, _ = json.JSONDecoder().raw_decode(html, m.end())
    except ValueError as e:
        raise PageError(f"{name} を読み取れません: {e}") from e
    return value


def parse_updated_at(html: str) -> str:
    """カレンダーの更新時刻 "2026/12/29 22:10"。"""
    m = re.search(
        r'key="VACANCY_CALENDAR_UPDATE_DATE"\s*-->\s*(\d{4}/\d{1,2}/\d{1,2} \d{1,2}:\d{2})', html
    )
    if not m:
        raise PageError("カレンダーの更新時刻を読み取れません")
    return m.group(1)


def parse_rooms(html: str, date: str, category: str = CATEGORY) -> dict[str, dict]:
    """date に空きのある category の部屋を {部屋番号: {name, count, price}} で返す。

    日付がカレンダーに無い・形式が違う場合は、満室と取り違えないよう PageError にする。
    """
    try:
        names = {int(r[0]): (str(r[1]), str(r[2])) for r in _js_array(html, "TDRRoomDataArray")}
        days = {str(d): raw for d, raw in _js_array(html, "calendarEventsArray")}
        if date not in days:
            raise PageError(f"カレンダーに {date} がありません")
        rooms: dict[str, dict] = {}
        for rank in json.loads(days[date]).values():
            ids, counts, prices = (rank[k].split() for k in ("numIds", "vacancies", "prices"))
            if not len(ids) == len(counts) == len(prices):
                raise PageError("部屋・室数・料金の数が合いません")
            for num, count, price in zip(ids, counts, prices):
                # 名前の無い部屋は種類を判断できないので、見逃さないよう対象に含める
                name, group = names.get(int(num), (f"部屋名を読み取れない部屋 (番号{num})", category))
                if category in group:
                    name = " ".join(unicodedata.normalize("NFKC", name).split())
                    rooms[num] = {"name": name, "count": int(count), "price": int(price) * 100}
        return rooms
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        raise PageError(f"空室データの形式が違います: {e!r}") from e


def room_line(room: dict) -> str:
    count = "空きあり" if room["count"] == 99 else f"{room['count']}室"
    return f"・{room['name']} / {count} / {room['price']:,}円"


def date_label(date: str) -> str:
    d = dt.date.fromisoformat(date)
    return f"{d.month}/{d.day}({'月火水木金土日'[d.weekday()]})"


def is_active(date: str, now: dt.datetime) -> bool:
    """宿泊日の当日までは監視する。"""
    return now.astimezone(JST).date() <= dt.date.fromisoformat(date)


def load_state(path: Path) -> dict | None:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        print(f"{path} が壊れているため、記録なしとして扱います")
        return None
    return state if isinstance(state, dict) else None


def save_state(path: Path, state: dict) -> None:
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )


def run_check(state_path: Path, ntfy: NtfyConfig, *, now: dt.datetime, html: str | None = None) -> int:
    """1回確認し、必要なら通知して状態を保存する。

    通知に失敗したときは状態を保存せずに例外を出すので、次の回で同じ通知を送り直す。
    """
    prev = load_state(state_path)
    state = dict(prev or {"rooms": {}, "failures": 0, "failure_notified": False, "stale_notified": False})
    label = f"ミラコスタ {date_label(TARGET_DATE)}"

    try:
        html = fetch_page() if html is None else html
        updated = parse_updated_at(html)
        rooms = parse_rooms(html, TARGET_DATE)
    except PageError as e:
        # しきい値で止めておく (障害が続く間、回数だけが変わるコミットを増やさないため)
        state["failures"] = min(state["failures"] + 1, FAILURE_THRESHOLD)
        print(f"読み取り失敗 ({state['failures']}回連続): {e}")
        if state["failures"] >= FAILURE_THRESHOLD and not state["failure_notified"]:
            send_ntfy(
                ntfy,
                f"{label} の空室監視が止まっています",
                f"ユアトリップのカレンダーを{state['failures']}回続けて読めませんでした ({e})。\n"
                "この間は空きが出ても通知できません。読めるようになったらお知らせします。",
                click=CALENDAR_URL,
                priority=4,
                tags=["warning"],
            )
            state["failure_notified"] = True
        save_state(state_path, state)
        return EXIT_BACKOFF if isinstance(e, RefusedError) else 1

    print(f"カレンダー更新 {updated} / {TARGET_DATE} の{CATEGORY}: {len(rooms)}件")
    for room in rooms.values():
        print(room_line(room))

    new = {num: room for num, room in rooms.items() if num not in state["rooms"]}
    if new:
        send_ntfy(
            ntfy,
            f"{label} スペチアーレに空き",
            "\n".join(map(room_line, new.values()))
            + f"\nカレンダー更新: {updated}\n"
            "タップでカレンダーが開きます。2/11のアイコンから公式の予約ページへ進めます。",
            click=CALENDAR_URL,
            priority=5,
            tags=["tada"],
        )
        print(f"空室通知を送信: {len(new)}件")
    elif prev is None:
        send_ntfy(
            ntfy,
            f"{label} の空室監視を始めました",
            f"現在、スペチアーレは満室です (カレンダー更新: {updated})。\n空きが載ったら通知します。",
            click=CALENDAR_URL,
            priority=3,
            tags=["eyes"],
        )
        print("監視開始通知を送信")
    elif state["failure_notified"]:
        send_ntfy(
            ntfy,
            f"{label} の空室監視が再開しました",
            f"カレンダーをまた読めるようになりました (更新: {updated})。",
            click=CALENDAR_URL,
            priority=3,
            tags=["eyes"],
        )

    updated_at = dt.datetime.strptime(updated, "%Y/%m/%d %H:%M").replace(tzinfo=JST)
    stale = now - updated_at > dt.timedelta(hours=STALE_HOURS)
    # 変化が無ければ内容が同じになり、コミットは増えない (更新時刻はログにだけ残す)。
    # 先に保存し、下の通知に失敗しても空室通知が重複しないようにする。
    saved = {
        "rooms": rooms,
        "failures": 0,
        "failure_notified": False,
        "stale_notified": stale and state["stale_notified"],
    }
    save_state(state_path, saved)
    if stale and not state["stale_notified"]:
        send_ntfy(
            ntfy,
            f"{label} カレンダーの更新が止まっています",
            f"最後の更新は {updated} です。更新されるまで、新しい空きは分かりません。",
            click=CALENDAR_URL,
            priority=3,
            tags=["warning"],
        )
        save_state(state_path, {**saved, "stale_notified": True})
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["check", "dry-run", "is-active"])
    parser.add_argument("--state", default="state.miracosta.json", type=Path)
    parser.add_argument("--dates", nargs="+", default=[TARGET_DATE], help="dry-run で表示する日付")
    args = parser.parse_args(argv)
    now = dt.datetime.now(JST)

    if args.command == "is-active":
        print("true" if is_active(TARGET_DATE, now) else "false")
        return 0
    try:
        if args.command == "dry-run":
            html = fetch_page()
            print("カレンダー更新", parse_updated_at(html))
            for date in args.dates:
                rooms = parse_rooms(html, date)
                print(f"{date} の{CATEGORY}: {len(rooms)}件")
                for room in rooms.values():
                    print(room_line(room))
            return 0
        ntfy = NtfyConfig(
            topic=os.environ.get("NTFY_TOPIC", ""), token=os.environ.get("NTFY_TOKEN", "")
        )
        return run_check(args.state, ntfy, now=now)
    except (PageError, NotifyError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
