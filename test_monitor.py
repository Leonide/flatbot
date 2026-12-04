import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

import monitor
from sources import realt
from sources.realt import parse_page


def listing_html(listing_id: str, listing_type: str, price: int, currency: int, rate: float = 3) -> str:
    byn = price if currency == 933 else round(price * rate)
    usd = price if currency == 840 else round(price / rate)
    record = (
        '{"companyName":null,"title":"Квартира","createdAt":"2026-01-01T00:00:00+03:00",'
        f'"price":{price},"priceCurrency":{currency},'
        f'"rooms":2,"images":[],"code":{listing_id},'
        f'"priceRates":{{"840":{usd},"933":{byn}}}}}'
    )
    return f"""
    <script type="application/json">{{"objectListing": [{record}]}}</script>
    <div class="listing-card">
      <a href="/grodno-region/sale-flats/object/{listing_id}/">Open listing</a>
      <div class="text-caption text-basic flex justify-between">
        <div><span>ID {listing_id}</span></div>
        <div>{listing_type}</div>
      </div>
    </div>
    """


class ParsePageTests(unittest.TestCase):
    def test_selects_contact_person_and_tracks_all_page_ids(self):
        html = listing_html("123", "Контактное лицо", 45000, 933) + listing_html("456", "Агентство", 78000, 840)

        contacts, prices = parse_page(html)

        self.assertEqual(
            contacts,
            {
                "123": "https://realt.by/grodno-region/sale-flats/object/123/",
                "456": "https://realt.by/grodno-region/sale-flats/object/456/",
            },
        )
        self.assertEqual(prices, {"123": ("45 000 Br", "≈ 15 000 $"), "456": ("78 000 $", "78 000 $")})

    def test_fails_when_page_contains_no_listing_links(self):
        with self.assertRaises(ValueError):
            parse_page("<html><body>Page changed</body></html>")


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.page = ""
        self.sent = []
        httpx_get = mock.patch.object(
            realt.httpx,
            "get",
            side_effect=lambda *args, **kwargs: SimpleNamespace(text=self.page, raise_for_status=lambda: None),
        )
        send_message = mock.patch.object(
            monitor, "send_telegram_message", side_effect=lambda listing_id, text: self.sent.append(text)
        )
        for patcher in (
            mock.patch.object(monitor, "STATE_PATH", Path(tempfile.mkdtemp()) / "seen.db"),
            httpx_get,
            send_message,
            mock.patch.object(monitor, "refresh_subscribers", lambda: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, html: str) -> None:
        self.page = html
        monitor.main()

    def test_exchange_rate_drift_is_not_a_price_change(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840))
        self.run_main(listing_html("123", "Агентство", 78000, 840, rate=3.1))

        self.assertEqual(self.sent, [])

    def test_new_listing_price_is_reported_in_dollars(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840))
        self.run_main(listing_html("123", "Агентство", 78000, 840) + listing_html("456", "Агентство", 255000, 933))

        self.assertEqual(
            self.sent,
            ["Новое объявление\n≈ 85 000 $\nhttps://realt.by/grodno-region/sale-flats/object/456/"],
        )

    def test_price_changes_are_reported_in_dollars(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840) + listing_html("456", "Агентство", 255000, 933))
        self.run_main(
            listing_html("123", "Агентство", 75000, 840) + listing_html("456", "Агентство", 250000, 933, rate=3.1)
        )

        self.assertEqual(
            self.sent,
            [
                "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/123/\nБыло: 78 000 $\nСтало: 75 000 $",
                "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/456/\nБыло: ≈ 85 000 $\nСтало: ≈ 80 645 $",
            ],
        )

    def test_prices_recorded_before_format_change_do_not_notify(self):
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, price TEXT)")
            connection.execute("INSERT INTO seen VALUES ('123', '235 162 $')")
        self.run_main(listing_html("123", "Агентство", 78000, 840))

        self.assertEqual(self.sent, [])

        self.run_main(listing_html("123", "Агентство", 75000, 840))
        self.assertEqual(
            self.sent,
            ["Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/123/\nБыло: 78 000 $\nСтало: 75 000 $"],
        )

    def test_ids_stored_without_prefix_are_migrated(self):
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, price TEXT, price_usd TEXT)")
            connection.execute("INSERT INTO seen VALUES ('123', '78 000 $', '78 000 $')")
            connection.execute("PRAGMA user_version = 1")
        self.run_main(listing_html("123", "Агентство", 78000, 840))

        self.assertEqual(self.sent, [])

        self.run_main(listing_html("123", "Агентство", 75000, 840))
        self.assertEqual(
            self.sent,
            ["Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/123/\nБыло: 78 000 $\nСтало: 75 000 $"],
        )

    def test_unreachable_telegram_does_not_block_the_scan(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840))
        unreachable = mock.patch.object(monitor, "refresh_subscribers", side_effect=httpx.ConnectError("timeout"))
        with unreachable:
            self.run_main(listing_html("123", "Агентство", 78000, 840) + listing_html("456", "Агентство", 255000, 933))

        self.assertEqual(self.sent, ["Новое объявление\n≈ 85 000 $\nhttps://realt.by/grodno-region/sale-flats/object/456/"])

    def test_failed_send_does_not_repeat_delivered_notifications(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840) + listing_html("789", "Агентство", 60000, 840))
        page = (
            listing_html("123", "Агентство", 75000, 840)
            + listing_html("789", "Агентство", 55000, 840)
            + listing_html("456", "Агентство", 255000, 933)
        )

        def fail_on_second_price_change(listing_id, text):
            if listing_id == "realt:789":
                raise httpx.HTTPStatusError("Too Many Requests", request=mock.Mock(), response=mock.Mock(status_code=429))
            self.sent.append(text)

        with mock.patch.object(monitor, "send_telegram_message", side_effect=fail_on_second_price_change), self.assertRaises(
            httpx.HTTPStatusError
        ):
            self.run_main(page)
        self.run_main(page)

        self.assertEqual(
            self.sent,
            [
                "Новое объявление\n≈ 85 000 $\nhttps://realt.by/grodno-region/sale-flats/object/456/",
                "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/123/\nБыло: 78 000 $\nСтало: 75 000 $",
                "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/789/\nБыло: 60 000 $\nСтало: 55 000 $",
            ],
        )


