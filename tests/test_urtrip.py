import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import urtrip_watcher as uw
from tablecheck_watcher.config import NtfyConfig
from tablecheck_watcher.notify import NotifyError

NOW = dt.datetime(2026, 12, 29, 22, 30, tzinfo=uw.JST)
SUITE = {"S": {"numIds": "132", "vacancies": "1", "prices": "3600"}}
MIXED = {
    "S": {"numIds": "107 131", "vacancies": "2 99", "prices": "960 2800"},
    "A": {"numIds": "99", "vacancies": "5", "prices": "830"},
}
ROOMS = [
    [99, "トスカーナ・サイド スーペリアルーム", "トスカーナ・サイド", "DHM"],
    [107, "ヴェネツィア・サイド パラッツォパティオルーム", "ヴェネツィア・サイド", "DHM"],
    [131, "スペチアーレ・ルーム＆スイート　ポルト･パラディーゾ･スイート", "スペチアーレルーム＆スイート", "DHM"],
    [132, "スペチアーレ・ルーム＆スイート　ミラコスタ・スイート", "スペチアーレルーム＆スイート", "DHM"],
]


def page(target=None, updated="2026/12/29 22:10"):
    """実際のページ (2026-12-29) と同じ埋め込み方の最小限のHTML。"""
    days = [["2027-02-08", json.dumps(SUITE)], ["2027-02-11", json.dumps(target or {})]]
    return (
        f'<!-- start tag tag_type="put" key="VACANCY_CALENDAR_UPDATE_DATE" -->{updated}<!-- end tag --> 一部更新'
        f"<script>\nwindow.TDRRoomDataArray = {json.dumps(ROOMS, ensure_ascii=False)};\n"
        f"const calendarEventsArray = {json.dumps(days)};\nconst vacancyRatesArray = [0.03,0];\n</script>"
    )


class ParseTest(unittest.TestCase):
    def test_open_and_full_dates(self):
        self.assertEqual(
            uw.parse_rooms(page(), "2027-02-08"),
            {"132": {"name": "スペチアーレ・ルーム&スイート ミラコスタ・スイート", "count": 1, "price": 360000}},
        )
        self.assertEqual(uw.parse_rooms(page(), "2027-02-11"), {})

    def test_only_speciale(self):
        rooms = uw.parse_rooms(page(MIXED), "2027-02-11")
        self.assertEqual(list(rooms), ["131"])
        self.assertIn("空きあり / 280,000円", uw.room_line(rooms["131"]))

    def test_unknown_room_is_not_dropped(self):
        odd = {"S": {"numIds": "999", "vacancies": "1", "prices": "3000"}}
        self.assertIn("999", uw.parse_rooms(page(odd), "2027-02-11"))

    def test_unreadable_is_error_not_full(self):
        bad = [
            "<html></html>",
            page().replace("2027-02-11", "2027-02-12"),
            page().replace("calendarEventsArray", "events"),
            page({"S": {"numIds": "131 132", "vacancies": "1", "prices": "2800"}}),
            page({"S": {"numIds": "131"}}),
            page({"S": ["131"]}),
        ]
        for html in bad:
            with self.subTest(html[-120:]), self.assertRaises(uw.PageError):
                uw.parse_rooms(html, "2027-02-11")

    def test_active_through_the_night(self):
        self.assertTrue(uw.is_active("2027-02-11", dt.datetime(2027, 2, 11, 23, 59, tzinfo=uw.JST)))
        self.assertFalse(uw.is_active("2027-02-11", dt.datetime(2027, 2, 11, 15, 0, tzinfo=dt.timezone.utc)))


class RunCheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        patcher = mock.patch.object(uw, "send_ntfy")
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def check(self, html=None, now=NOW, error=None):
        self.send.reset_mock()
        with mock.patch.object(uw, "fetch_page", side_effect=error):
            code = uw.run_check(self.path, NtfyConfig(topic="t"), now=now, html=html)
        return code, [c.args[1] for c in self.send.call_args_list]

    def test_notifies_once_until_it_disappears(self):
        self.assertIn("始めました", self.check(page())[1][0])
        self.assertEqual(self.check(page())[1], [])
        _, titles = self.check(page(SUITE))
        self.assertEqual(titles, ["ミラコスタ 2/11(木) スペチアーレに空き"])
        self.assertEqual(self.check(page(SUITE))[1], [])
        self.assertEqual(self.check(page())[1], [])
        self.assertEqual(len(self.check(page(SUITE))[1]), 1)

    def test_vacancy_message_details(self):
        self.check(page(SUITE))
        body = self.send.call_args.args[2]
        for text in ("ミラコスタ・スイート", "1室", "360,000円", "2026/12/29 22:10"):
            self.assertIn(text, body)

    def test_retries_when_push_fails(self):
        self.check(page())
        self.send.side_effect = NotifyError("x")
        with self.assertRaises(NotifyError):
            self.check(page(SUITE))
        self.send.side_effect = None
        self.assertEqual(len(self.check(page(SUITE))[1]), 1)

    def test_repeated_failure_warns_once_then_recovers(self):
        self.check(page(SUITE))
        sent = [self.check(error=uw.PageError("HTTP 500"))[1] for _ in range(uw.FAILURE_THRESHOLD + 3)]
        self.assertEqual([len(s) for s in sent], [0, 0, 0, 1, 0, 0, 0])
        self.assertIn("止まっています", sent[3][0])
        titles = self.check(page(SUITE))[1]  # 失敗の間も空きの記録は残り、重複しない
        self.assertEqual(len(titles), 1)
        self.assertIn("再開", titles[0])

    def test_refused_backs_off(self):
        self.assertEqual(self.check(error=uw.RefusedError("HTTP 403"))[0], uw.EXIT_BACKOFF)

    def test_stale_calendar_warns_once(self):
        self.check(page())
        later = NOW + dt.timedelta(hours=uw.STALE_HOURS + 1)
        self.assertIn("更新が止まって", self.check(page(), now=later)[1][0])
        self.assertEqual(self.check(page(), now=later)[1], [])


if __name__ == "__main__":
    unittest.main()
