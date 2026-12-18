"""config.toml と環境変数から設定を読み込む。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    pass


# 空き状況の取得方式
#   timetable: 旧UIの予約ページ (/shops/{slug}/reserve) の available/timetable
#   booking:   新しい予約アプリ (/{slug}/reserve) の production-booking.tablecheck.com API
API_MODES = ("timetable", "booking")
# booking 方式は1日ごとにリクエストするため、監視日は dates で明示し、この日数までにする
MAX_BOOKING_DATES = 14


@dataclass
class NtfyConfig:
    server: str = "https://ntfy.sh"
    topic: str = ""
    token: str = ""


@dataclass
class Config:
    shop_slug: str = "joelrobuchon"
    shop_name: str = ""
    locale: str = "ja"
    # 監視する人数。複数指定でき、それぞれ別々に空きを確認する。
    party_sizes: list[int] = field(default_factory=lambda: [2])
    days_ahead: int = 60
    # 指定した場合、days_ahead より優先し「Nか月先の月末」まで監視する。
    months_ahead_end: int | None = None
    time_ranges: list[str] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)
    # booking 方式で監視する席の種類 (TableCheck のサービスカテゴリID)。空 = 指定なし。
    # 席の種類の選択が必須の店舗では、指定しないと空き枠が返らない。
    service_category_ids: list[str] = field(default_factory=list)
    failure_warning_threshold: int = 12
    ntfy: NtfyConfig = field(default_factory=NtfyConfig)
    api_base_url: str = "https://production.tablecheck.com/v2"
    api_mode: str = "timetable"
    booking_api_base_url: str = "https://production-booking.tablecheck.com/v2"
    request_timeout: float = 30.0
    request_interval: float = 1.0

    @property
    def reserve_page_url(self) -> str:
        if self.api_mode == "booking":
            return f"https://www.tablecheck.com/{self.locale}/{self.shop_slug}/reserve"
        return f"https://www.tablecheck.com/{self.locale}/shops/{self.shop_slug}/reserve"


def load_config(path: str | Path = "config.toml") -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"設定ファイルが見つかりません: {path}")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"設定ファイルの形式が不正です: {e}") from e

    shop = data.get("shop", {})
    search = data.get("search", {})
    notify = data.get("notify", {})
    ntfy = notify.get("ntfy", {})
    api = data.get("api", {})

    cfg = Config(
        shop_slug=shop.get("slug", "joelrobuchon"),
        shop_name=shop.get("name", ""),
        locale=shop.get("locale", "ja"),
        party_sizes=_parse_party_sizes(search.get("num_people", [2])),
        days_ahead=int(search.get("days_ahead", 60)),
        months_ahead_end=_parse_optional_nonnegative_int(
            search.get("months_ahead_end"), "months_ahead_end"
        ),
        time_ranges=list(search.get("time_ranges", [])),
        dates=[str(d) for d in search.get("dates", [])],
        service_category_ids=[str(c) for c in search.get("service_category_ids", [])],
        failure_warning_threshold=int(notify.get("failure_warning_threshold", 12)),
        ntfy=NtfyConfig(
            server=ntfy.get("server", "https://ntfy.sh"),
            topic=ntfy.get("topic", ""),
            token=ntfy.get("token", ""),
        ),
        api_base_url=api.get("base_url", "https://production.tablecheck.com/v2"),
        api_mode=str(api.get("mode", "timetable")),
        booking_api_base_url=api.get(
            "booking_base_url", "https://production-booking.tablecheck.com/v2"
        ),
        request_timeout=float(api.get("request_timeout", 30)),
        request_interval=float(api.get("request_interval", 1.0)),
    )

    # 秘密情報は環境変数を優先 (GitHub Actions では Secrets から渡す)
    cfg.ntfy.server = os.environ.get("NTFY_SERVER", "") or cfg.ntfy.server
    cfg.ntfy.topic = os.environ.get("NTFY_TOPIC", "") or cfg.ntfy.topic
    cfg.ntfy.token = os.environ.get("NTFY_TOKEN", "") or cfg.ntfy.token

    for r in cfg.time_ranges:
        _parse_range(r)  # 形式チェック (不正なら ConfigError)

    if cfg.api_mode not in API_MODES:
        raise ConfigError(f"api.mode は {' / '.join(API_MODES)} のいずれかです: {cfg.api_mode!r}")
    if cfg.api_mode == "booking" and not 1 <= len(cfg.dates) <= MAX_BOOKING_DATES:
        raise ConfigError(
            f"api.mode = \"booking\" では、監視する日付を dates で1〜{MAX_BOOKING_DATES}日指定してください"
        )

    return cfg


def _parse_optional_nonnegative_int(raw: object, name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ConfigError(f"{name} は0以上の整数で指定してください: {raw!r}")
    return raw


def _parse_party_sizes(raw: object) -> list[int]:
    """num_people を人数のリストに正規化する。

    単一の整数 (num_people = 2) とリスト (num_people = [1, 2]) の両方を受け付ける。
    """
    values = [raw] if isinstance(raw, int) else raw
    if not isinstance(values, (list, tuple)) or not values:
        raise ConfigError(
            f"num_people は人数、または人数のリストで指定してください: {raw!r}"
        )
    sizes: list[int] = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ConfigError(f"num_people に数値以外が含まれています: {v!r}")
        if v < 1:
            raise ConfigError(f"num_people は1以上で指定してください: {v}")
        sizes.append(v)
    return sorted(set(sizes))


def _parse_range(r: str) -> tuple[str, str]:
    try:
        start, end = r.split("-")
        for t in (start, end):
            h, m = t.split(":")
            if not (0 <= int(h) <= 23 and 0 <= int(m) <= 59):
                raise ValueError(t)
        return start, end
    except (ValueError, AttributeError) as e:
        raise ConfigError(
            f"time_ranges の形式が不正です: {r!r} ('HH:MM-HH:MM' で指定してください)"
        ) from e
