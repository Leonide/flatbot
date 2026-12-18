import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

import monitor
from sources import kufar, realt
from sources.realt import parse_page


def listing_html(listing_id: str, listing_type: str, price: int, currency: int, rate: float = 3, floor=None, address: str = "", area: str = "") -> str:
    byn = price if currency == 933 else round(price * rate)
    usd = price if currency == 840 else round(price / rate)
    storeys = f'"storeys":{floor[1]},"storey":{floor[0]},' if floor else ""
    street = f'"address":"{address}",' if address else ""
    total = f'"areaTotal":{area},' if area else ""
    record = (
        '{"companyName":null,"title":"Квартира","createdAt":"2026-01-01T00:00:00+03:00",'
        f'"price":{price},"priceCurrency":{currency},{storeys}'
        f'"rooms":2,"images":[],{total}"code":{listing_id},{street}'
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


def kufar_ad(listing_id: int, currency: str, price_usd: str, price_byn: str, floor=None, address: str = "", area=None) -> dict:
    ad = {
        "ad_id": listing_id,
        "ad_link": f"https://re.kufar.by/vi/{listing_id}",
        "currency": currency,
        "price_usd": price_usd,
        "price_byn": price_byn,
    }
    if floor:
        ad["ad_parameters"] = [{"p": "floor", "vl": [str(floor[0])]}, {"p": "re_number_floors", "vl": [str(floor[1])]}]
    if address:
        ad["account_parameters"] = [{"pl": "Адрес", "vl": "", "p": "address", "v": address}]
    if area:
        ad["ad_parameters"] = ad.get("ad_parameters", []) + [{"p": "size", "vl": "", "v": area}]
    return ad


def kufar_page(*ads: dict, promoted: list = (), next_href: str = "") -> str:
    next_link = f'<a data-testid="realty-pagination-next-link" href="{next_href}"></a>' if next_href else ""
    data = {"props": {"initialState": {"listing": {"ads": ads, "vip": promoted}}}}
    return f"""
    <script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>
    {next_link}
    """


class ParsePageTests(unittest.TestCase):
    def test_selects_contact_person_and_tracks_all_page_ids(self):
        html = listing_html("123", "Контактное лицо", 45000, 933) + listing_html("456", "Агентство", 78000, 840)

        contacts, prices, _ = parse_page(html)

        self.assertEqual(
            contacts,
            {
                "123": "https://realt.by/grodno-region/sale-flats/object/123/",
                "456": "https://realt.by/grodno-region/sale-flats/object/456/",
            },
        )
        self.assertEqual(prices, {"123": ("45 000 Br", "≈ 15 000 $"), "456": ("78 000 $", "78 000 $")})

    def test_reports_the_floor(self):
        html = listing_html("123", "Агентство", 78000, 840, floor=(4, 9)) + listing_html("456", "Агентство", 78000, 840)

        _, _, attributes = parse_page(html)

        self.assertEqual(attributes, {"123": {"floor": "4/9"}})  # the record of 456 has no floor

    def test_reports_the_address(self):
        html = listing_html("123", "Агентство", 78000, 840, address="Гродно Кабяка ул. 4 2") + listing_html("456", "Агентство", 78000, 840)

        _, _, attributes = parse_page(html)

        self.assertEqual(attributes, {"123": {"address": "Гродно Кабяка ул. 4 2"}})  # the record of 456 has no address

    def test_reports_the_area(self):
        html = listing_html("123", "Агентство", 78000, 840, area="63.5") + listing_html("456", "Агентство", 78000, 840)

        _, _, attributes = parse_page(html)

        self.assertEqual(attributes, {"123": {"area": "63.5"}})  # the record of 456 has no area

    def test_fails_when_page_contains_no_listing_links(self):
        with self.assertRaises(ValueError):
            parse_page("<html><body>Page changed</body></html>")


class KufarParsePageTests(unittest.TestCase):
    def test_reads_the_feed_and_shows_ruble_prices_in_dollars(self):
        html = kufar_page(
            kufar_ad(101, "USD", "17000000", "51559300", floor=(2, 10)),
            kufar_ad(102, "BYR", "8407795", "25500000"),
            next_href="/l/grodno/kupit/kvartiru?cur=USD&amp;size=30&amp;cursor=abc==",
        )

        contacts, prices, attributes, next_page = kufar.parse_page(html)

        self.assertEqual(
            contacts,
            {"101": "https://re.kufar.by/vi/101", "102": "https://re.kufar.by/vi/102"},
        )
        self.assertEqual(prices, {"101": ("170 000 $", "170 000 $"), "102": ("255 000 Br", "≈ 84 078 $")})
        self.assertEqual(attributes, {"101": {"floor": "2/10"}})  # 102 does not say how many storeys its building has
        self.assertEqual(next_page, "https://re.kufar.by/l/grodno/kupit/kvartiru?cur=USD&size=30&cursor=abc==")

    def test_reports_the_address(self):
        html = kufar_page(
            kufar_ad(101, "USD", "17000000", "51559300", address="Кабяка ул, 4к2, Гродно, Гродненская область"),
            kufar_ad(102, "BYR", "8407795", "25500000"),
        )

        _, _, attributes, _ = kufar.parse_page(html)

        self.assertEqual(attributes, {"101": {"address": "Кабяка ул, 4к2, Гродно, Гродненская область"}})  # 102 has no address

    def test_reports_the_area(self):
        html = kufar_page(kufar_ad(101, "USD", "17000000", "51559300", area=30.7), kufar_ad(102, "BYR", "8407795", "25500000"))

        _, _, attributes, _ = kufar.parse_page(html)

        self.assertEqual(attributes, {"101": {"area": "30.7"}})  # 102 has no area

    def test_promoted_ads_are_not_reported_as_listings(self):
        html = kufar_page(kufar_ad(101, "USD", "17000000", "51559300"), promoted=[kufar_ad(999, "USD", "9000000", "27296100")])

        contacts, prices, _, next_page = kufar.parse_page(html)

        self.assertEqual(contacts, {"101": "https://re.kufar.by/vi/101"})
        self.assertEqual(prices, {"101": ("170 000 $", "170 000 $")})
        self.assertIsNone(next_page)

    def test_fails_when_page_contains_no_listings(self):
        for html in ("<html><body>Page changed</body></html>", kufar_page()):
            with self.assertRaises(ValueError):
                kufar.parse_page(html)

    def test_fetch_follows_the_site_next_page_links(self):
        second = "https://re.kufar.by/l/grodno/kupit/kvartiru?cur=USD&cursor=ticket"
        pages = {
            kufar.PAGE_URL: kufar_page(kufar_ad(1, "USD", "1000000", "0"), next_href="/l/grodno/kupit/kvartiru?cur=USD&amp;cursor=ticket"),
            second: kufar_page(kufar_ad(2, "USD", "2000000", "0")),
        }
        get = mock.patch.object(
            kufar.httpx,
            "get",
            side_effect=lambda url, **kwargs: httpx.Response(200, text=pages[url], request=httpx.Request("GET", url)),
        )

        with get as http_get:
            contacts, prices, _ = kufar.fetch_listings()

        self.assertEqual(sorted(contacts), ["1", "2"])
        self.assertEqual(prices, {"1": ("10 000 $", "10 000 $"), "2": ("20 000 $", "20 000 $")})
        self.assertEqual(http_get.call_count, 2)

    def test_fetch_stops_after_configured_pages(self):
        page = kufar_page(kufar_ad(1, "USD", "1000000", "0"), next_href="/l/grodno/kupit/kvartiru?cur=USD")
        get = mock.patch.object(
            kufar.httpx,
            "get",
            return_value=httpx.Response(200, text=page, request=httpx.Request("GET", kufar.PAGE_URL)),
        )

        with get as http_get:
            kufar.fetch_listings()

        self.assertEqual(http_get.call_count, kufar.PAGES)

    def test_fetch_waits_out_a_rate_limit(self):
        request = httpx.Request("GET", kufar.PAGE_URL)
        page = httpx.Response(200, text=kufar_page(kufar_ad(1, "USD", "1000000", "0")), request=request)
        limited = httpx.Response(429, text="Too Many Requests", request=request)
        get = mock.patch.object(kufar.httpx, "get", side_effect=[limited, limited, page])
        sleep = mock.patch.object(kufar.time, "sleep")

        with get, sleep as waited:
            contacts, _, _ = kufar.fetch_listings()

        self.assertEqual(sorted(contacts), ["1"])
        self.assertEqual([call.args[0] for call in waited.call_args_list], [0, 30, 60])

    def test_fetch_gives_up_when_the_rate_limit_persists(self):
        request = httpx.Request("GET", kufar.PAGE_URL)
        get = mock.patch.object(kufar.httpx, "get", return_value=httpx.Response(429, text="Too Many Requests", request=request))
        sleep = mock.patch.object(kufar.time, "sleep")

        with get as http_get, sleep, self.assertRaises(httpx.HTTPStatusError):
            kufar.fetch_listings()

        self.assertEqual(http_get.call_count, 1 + len(kufar.RETRY_DELAYS))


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
            mock.patch.object(kufar, "fetch_listings", lambda: ({}, {}, {})),  # the page stub above is Realt's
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

    def test_new_listing_floor_is_reported(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840))
        self.run_main(listing_html("123", "Агентство", 78000, 840) + listing_html("456", "Агентство", 255000, 933, floor=(4, 9)))

        self.assertEqual(
            self.sent,
            ["Новое объявление\n≈ 85 000 $\nЭтаж: 4/9\nhttps://realt.by/grodno-region/sale-flats/object/456/"],
        )

    def test_new_listing_address_is_reported(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840))
        self.run_main(listing_html("123", "Агентство", 78000, 840) + listing_html("456", "Агентство", 255000, 933, address="Гродно Кабяка ул. 4 2"))

        self.assertEqual(
            self.sent,
            ["Новое объявление\n≈ 85 000 $\nАдрес: Гродно Кабяка ул. 4 2\nhttps://realt.by/grodno-region/sale-flats/object/456/"],
        )

    def test_new_listing_area_is_reported(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840))
        self.run_main(
            listing_html("123", "Агентство", 78000, 840)
            + listing_html("456", "Агентство", 255000, 933, floor=(4, 9), address="Гродно Кабяка ул. 4 2", area="63.5")
        )

        self.assertEqual(
            self.sent,
            [
                "Новое объявление\n≈ 85 000 $\nПлощадь: 63.5 м²\nЭтаж: 4/9\nАдрес: Гродно Кабяка ул. 4 2\n"
                "https://realt.by/grodno-region/sale-flats/object/456/"
            ],
        )

    def test_price_changes_are_reported_in_dollars(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840) + listing_html("456", "Агентство", 255000, 933))
        self.run_main(
            listing_html("123", "Агентство", 75000, 840) + listing_html("456", "Агентство", 250000, 933, rate=3.1)
        )

        self.assertEqual(
            self.sent,
            [
                "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/123/\nБыло: 78 000 $\nСтало: 75 000 $\n\n"
                "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/456/\nБыло: ≈ 85 000 $\nСтало: ≈ 80 645 $"
            ],
        )

    def test_price_change_reports_floor_address_and_area(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840, floor=(4, 9), address="Гродно Кабяка ул. 4 2", area="63.5"))
        self.run_main(listing_html("123", "Агентство", 75000, 840, floor=(4, 9), address="Гродно Кабяка ул. 4 2", area="63.5"))

        self.assertEqual(
            self.sent,
            [
                "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/123/\nБыло: 78 000 $\nСтало: 75 000 $\n"
                "Площадь: 63.5 м²\nЭтаж: 4/9\nАдрес: Гродно Кабяка ул. 4 2"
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

    def test_failed_send_keeps_listings_for_the_next_scan(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840) + listing_html("789", "Агентство", 60000, 840))
        page = (
            listing_html("123", "Агентство", 75000, 840)
            + listing_html("789", "Агентство", 55000, 840)
            + listing_html("456", "Агентство", 255000, 933)
        )
        digest = (
            "Новое объявление\n≈ 85 000 $\nhttps://realt.by/grodno-region/sale-flats/object/456/\n\n"
            "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/123/\nБыло: 78 000 $\nСтало: 75 000 $\n\n"
            "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/789/\nБыло: 60 000 $\nСтало: 55 000 $"
        )
        failed = mock.patch.object(
            monitor,
            "send_telegram_message",
            side_effect=httpx.HTTPStatusError("Too Many Requests", request=mock.Mock(), response=mock.Mock(status_code=429)),
        )

        with failed, self.assertRaises(httpx.HTTPStatusError):
            self.run_main(page)
        self.run_main(page)

        self.assertEqual(self.sent, [digest])

    def test_source_seen_for_the_first_time_is_recorded_without_notifications(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840))
        feed = {"456": "https://re.kufar.by/vi/456"}
        with mock.patch.object(kufar, "fetch_listings", lambda: (feed, {"456": ("255 000 Br", "≈ 84 078 $")}, {})):
            self.run_main(listing_html("123", "Агентство", 78000, 840))

        self.assertEqual(self.sent, [])
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            rows = connection.execute("SELECT id, price, price_usd FROM seen WHERE id LIKE 'kufar:%'").fetchall()
        self.assertEqual(rows, [("kufar:456", "255 000 Br", "≈ 84 078 $")])

        feed["789"] = "https://re.kufar.by/vi/789"
        # 456 keeps its ruble price while the dollar equivalent moves with the exchange rate
        prices = {"456": ("255 000 Br", "≈ 84 001 $"), "789": ("170 000 $", "170 000 $")}
        with mock.patch.object(kufar, "fetch_listings", lambda: (feed, prices, {})):
            self.run_main(listing_html("123", "Агентство", 78000, 840))
            self.run_main(listing_html("123", "Агентство", 78000, 840))

        self.assertEqual(self.sent, ["Новое объявление\n170 000 $\nhttps://re.kufar.by/vi/789"])

    def test_failing_source_does_not_block_the_others(self):
        self.run_main(listing_html("123", "Агентство", 78000, 840))
        limited = httpx.HTTPStatusError("Too Many Requests", request=mock.Mock(), response=mock.Mock(status_code=429))
        page = listing_html("123", "Агентство", 75000, 840) + listing_html("456", "Агентство", 255000, 933)
        with mock.patch.object(kufar, "fetch_listings", side_effect=limited):
            self.run_main(page)

        self.assertEqual(
            self.sent,
            [
                "Новое объявление\n≈ 85 000 $\nhttps://realt.by/grodno-region/sale-flats/object/456/\n\n"
                "Изменилась цена\nhttps://realt.by/grodno-region/sale-flats/object/123/\nБыло: 78 000 $\nСтало: 75 000 $"
            ],
        )


