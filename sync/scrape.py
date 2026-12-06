"""Read every Bellhaven location from the website.

The crawl follows every internal link, starting at the home page, and keeps
each page that is a community detail page. It does not rely on the directory
alone, because a location can be linked from somewhere else on the site.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import config

DETAIL_PATH = re.compile(r"^/communities/[a-z0-9-]+$")
NOT_THE_WEBSITE = ("/api", "/crm")
CITY_STATE_ZIP = re.compile(r"^(?P<city>.+),\s*(?P<state>[A-Z]{2})\s+(?P<zip>\d{5})$")
MAX_PAGES = 300


class ScrapeError(Exception):
    """The website could not be read well enough to trust the result."""


@dataclass
class Location:
    url: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care_offerings: list[str]
    administrator: str
    phone: str


def crawl(site_base: str) -> dict[str, str]:
    """Return {path: html} for every page reachable from the home page."""
    session = requests.Session()
    session.headers["User-Agent"] = "bellhaven-sync/0.1"
    host = urlparse(site_base).netloc
    pages: dict[str, str] = {}
    queue = ["/"]
    while queue:
        path = queue.pop(0)
        if path in pages:
            continue
        if len(pages) >= MAX_PAGES:
            raise ScrapeError(f"More than {MAX_PAGES} pages; the crawl is not where we expect.")
        response = session.get(site_base + path, timeout=30)
        if response.status_code != 200:
            raise ScrapeError(f"{path} returned HTTP {response.status_code}")
        pages[path] = response.text
        for link in BeautifulSoup(response.text, "html.parser").find_all("a", href=True):
            target = urlparse(urljoin(site_base + path, link["href"]))
            if target.netloc != host or target.path.startswith(NOT_THE_WEBSITE):
                continue
            next_path = target.path + (f"?{target.query}" if target.query else "")
            if next_path not in pages and next_path not in queue:
                queue.append(next_path)
    return pages


def parse_location(url: str, html: str) -> Location:
    """Read one community detail page. Any missing field is an error, not a blank."""
    soup = BeautifulSoup(html, "html.parser")
    fields = {dt.get_text(strip=True): dt.find_next_sibling("dd") for dt in soup.select("dl.detail dt")}
    heading = soup.select_one(".wrap h1")
    address = fields.get("Address")
    if not heading or not address:
        raise ScrapeError(f"{url}: no name or address on the page")
    lines = [line.strip() for line in address.get_text("\n").split("\n") if line.strip()]
    place = CITY_STATE_ZIP.match(lines[-1]) if len(lines) >= 2 else None
    if not place:
        raise ScrapeError(f"{url}: cannot read the address {lines!r}")
    care = fields.get("Care Offerings")
    offerings = [badge.get_text(strip=True) for badge in care.select(".badge")] if care else []
    if not offerings:
        raise ScrapeError(f"{url}: no care offerings on the page")

    def text(label: str) -> str:
        return fields[label].get_text(strip=True) if fields.get(label) else ""

    return Location(
        url=url,
        name=heading.get_text(strip=True),
        street=" ".join(lines[:-1]),
        city=place["city"],
        state=place["state"],
        zip=place["zip"],
        care_offerings=offerings,
        administrator=text("Administrator"),
        phone=text("Phone"),
    )


def scrape(site_base: str | None = None) -> list[Location]:
    site_base = site_base or config.SITE_BASE
    pages = crawl(site_base)
    locations = [
        parse_location(site_base + path, html)
        for path, html in pages.items()
        if DETAIL_PATH.match(path)
    ]
    return sorted(locations, key=lambda loc: loc.name)


def check_against_last_run(count: int, last_good_count: int | None) -> None:
    """Scrape guard. A half-loaded site must not look like closed facilities."""
    if count == 0:
        raise ScrapeError("The website returned no locations.")
    if last_good_count and count < last_good_count * config.MIN_SHARE_OF_LAST_RUN:
        raise ScrapeError(
            f"Only {count} locations found; the last good run had {last_good_count}. "
            "Stopping before anything is proposed."
        )


if __name__ == "__main__":
    found = scrape()
    config.DATA_DIR.mkdir(exist_ok=True)
    (config.DATA_DIR / "locations.json").write_text(json.dumps([asdict(loc) for loc in found], indent=2))
    for loc in found:
        print(f"{loc.name:<50} {loc.street:<28} {loc.city}, {loc.state} {loc.zip}  {' + '.join(loc.care_offerings)}")
    print(f"\n{len(found)} locations")
