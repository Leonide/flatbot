from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import httpx

from sources import kufar, realt


STATE_PATH = Path(__file__).with_name("seen_ids.db")
# Each source is a module with a PREFIX and fetch_listings() returning (listing URLs by ID, prices by ID, attributes by ID as {name: value})
SOURCES = [realt, kufar]


def load_state() -> tuple[dict[str, tuple[str, str] | None], bool]:
    with sqlite3.connect(STATE_PATH) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, price TEXT)")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            # IDs stored before 2026-12-04 had no source prefix; every existing row is realt
            connection.execute("UPDATE seen SET id = 'realt:' || id WHERE id NOT LIKE '%:%'")
            connection.execute("PRAGMA user_version = 2")
        if version < 3:
            # subscribers replace the single TELEGRAM_CHAT_ID; meta stores the getUpdates offset
            connection.execute("CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1)")
            connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            legacy_chat_id = os.environ.get("TELEGRAM_CHAT_ID")
            if legacy_chat_id:
                connection.execute("INSERT OR IGNORE INTO users (chat_id) VALUES (?)", (int(legacy_chat_id),))
            connection.execute("PRAGMA user_version = 3")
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
        connection.execute("PRAGMA user_version = 3")


def send_message(token: str, chat_id: int, text: str) -> None:
    response = httpx.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text},
        timeout=20,
    )
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError(f"Telegram rejected message to chat {chat_id}")


def send_confirmation(token: str, chat_id: int, text: str) -> None:
    # the chat is gone or blocked the bot; its command still counts as processed
    try:
        send_message(token, chat_id, text)
    except httpx.HTTPStatusError as error:
        if error.response.status_code not in (400, 403):
            raise


def split_message(text: str, limit: int = 4096) -> list[str]:
    # Telegram caps a message at 4096 characters; listings are kept whole and split apart on the blank line between them
    separator = "\n\n"
    parts: list[str] = []
    for entry in text.split(separator):
        while len(entry) > limit:  # a single listing longer than a whole message is cut where it must be
            parts.append(entry[:limit])
            entry = entry[limit:]
        if parts and len(parts[-1]) + len(separator) + len(entry) <= limit:
            parts[-1] += separator + entry
        else:
            parts.append(entry)
    return parts


def send_telegram_message(listing_id: str, text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN")

    with sqlite3.connect(STATE_PATH) as connection:
        chat_ids = [row[0] for row in connection.execute("SELECT chat_id FROM users WHERE active = 1 ORDER BY chat_id")]
    if not chat_ids:
        raise RuntimeError("No subscribers in users table")

    for chat_id in chat_ids:
        for number, part in enumerate(split_message(text)):
            if number:
                time.sleep(1)  # Telegram allows about one message per second in a chat
            try:
                send_message(token, chat_id, part)
            except httpx.HTTPStatusError as error:
                if error.response.status_code in (400, 403):
                    # user blocked the bot or the chat is gone; stop notifying them
                    with sqlite3.connect(STATE_PATH) as connection:
                        connection.execute("UPDATE users SET active = 0 WHERE chat_id = ?", (chat_id,))
                    break
                raise


def refresh_subscribers() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN")

    with sqlite3.connect(STATE_PATH) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1)")
        connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        params = {"limit": 100, "allowed_updates": '["message"]'}
        offset = connection.execute("SELECT value FROM meta WHERE key = 'update_offset'").fetchone()
        if offset:
            params["offset"] = int(offset[0]) + 1
        response = httpx.get(f"https://api.telegram.org/bot{token}/getUpdates", params=params, timeout=20)
        response.raise_for_status()
        max_update_id = None
        for update in response.json().get("result", []):
            max_update_id = max(max_update_id or 0, update["update_id"])
            message = update.get("message") or {}
            command = message.get("text", "").split("@")[0]
            if command == "/stop":
                cursor = connection.execute("DELETE FROM users WHERE chat_id = ?", (message["chat"]["id"],))
                if cursor.rowcount:
                    send_confirmation(token, message["chat"]["id"], "Подписка отменена.")
                continue
            if command != "/start":
                continue
            # reactivates a subscriber switched off by a failed send; an already active one leaves rowcount at 0
            cursor = connection.execute(
                "INSERT INTO users (chat_id) VALUES (?) ON CONFLICT(chat_id) DO UPDATE SET active = 1 WHERE users.active != 1",
                (message["chat"]["id"],),
            )
            if cursor.rowcount:
                send_confirmation(token, message["chat"]["id"], "✅ Подписка оформлена. Буду присылать новые объявления и изменения цен.")
        if max_update_id is not None:
            connection.execute(
                "INSERT INTO meta (key, value) VALUES ('update_offset', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(max_update_id),),
            )


