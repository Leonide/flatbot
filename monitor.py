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
PRICE = re.compile(r"\d[\d\s]*[ƃ$]")


def parse_page(html: str) -> tuple[dict[str, str], dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    contact_listings: dict[str, str] = {}
    page_ids: set[str] = set()
    prices: dict[str, str] = {}

    for link in soup.find_all("a", href=OBJECT_PATH):
        match = OBJECT_PATH.search(link["href"])
        if match is None:
            continue

        listing_id = match.group(1)
        page_ids.add(listing_id)
        contact_listings[listing_id] = urljoin(PAGE_URL, link["href"])
        price = find_price(link, listing_id)
        if price:
            prices[listing_id] = price

    if not page_ids:
        raise ValueError("No listings found; the page structure may have changed")

    return contact_listings, prices


def find_price(link, listing_id: str) -> str | None:
    for container in link.parents:
        if container.name != "div":
            continue

        text = container.get_text(" ", strip=True)
        if listing_id not in text:
            continue

        match = PRICE.search(text)
        return re.sub(r"\s+", " ", match.group(0)).replace("ƃ", "$") if match else None

    return None


def load_state() -> tuple[dict[str, str | None], bool]:
    with sqlite3.connect(STATE_PATH) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, price TEXT)")
        if "price" in {row[1] for row in connection.execute("PRAGMA table_info(seen)")}:
            return dict(connection.execute("SELECT id, price FROM seen")), True
        return dict.fromkeys(row[0] for row in connection.execute("SELECT id FROM seen")), False


def save_state(prices: dict[str, str | None]) -> None:
    with sqlite3.connect(STATE_PATH) as connection:
        connection.execute("BEGIN")
        connection.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, price TEXT)")
        if "price" not in {row[1] for row in connection.execute("PRAGMA table_info(seen)")}:
            connection.execute("ALTER TABLE seen ADD COLUMN price TEXT")
        connection.executemany(
            "INSERT INTO seen (id, price) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET price = excluded.price",
            list(prices.items()),
        )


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
    prices: dict[str, str] = {}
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
        price = f"\n{prices[listing_id]}" if listing_id in prices else ""
        send_telegram_message(listing_id, f"Новое объявление{price}\n{contact_listings[listing_id]}")
        print(f"Sent listing {listing_id}")

    new_prices = {
        listing_id: prices[listing_id]
        for listing_id in contact_listings
        if prices.get(listing_id) is not None and prices[listing_id] != previous_prices.get(listing_id)
    }
    price_changes = {i: p for i, p in new_prices.items() if previous_prices.get(i) is not None}
    for listing_id, price in sorted(price_changes.items()):
        send_telegram_message(
            listing_id,
            f"Изменилась цена\n{contact_listings[listing_id]}\nБыло: {previous_prices[listing_id]}\nСтало: {price}",
        )
        print(f"Sent price change for listing {listing_id}")

    if new_contact_ids or new_prices:
        save_state(dict.fromkeys(new_contact_ids) | new_prices)
    print(f"Scan complete; sent {len(new_contact_ids)} notification(s), {len(price_changes)} price change(s)")


if __name__ == "__main__":
    main()