class SubscribersTests(unittest.TestCase):
    def setUp(self) -> None:
        for patcher in (
            mock.patch.object(monitor, "STATE_PATH", Path(tempfile.mkdtemp()) / "seen.db"),
            mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.execute("CREATE TABLE users (chat_id INTEGER PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1)")
            connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")

    def table_rows(self, query: str) -> list[tuple]:
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            return connection.execute(query).fetchall()

    def test_legacy_chat_id_is_migrated_into_users(self):
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, price TEXT, price_usd TEXT)")
            connection.execute("PRAGMA user_version = 2")

        with mock.patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "42"}):
            monitor.load_state()

        self.assertEqual(self.table_rows("SELECT chat_id, active FROM users"), [(42, 1)])
        self.assertEqual(self.table_rows("PRAGMA user_version"), [(3,)])

    def test_start_registers_subscriber_and_confirms_once(self):
        start_update = {"update_id": 10, "message": {"text": "/start", "chat": {"id": 777}}}
        get_calls = []

        def fake_get(url, params=None, timeout=None):
            get_calls.append(params)
            result = [start_update] if len(get_calls) == 1 else []
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": result})

        post = mock.Mock(return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True}))
        with mock.patch.object(monitor.httpx, "get", side_effect=fake_get), mock.patch.object(monitor.httpx, "post", post):
            monitor.refresh_subscribers()
            monitor.refresh_subscribers()

        self.assertEqual(get_calls[1]["offset"], 11)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["json"]["chat_id"], 777)
        self.assertEqual(self.table_rows("SELECT chat_id, active FROM users"), [(777, 1)])
        self.assertEqual(self.table_rows("SELECT value FROM meta WHERE key = 'update_offset'"), [("10",)])

    def test_non_start_messages_are_ignored(self):
        update = {"update_id": 5, "message": {"text": "привет", "chat": {"id": 555}}}
        get = mock.patch.object(
            monitor.httpx,
            "get",
            return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": [update]}),
        )
        post = mock.patch.object(monitor.httpx, "post")
        with get, post:
            monitor.refresh_subscribers()

        self.assertEqual(self.table_rows("SELECT chat_id FROM users"), [])
        self.assertEqual(self.table_rows("SELECT value FROM meta WHERE key = 'update_offset'"), [("5",)])

    def test_broadcast_skips_inactive_and_deactivates_blocked(self):
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.executemany("INSERT INTO users VALUES (?, ?)", [(1, 1), (2, 0), (3, 1)])

        def fake_post(url, json=None, timeout=None):
            if json["chat_id"] == 3:
                raise httpx.HTTPStatusError(
                    "blocked", request=mock.Mock(), response=mock.Mock(status_code=403)
                )
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True})

        post = mock.Mock(side_effect=fake_post)
        with mock.patch.object(monitor.httpx, "post", post):
            monitor.send_telegram_message("123", "Тест")

        sent_to = [call.kwargs["json"]["chat_id"] for call in post.call_args_list]
        self.assertEqual(sent_to, [1, 3])
        self.assertEqual(self.table_rows("SELECT chat_id, active FROM users ORDER BY chat_id"), [(1, 1), (2, 0), (3, 0)])

    def test_stop_unsubscribes_and_allows_resubscribing(self):
        updates = [
            {"update_id": 1, "message": {"text": "/start", "chat": {"id": 777}}},
            {"update_id": 2, "message": {"text": "/stop", "chat": {"id": 777}}},
            {"update_id": 3, "message": {"text": "/start", "chat": {"id": 777}}},
        ]
        get = mock.patch.object(
            monitor.httpx,
            "get",
            return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": updates}),
        )
        post = mock.Mock(return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True}))
        with get, mock.patch.object(monitor.httpx, "post", post):
            monitor.refresh_subscribers()

        texts = [call.kwargs["json"]["text"] for call in post.call_args_list]
        self.assertEqual(
            texts,
            [
                "✅ Подписка оформлена. Буду присылать новые объявления и изменения цен.",
                "Подписка отменена.",
                "✅ Подписка оформлена. Буду присылать новые объявления и изменения цен.",
            ],
        )
        self.assertEqual(self.table_rows("SELECT chat_id, active FROM users"), [(777, 1)])
        self.assertEqual(self.table_rows("SELECT value FROM meta WHERE key = 'update_offset'"), [("3",)])

    def test_start_reactivates_deactivated_subscriber(self):
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.execute("INSERT INTO users VALUES (777, 0)")
        update = {"update_id": 10, "message": {"text": "/start", "chat": {"id": 777}}}
        get = mock.patch.object(
            monitor.httpx,
            "get",
            return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": [update]}),
        )
        post = mock.Mock(return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True}))
        with get, mock.patch.object(monitor.httpx, "post", post):
            monitor.refresh_subscribers()

        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.table_rows("SELECT chat_id, active FROM users"), [(777, 1)])

    def test_unreachable_chat_confirmation_does_not_block_other_updates(self):
        updates = [
            {"update_id": 1, "message": {"text": "/start", "chat": {"id": 777}}},
            {"update_id": 2, "message": {"text": "/start", "chat": {"id": 888}}},
        ]
        get = mock.patch.object(
            monitor.httpx,
            "get",
            return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": updates}),
        )

        def fake_post(url, json=None, timeout=None):
            if json["chat_id"] == 777:
                raise httpx.HTTPStatusError("blocked", request=mock.Mock(), response=mock.Mock(status_code=403))
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True})

        post = mock.Mock(side_effect=fake_post)
        with get, mock.patch.object(monitor.httpx, "post", post):
            monitor.refresh_subscribers()

        self.assertEqual([call.kwargs["json"]["chat_id"] for call in post.call_args_list], [777, 888])
        self.assertEqual(self.table_rows("SELECT chat_id, active FROM users ORDER BY chat_id"), [(777, 1), (888, 1)])
        self.assertEqual(self.table_rows("SELECT value FROM meta WHERE key = 'update_offset'"), [("2",)])

    def test_stop_from_unknown_chat_is_silent(self):
        update = {"update_id": 5, "message": {"text": "/stop", "chat": {"id": 999}}}
        get = mock.patch.object(
            monitor.httpx,
            "get",
            return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": [update]}),
        )
        with get, mock.patch.object(monitor.httpx, "post") as post:
            monitor.refresh_subscribers()

        post.assert_not_called()
        self.assertEqual(self.table_rows("SELECT chat_id FROM users"), [])
        self.assertEqual(self.table_rows("SELECT value FROM meta WHERE key = 'update_offset'"), [("5",)])

    def test_send_with_no_subscribers_raises(self):
        with self.assertRaises(RuntimeError):
            monitor.send_telegram_message("123", "Тест")


if __name__ == "__main__":
    unittest.main()
