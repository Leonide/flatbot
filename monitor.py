from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup


PAGE_URL = "https://realt.by/grodno-region/sale/flats/?sortType=createdAt&page=1"
PAGE_URLS = [PAGE_URL.replace("page=1", f"page={page}") for page in range(1, 6)]
STATE_PATH = Path(__file__).with_name("seen_ids.db")
OBJECT_PATH = re.compile(r"/sale-flats/object/(\d+)/")
PRICE = re.compile(r'"price":(\d+),"priceCurrency":(\d{3})')
CODE = re.compile(r'"code":(\d+)')
USD_PRICE = re.compile(r'"priceRates":\{[^}]*"840":(\d+)')
CURRENCY_SYMBOLS = {840: "$", 933: "Br"}


def parse_page(html: str) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    soup = BeautifulSoup(html, "html.parser")
    contact_listings: dict[str, str] = {}
    page_ids: set[str] = set()
    prices = parse_prices(html)

    for link in soup.find_all("a", href=OBJECT_PATH):
        match = OBJECT_PATH.search(link["href"])
        if match is None:
            continue

        listing_id = match.group(1)
        page_ids.add(listing_id)
        contact_listings[listing_id] = urljoin(PAGE_URL, link["href"])

    if not page_ids:
        raise ValueError("No listings found; the page structure may have changed")

    return contact_listings, {i: p for i, p in prices.items() if i in page_ids}


def parse_prices(html: str) -> dict[str, tuple[str, str]]:
    """Prices from the JSON records embedded in the page, as (original, US dollars).

    Each record stores the price in the seller's currency (ISO 4217 numeric
    code: 840 = USD, 933 = BYN) plus priceRates, the site's own conversion to
    other currencies. Only the original is stable: the BYN shown on the card
    for a US dollar price follows the exchange rate, so only the original is
    compared and only the dollars are shown.
    """
    prices: dict[str, tuple[str, str]] = {}
    for match in PRICE.finditer(html):
        amount, currency = int(match.group(1)), int(match.group(2))
        symbol = CURRENCY_SYMBOLS.get(currency)
        code = CODE.search(html, match.end())
        if symbol is None or code is None:
            continue

        original = f"{amount:,}".replace(",", " ") + f" {symbol}"
        dollars = original
        rate = USD_PRICE.search(html, code.end())
        if currency != 840 and rate:
            dollars = f"≈ {int(rate.group(1)):,} $".replace(",", " ")
        prices[code.group(1)] = original, dollars
    return prices


def load_state() -> tuple[dict[str, tuple[str, str] | None], bool]:
    with sqlite3.connect(STATE_PATH) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, price TEXT)")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(seen)")}
        ids = dict.fromkeys(row[0] for row in connection.execute("SELECT id FROM seen"))
        if "price" not in columns:
            return ids, False
        if connection.execute("PRAGMA user_version").fetchone()[0] < 1:
            return ids, True  # prices recorded before 2026-12-01 were BYN amounts labelled "$"
        return {
            listing_id: (price, dollars) if dollars is not None else None
            for listing_id, price, dollars in connection.execute("SELECT id, price, price_usd FROM seen")
        }, True


def save_state(prices: dict[str, tuple[str, str] | None]) -> None:
    with sqlite3.connect(STATE_PATH) as connection:
        connection.execute("BEGIN")
        connection.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, price TEXT)")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(seen)")}
        if "price" not in columns:
            connection.execute("ALTER TABLE seen ADD COLUMN price TEXT")
        if "price_usd" not in columns:
            connection.execute("ALTER TABLE seen ADD COLUMN price_usd TEXT")
        connection.executemany(
            "INSERT INTO seen (id, price, price_usd) VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET price = excluded.price, price_usd = excluded.price_usd",
            [(listing_id, *(price or (None, None))) for listing_id, price in prices.items()],
        )
        connection.execute("PRAGMA user_version = 1")


def send_telegram_message(listing_id: str, text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")

    response = httpx.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text},
        timeout=20,
    )
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError(f"Telegram rejected listing {listing_id}")


def main() -> None:
    contact_listings: dict[str, str] = {}
    prices: dict[str, tuple[str, str]] = {}
    for url in PAGE_URLS:
        response = httpx.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; Flatbot/1.0)"},
            timeout=30,
        )
        response.raise_for_status()
        page_listings, page_prices = parse_page(response.text)
        contact_listings.update(page_listings)
        prices.update(page_prices)

    previous_prices, has_prices = load_state()

    if not previous_prices or not has_prices:
        save_state({listing_id: prices.get(listing_id) for listing_id in contact_listings})
        print(f"Initial scan complete; recorded {len(contact_listings)} listings without notifications")
        return

    new_contact_ids = sorted(set(contact_listings) - set(previous_prices))
    for listing_id in new_contact_ids:
        price = f"\n{prices[listing_id][1]}" if listing_id in prices else ""
        send_telegram_message(listing_id, f"Новое объявление{price}\n{contact_listings[listing_id]}")
        print(f"Sent listing {listing_id}")

    new_prices = {
        listing_id: prices[listing_id]
        for listing_id in contact_listings
        if prices.get(listing_id) is not None
        and prices[listing_id][0] != (previous_prices.get(listing_id) or (None, None))[0]
    }
    price_changes = {i: p for i, p in new_prices.items() if previous_prices.get(i) is not None}
    for listing_id, price in sorted(price_changes.items()):
        send_telegram_message(
            listing_id,
            f"Изменилась цена\n{contact_listings[listing_id]}\nБыло: {previous_prices[listing_id][1]}\nСтало: {price[1]}",
        )
        print(f"Sent price change for listing {listing_id}")

    if new_contact_ids or new_prices:
        save_state(dict.fromkeys(new_contact_ids) | new_prices)
    print(f"Scan complete; sent {len(new_contact_ids)} notification(s), {len(price_changes)} price change(s)")


if __name__ == "__main__":
    main()