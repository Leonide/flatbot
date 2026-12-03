from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import httpx

from sources import realt


STATE_PATH = Path(__file__).with_name("seen_ids.db")
# Each source is a module with a PREFIX and fetch_listings() returning (listing URLs by ID, prices by ID)
SOURCES = [realt]


def load_state() -> tuple[dict[str, tuple[str, str] | None], bool]:
    with sqlite3.connect(STATE_PATH) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, price TEXT)")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            # IDs stored before 2026-12-04 had no source prefix; every existing row is realt
            connection.execute("UPDATE seen SET id = 'realt:' || id WHERE id NOT LIKE '%:%'")
            connection.execute("PRAGMA user_version = 2")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(seen)")}
        ids = dict.fromkeys(row[0] for row in connection.execute("SELECT id FROM seen"))
        if "price" not in columns:
            return ids, False
        if version < 1:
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
        connection.execute("PRAGMA user_version = 2")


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
    for source in SOURCES:
        source_listings, source_prices = source.fetch_listings()
        contact_listings.update({f"{source.PREFIX}:{listing_id}": url for listing_id, url in source_listings.items()})
        prices.update({f"{source.PREFIX}:{listing_id}": price for listing_id, price in source_prices.items()})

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