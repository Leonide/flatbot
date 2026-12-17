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
STOREY = re.compile(r'"storeys":(\d+),"storey":(\d+)')  # the building's storeys come before the apartment's floor
ADDRESS = re.compile(r'"address":"([^"]+)"')
AREA = re.compile(r'"areaTotal":(\d+(?:\.\d+)?)')
CURRENCY_SYMBOLS = {840: "$", 933: "Br"}


def parse_page(html: str) -> tuple[dict[str, str], dict[str, tuple[str, str]], dict[str, dict[str, str]]]:
    soup = BeautifulSoup(html, "html.parser")
    contact_listings: dict[str, str] = {}
    page_ids: set[str] = set()
    prices = parse_prices(html)
    attributes = parse_attributes(html)

    for link in soup.find_all("a", href=OBJECT_PATH):
        match = OBJECT_PATH.search(link["href"])
        if match is None:
            continue

        listing_id = match.group(1)
        page_ids.add(listing_id)
        contact_listings[listing_id] = urljoin(PAGE_URL, link["href"])

    if not page_ids:
        raise ValueError("No listings found; the page structure may have changed")

    return contact_listings, {i: p for i, p in prices.items() if i in page_ids}, {i: a for i, a in attributes.items() if i in page_ids}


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


def parse_floors(html: str) -> dict[str, str]:
    """The apartment's floor out of the building's storeys as "x/n", for the records that have both.

    A record's storeys and storey follow its price and precede its code.
    """
    floors: dict[str, str] = {}
    for match in PRICE.finditer(html):
        code = CODE.search(html, match.end())
        storey = STOREY.search(html, match.end(), code.end()) if code else None
        if storey:
            floors[code.group(1)] = f"{storey.group(2)}/{storey.group(1)}"
    return floors


def parse_addresses(html: str) -> dict[str, str]:
    """The listing's address as the site writes it, for the records that have one.

    A record's address follows its code and precedes the next record's price.
    """
    addresses: dict[str, str] = {}
    records = list(PRICE.finditer(html))
    for match, following in zip(records, records[1:] + [None]):
        code = CODE.search(html, match.end())
        address = ADDRESS.search(html, code.end(), following.start() if following else len(html)) if code else None
        if address:
            addresses[code.group(1)] = address.group(1)
    return addresses


def parse_areas(html: str) -> dict[str, str]:
    """The apartment's total area in square metres, for the records that have one.

    A record's areaTotal follows its price and precedes its code, like its storeys.
    """
    areas: dict[str, str] = {}
    for match in PRICE.finditer(html):
        code = CODE.search(html, match.end())
        area = AREA.search(html, match.end(), code.end()) if code else None
        if area:
            areas[code.group(1)] = area.group(1)
    return areas


def parse_attributes(html: str) -> dict[str, dict[str, str]]:
    """The area, floor and address of each listing record that has them, by ID as {name: value}."""
    attributes: dict[str, dict[str, str]] = {}
    for name, values in (("area", parse_areas(html)), ("floor", parse_floors(html)), ("address", parse_addresses(html))):
        for listing_id, value in values.items():
            attributes.setdefault(listing_id, {})[name] = value
    return attributes


def fetch_listings() -> tuple[dict[str, str], dict[str, tuple[str, str]], dict[str, dict[str, str]]]:
    contact_listings: dict[str, str] = {}
    prices: dict[str, tuple[str, str]] = {}
    attributes: dict[str, dict[str, str]] = {}
    for url in PAGE_URLS:
        response = httpx.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; Flatbot/1.0)"},
            timeout=30,
        )
        response.raise_for_status()
        page_listings, page_prices, page_attributes = parse_page(response.text)
        contact_listings.update(page_listings)
        prices.update(page_prices)
        attributes.update(page_attributes)
    return contact_listings, prices, attributes