def main() -> None:
    try:
        refresh_subscribers()
    except httpx.HTTPError as error:  # a Telegram hiccup must not block the listing scan
        print(f"Subscriber refresh failed: {error}")
    contact_listings: dict[str, str] = {}
    prices: dict[str, tuple[str, str]] = {}
    attributes: dict[str, dict[str, str]] = {}
    for source in SOURCES:
        try:
            source_listings, source_prices, source_attributes = source.fetch_listings()
        except (httpx.HTTPError, ValueError) as error:  # a down, rate-limited or redesigned site must not block the others
            print(f"{source.PREFIX} fetch failed: {error}")
            continue
        contact_listings.update({f"{source.PREFIX}:{listing_id}": url for listing_id, url in source_listings.items()})
        prices.update({f"{source.PREFIX}:{listing_id}": price for listing_id, price in source_prices.items()})
        attributes.update({f"{source.PREFIX}:{listing_id}": a for listing_id, a in source_attributes.items()})

    previous_prices, has_prices = load_state()

    if not previous_prices or not has_prices:
        save_state({listing_id: prices.get(listing_id) for listing_id in contact_listings})
        print(f"Initial scan complete; recorded {len(contact_listings)} listings without notifications")
        return

    # a source tracked for the first time would report its whole feed as new; it is recorded like the initial scan
    new_sources = {i.partition(":")[0] for i in contact_listings} - {i.partition(":")[0] for i in previous_prices}
    first_scan = {listing_id: prices.get(listing_id) for listing_id in contact_listings if listing_id.partition(":")[0] in new_sources}
    if first_scan:
        save_state(first_scan)
        previous_prices.update(first_scan)
        print(f"Initial scan complete for {', '.join(sorted(new_sources))}; recorded {len(first_scan)} listings without notifications")

    new_contact_ids = sorted(set(contact_listings) - set(previous_prices))
    notifications: list[str] = []
    for listing_id in new_contact_ids:
        price = f"\n{prices[listing_id][1]}" if listing_id in prices else ""
        listing_attributes = attributes.get(listing_id, {})
        area = f"\nПлощадь: {listing_attributes['area']} м²" if "area" in listing_attributes else ""
        floor = f"\nЭтаж: {listing_attributes['floor']}" if "floor" in listing_attributes else ""
        address = f"\nАдрес: {listing_attributes['address']}" if "address" in listing_attributes else ""
        notifications.append(f"Новое объявление{price}{area}{floor}{address}\n{contact_listings[listing_id]}")

    new_prices = {
        listing_id: prices[listing_id]
        for listing_id in contact_listings
        if prices.get(listing_id) is not None
        and prices[listing_id][0] != (previous_prices.get(listing_id) or (None, None))[0]
    }
    price_changes = {i: p for i, p in new_prices.items() if previous_prices.get(i) is not None}
    for listing_id, price in sorted(price_changes.items()):
        listing_attributes = attributes.get(listing_id, {})
        area = f"\nПлощадь: {listing_attributes['area']} м²" if "area" in listing_attributes else ""
        floor = f"\nЭтаж: {listing_attributes['floor']}" if "floor" in listing_attributes else ""
        address = f"\nАдрес: {listing_attributes['address']}" if "address" in listing_attributes else ""
        notifications.append(
            f"Изменилась цена\n{contact_listings[listing_id]}\nБыло: {previous_prices[listing_id][1]}\nСтало: {price[1]}{area}{floor}{address}"
        )

    if notifications:
        send_telegram_message("", "\n\n".join(notifications))
    if new_contact_ids or new_prices:
        save_state(dict.fromkeys(new_contact_ids) | new_prices)
    print(f"Scan complete; sent {len(new_contact_ids)} notification(s), {len(price_changes)} price change(s)")


if __name__ == "__main__":
    main()