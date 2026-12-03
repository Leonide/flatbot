from __future__ import annotations

import re
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup


PREFIX = "realt"
PAGE_URL = "https://realt.by/grodno-region/sale/flats/?sortType=createdAt&page=1"
PAGE_URLS = [PAGE_URL.replace("page=1", f"page={page}") for page in range(1, 6)]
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


def fetch_listings() -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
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
    return contact_listings, prices
