import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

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


if __name__ == "__main__":
    unittest.main()
