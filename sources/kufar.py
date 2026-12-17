from __future__ import annotations

import json
import re
import time
from html import unescape
from urllib.parse import urljoin

import httpx


PREFIX = "kufar"
PAGE_URL = "https://re.kufar.by/l/grodno/kupit/kvartiru?cur=USD"
PAGES = 2  # the feed is ordered by publication date; two pages of 30 ads cover 6+ hours with few requests, as Kufar rate-limits
RETRY_DELAYS = (30, 60)  # seconds to wait before repeating a request that got 429; the limit clears within a minute or so
NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
NEXT_LINK = re.compile(r'<a [^>]*data-testid="realty-pagination-next-link" href="([^"]+)"')
CURRENCIES = {"USD": ("price_usd", "$"), "BYR": ("price_byn", "Br")}


def parse_page(html: str) -> tuple[dict[str, str], dict[str, tuple[str, str]], dict[str, dict[str, str]], str | None]:
    """Listings, prices, attributes by ID as {name: value}, and the URL of the next page, which is None on the last one.

    The server embeds the feed in the page's __NEXT_DATA__ JSON. Pages are
    cursor-based, so each page names the next one. listing.vip is skipped: it is
    a rotating block of promoted ads that may be weeks old and must not pass for
    new listings.
    """
    match = NEXT_DATA.search(html)
    try:
        ads = json.loads(match.group(1))["props"]["initialState"]["listing"]["ads"] if match else []
    except (KeyError, ValueError):  # neither the JSON nor its shape is the one the feed is embedded in
        ads = []
    if not ads:
        raise ValueError("No listings found; the page structure may have changed")

    contact_listings: dict[str, str] = {}
    prices: dict[str, tuple[str, str]] = {}
    attributes: dict[str, dict[str, str]] = {}
    for ad in ads:
        listing_id = str(ad["ad_id"])
        contact_listings[listing_id] = ad["ad_link"]
        price = parse_price(ad)
        if price is not None:
            prices[listing_id] = price
        ad_attributes = parse_attributes(ad)
        if ad_attributes:
            attributes[listing_id] = ad_attributes

    next_link = NEXT_LINK.search(html)
    next_page = urljoin(PAGE_URL, unescape(next_link.group(1))) if next_link else None
    return contact_listings, prices, attributes, next_page


def parse_floor(ad: dict) -> str | None:
    """The apartment's floor out of the building's storeys as "x/n"; None unless the seller set both.

    An ad's parameters each carry their chosen option in vl, a list with that single value.
    """
    values = {p["p"]: p["vl"][0] for p in ad.get("ad_parameters", []) if len(p.get("vl") or []) == 1}
    if "floor" in values and "re_number_floors" in values:
        return f"{values['floor']}/{values['re_number_floors']}"
    return None


def parse_address(ad: dict) -> str | None:
    """The ad's address as the site writes it; None unless the seller set one.

    The address sits in account_parameters, the group that also holds the
    seller's name, and is kept in v rather than in the vl list of ad parameters.
    """
    return next((p["v"] for p in ad.get("account_parameters", []) if p.get("p") == "address" and p.get("v")), None)


def parse_area(ad: dict) -> str | None:
    """The apartment's total area in square metres as the seller stated it; None unless the seller set one.

    The size is an ad parameter like the floor, but a number typed in by the
    seller rather than a chosen option, so it is kept in v and vl is empty.
    """
    return next((str(p["v"]) for p in ad.get("ad_parameters", []) if p.get("p") == "size" and p.get("v")), None)


def parse_attributes(ad: dict) -> dict[str, str]:
    """The attributes the ad tells, as {name: value}; the area, floor and address are each left out when missing."""
    values = {"area": parse_area(ad), "floor": parse_floor(ad), "address": parse_address(ad)}
    return {name: value for name, value in values.items() if value is not None}


def parse_price(ad: dict) -> tuple[str, str] | None:
    """The ad's price as (original, US dollars); None when it cannot be read.

    Kufar stores both amounts in minor units (hundredths) next to the seller's
    currency, labelled BYR for Belarusian rubles; the other amount is the site's
    conversion, which follows the exchange rate. So only the original is stable,
    only it is compared, and a ruble price is shown as approximate dollars.
    """
    field, symbol = CURRENCIES.get(ad["currency"], (None, None))
    original, usd = ad.get(field), ad.get("price_usd")
    if not (isinstance(original, str) and original.isdigit() and isinstance(usd, str) and usd.isdigit()):
        return None

    original = format_price(original, symbol)
    dollars = original
    if ad["currency"] != "USD":
        dollars = f"≈ {(int(usd) + 50) // 100:,} $".replace(",", " ")
    return original, dollars


def format_price(minor: str, symbol: str) -> str:
    whole, cents = divmod(int(minor), 100)
    return f"{whole:,}".replace(",", " ") + (f",{cents:02d}" if cents else "") + f" {symbol}"


def fetch_listings() -> tuple[dict[str, str], dict[str, tuple[str, str]], dict[str, dict[str, str]]]:
    contact_listings: dict[str, str] = {}
    prices: dict[str, tuple[str, str]] = {}
    attributes: dict[str, dict[str, str]] = {}
    url: str | None = PAGE_URL
    for _ in range(PAGES):
        # Kufar answers 429 without Retry-After to an address that asks too often; shared addresses like CI runners hit it regularly
        for delay in (0, *RETRY_DELAYS):
            time.sleep(delay)
            response = httpx.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; Flatbot/1.0)"},
                timeout=30,
            )
            if response.status_code != 429:
                break
        response.raise_for_status()
        page_listings, page_prices, page_attributes, url = parse_page(response.text)
        contact_listings.update(page_listings)
        prices.update(page_prices)
        attributes.update(page_attributes)
        if url is None:
            break
    return contact_listings, prices, attributes