class SplitMessageTests(unittest.TestCase):
    def test_long_message_is_split_between_listings(self):
        entries = [f"Новое объявление\nhttps://realt.by/{i}" for i in range(500)]

        parts = monitor.split_message("\n\n".join(entries))

        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part) <= 4096 for part in parts))
        self.assertEqual([entry for part in parts for entry in part.split("\n\n")], entries)  # no listing is cut or lost

    def test_single_listing_longer_than_the_limit_is_cut(self):
        self.assertEqual(monitor.split_message("a" * 9000), ["a" * 4096, "a" * 4096, "a" * 808])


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

    def test_long_message_is_sent_in_parts(self):
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.execute("INSERT INTO users VALUES (777, 1)")
        post = mock.Mock(return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True}))
        sleep = mock.patch.object(monitor.time, "sleep")
        text = "\n\n".join(f"Новое объявление\nhttps://realt.by/{i}" for i in range(500))

        with sleep as waited, mock.patch.object(monitor.httpx, "post", post):
            monitor.send_telegram_message("123", text)

        texts = [call.kwargs["json"]["text"] for call in post.call_args_list]
        self.assertGreater(len(texts), 1)
        self.assertEqual("\n\n".join(texts), text)
        self.assertTrue(all(len(part) <= 4096 for part in texts))
        self.assertEqual([call.args[0] for call in waited.call_args_list], [1] * (len(texts) - 1))  # a pause between parts

    def test_single_part_is_sent_without_a_pause(self):
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.execute("INSERT INTO users VALUES (777, 1)")
        post = mock.Mock(return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True}))
        sleep = mock.patch.object(monitor.time, "sleep")

        with sleep as waited, mock.patch.object(monitor.httpx, "post", post):
            monitor.send_telegram_message("123", "Тест")

        self.assertEqual(post.call_count, 1)
        waited.assert_not_called()

    def test_blocked_chat_gets_no_further_parts(self):
        with sqlite3.connect(monitor.STATE_PATH) as connection:
            connection.execute("INSERT INTO users VALUES (777, 1)")
        blocked = httpx.HTTPStatusError("blocked", request=mock.Mock(), response=mock.Mock(status_code=403))
        post = mock.Mock(side_effect=blocked)

        with mock.patch.object(monitor.httpx, "post", post):
            monitor.send_telegram_message("123", "a" * 4096 + "\n\n" + "b")

        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.table_rows("SELECT chat_id, active FROM users"), [(777, 0)])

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
