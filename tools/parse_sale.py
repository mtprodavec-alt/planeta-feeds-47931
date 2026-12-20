"""Scrape Planeta's sale section (https://planeta-shop.com.ua/rasprodazha).

    python tools/parse_sale.py out.json [cache_dir]

Writes one record per product card:
    {"url", "title", "origin": old price, "sale": sale price,
     "codes": model codes from the card (variant numbers), "prices": variant sale prices}
sync.py matches the model and original retail price and applies the discount to wholesale.
"""
import html
import json
import re
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen

BASE = "https://planeta-shop.com.ua/rasprodazha"
STEP = 23  # products per page; the site pages with ?per_page=<offset>
CARD_SPLIT = re.compile(r'<article class="product-cut\b')
TITLE = re.compile(r'class="product-cut__title-link"\s+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
OLD = re.compile(r'product-price__old-value"[^>]*>([^<]*)<')
MAIN = re.compile(r'product-price__main-value"[^>]*>([^<]*)<(?:/span><span class="product-price__main-coins"[^>]*>([^<]*)<)?')
NUMBER = re.compile(r'data-product-variant--number="([^"]*)"')
VPRICE = re.compile(r'data-product-variant--price="([^"]*)"')
VARIANT = re.compile(r'<(?:option|input)\b[^>]*data-product-variant--id="[^"]+"[^>]*>', re.S)
FIELDS = re.compile(r'data-product-variant--([\w-]+)="([^"]*)"')


def fetch(offset, cache):
    path = Path(cache) / f"p{offset}.html" if cache else None
    if path and path.exists():
        return path.read_text(encoding="utf-8", errors="replace")
    url = BASE if offset == 0 else f"{BASE}?per_page={offset}"
    for attempt in range(3):
        try:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0 (feed-sync)"})
            with urlopen(req, timeout=120) as r:
                text = r.read().decode("utf-8", errors="replace")
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(10)
    if path:
        path.write_text(text, encoding="utf-8")
    return text


def num(s, coins=""):
    s = html.unescape(s or "").replace("\xa0", "").replace(" ", "").replace(",", ".")
    c = html.unescape(coins or "").replace(",", "").replace(".", "").strip()
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        return None
    return float(s) + (float("0." + c) if c.isdigit() else 0)


def parse(text):
    cards = []
    for chunk in CARD_SPLIT.split(text)[1:]:
        t = TITLE.search(chunk)
        old, main = OLD.search(chunk), MAIN.search(chunk)
        if not (t and old and main):
            continue
        origin, sale = num(old.group(1)), num(main.group(1), main.group(2))
        if not origin or not sale or sale >= origin:
            continue
        title = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", t.group(2)))).strip()
        codes = sorted({html.unescape(c).strip() for c in NUMBER.findall(chunk) if c.strip()})
        # The displayed card price must be common to every listed size / colour.
        # Planeta stores the cents separately, including on half-hryvnia offers.
        variants = [dict(FIELDS.findall(tag)) for tag in VARIANT.findall(chunk)]
        if len(variants) != len(VPRICE.findall(chunk)):
            raise ValueError("Unrecognised sale variant format")
        # Colour radio buttons expose only the integer part of each price.
        if variants and all("coins" not in v and "origin-val" not in v for v in variants):
            if any(num(v["price"]) != int(sale) for v in variants):
                continue
            variants = []
        prices = sorted({num(v["price"], v.get("coins")) for v in variants})
        origins = {num(v.get("origin-val"), v.get("origin-coins")) for v in variants}
        if variants and (prices != [sale] or origins != {origin}):
            continue
        cards.append({"url": t.group(1), "title": title, "origin": origin, "sale": sale,
                      "codes": codes, "prices": prices})
    return cards


def collect(get, previous_count=0):
    first = get(0)
    offsets = [int(x) for x in re.findall(r"rasprodazha\?per_page=(\d+)", first)]
    last = max(offsets) if offsets else 0
    if last % STEP or last > 1000 * STEP:
        raise ValueError("Invalid sale pagination")
    seen = {}
    for offset in range(0, last + STEP, STEP):
        page = get(offset) if offset else first
        total = len(CARD_SPLIT.findall(page))
        batch = parse(page)
        if not total or (offset < last and total != STEP) or len(batch) < 0.8 * total:
            raise ValueError(f"Incomplete sale page at offset {offset}")
        before = len(seen)
        for card in batch:
            if seen.setdefault(card["url"], card) != card:
                raise ValueError("Conflicting sale prices on different pages")
        if len(seen) == before:
            raise ValueError("Repeated sale page")
    if len(seen) < max(1, previous_count * .8):
        raise ValueError("Unconfirmed drop in sale coverage")
    return list(seen.values()), last // STEP + 1


def main(dest, cache=None):
    if cache:
        Path(cache).mkdir(parents=True, exist_ok=True)
    def get(offset):
        if offset and not cache:
            time.sleep(1)
        return fetch(offset, cache)
    previous = Path("prev_sale.json")
    count = len(json.loads(previous.read_text(encoding="utf-8"))) if previous.exists() else 0
    unique, pages = collect(get, count)
    Path(dest).write_text(json.dumps(unique, ensure_ascii=False), encoding="utf-8")
    print(f"pages: {pages}, sale cards: {len(unique)}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
