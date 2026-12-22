"""Planeta -> PriceCreator (store 47931 «Червоний жук») feed builder.

1. Downloads the 7 Planeta feeds (token from env PLANETA_FEED_TOKEN).
2. Validates them; any failure aborts the run, so yesterday's published feed stays.
3. Merges them into one set of offers keyed by Planeta vendorCode.
4. Keeps existing OFFERIDs and uses stable IDs for new offers in site/feed.xml.
5. Intraday builds update only prices and stock of known offers before publication.

Price = (wholesale x k + 30 + Smart) / (0.75 - commission), rounded up,
never below the current store price (see pricing.py).
"""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape, quoteattr

from pricing import selling_price
from tariffs import CHARGE_FACTOR, bands, load_tariffs

FEEDS = (
    "Planeta_Sport", "Planeta_Trenirovki", "Planeta_Edinoborstva",
    "Planeta_Odezhda-i-Obuv", "Planeta_Turizm-i-Otdyh",
    "Planeta_Komandnye-vidy-sporta", "Planeta_Dlya-vseh-vidov-sporta",
)
URL = "https://planeta-shop.com.ua/mod_user_xml_link/download_feed?"
ROOT = Path(__file__).resolve().parent
MAX_DROP = 0.20            # abort if a feed shrinks by more than 20% vs last run
MAX_FEED_BYTES = 95 * 2**20  # GitHub Pages: keep the single feed under 100 MB
KYIV = timezone(timedelta(hours=2))


# ---------- download & parse ----------

def download(folder):
    token = os.environ.get("PLANETA_FEED_TOKEN")
    if not token:
        sys.exit("PLANETA_FEED_TOKEN is not set")
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in FEEDS:
        path = folder / f"{name}.xml"
        url = URL + urlencode({"file": path.name, "token": token})
        for attempt in range(3):
            try:
                req = Request(url, headers={"User-Agent": "feed-sync/1.0"})
                with urlopen(req, timeout=300) as r, open(path, "wb") as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                break
            except OSError as e:
                if attempt == 2:
                    sys.exit(f"Download failed: {name}: {e.__class__.__name__}")
                time.sleep(30)
        print(f"downloaded {name}: {path.stat().st_size} bytes")
        paths.append(path)
    return paths


def text(el, tag):
    v = el.findtext(tag)
    return v.strip() if v else ""


def parse_param(p):
    name = (p.get("nameUA") or p.get("name") or "").strip()
    ua, ru = text(p, "valueUA"), text(p, "value")
    if not ua and not ru and p.text and p.text.strip():
        ua = ru = p.text.strip()
    return name, (p.get("name") or "").strip(), ua or ru, ru or ua


def supplier_stock(el):
    available = el.get("available")
    qty = text(el, "quantity_in_stock")
    if available == "false":
        return 0
    if available != "true" or not qty or not qty.isascii() or not qty.isdigit() or int(qty) > 100000:
        raise ValueError("Missing or invalid availability/quantity in supplier feed")
    return int(qty)


def parse_feed(path):
    root_date, cats, offers = None, {}, []
    for ev, el in ET.iterparse(path, events=("start", "end")):
        if ev == "start":
            if el.tag == "yml_catalog":
                root_date = el.get("date")
            continue
        if el.tag == "category" and el.get("id"):
            cats[el.get("id")] = (text(el, "nameUA") or text(el, "name"), el.get("parentId"))
        elif el.tag == "offer":
            costs = [text(p, "value") for p in el.findall("./prices/price") if text(p, "quantity") == "1"]
            params, seen = [], set()
            for p in el.findall("param"):
                name, name_ru, ua, ru = parse_param(p)
                if name and ua and name.casefold() not in seen:
                    seen.add(name.casefold())
                    params.append((name, name_ru, ua, ru))
            brand = next((ua for n, _, ua, _ in params if n.casefold() == "бренд"), "")
            offers.append({
                "sku": text(el, "vendorCode") or el.get("id", ""),
                "available": el.get("available") == "true",
                "qty": supplier_stock(el),
                "cost": D(costs[0]) if len(costs) == 1 else None,
                "retail": D(text(el, "price") or 0),
                "category": text(el, "categoryId"),
                "pictures": [p.text.strip() for p in el.findall("picture") if p.text and p.text.strip()],
                "name_ru": text(el, "name"), "name_ua": text(el, "nameUA"),
                "desc_ru": text(el, "description"), "desc_ua": text(el, "descriptionUA"),
                "brand": brand, "params": params, "feed": path.stem,
            })
            el.clear()
    if not offers:
        raise ValueError(f"empty feed {path.name}")
    return root_date, cats, offers


# ---------- pricing ----------

class Commission:
    def __init__(self, tariffs, store):
        self.tariffs = tariffs
        by_cat = defaultdict(list)
        for s in store.values():
            if s["commission"]:
                by_cat[s["rz_category"]].append(D(s["commission"]) * CHARGE_FACTOR)
        self.rz_max = {c: max(v) for c, v in by_cat.items()}
        self.planeta_max = {}
        observed = [r for v in by_cat.values() for r in v]
        self.global_max = max(observed) if observed else D("27") * CHARGE_FACTOR

    def learn_planeta(self, matched):
        acc = defaultdict(list)
        for offer, s, sched in matched:
            acc[offer["category"]].append(max(r for _, _, r in sched))
        self.planeta_max = {c: max(v) for c, v in acc.items()}

    def for_store(self, s, brand):
        cat = s["rz_category"]
        if cat in self.tariffs:
            try:
                return bands(self.tariffs[cat], brand), "tariff"
            except ValueError:
                pass
        if s["commission"]:
            return [(0, None, D(s["commission"]) * CHARGE_FACTOR)], "api"
        if cat in self.rz_max:
            return [(0, None, self.rz_max[cat])], "category_max"
        return [(0, None, self.global_max)], "global_max"

    def for_new(self, offer):
        if offer["category"] in self.planeta_max:
            return [(0, None, self.planeta_max[offer["category"]])], "planeta_category_max"
        return [(0, None, self.global_max)], "global_max"


# ---------- XML output ----------

SPACES = re.compile(r"\s+")


def cdata(s):
    s = SPACES.sub(" ", s).strip()
    return "<![CDATA[" + s.replace("]]>", "]]]]><![CDATA[>") + "]]>"


CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def offer_xml(oid, o, price, article, full=True, price_old=None):
    qty = o["qty"] if o["available"] else 0
    avail = "true" if qty > 0 else "false"
    out = [f'<offer id={quoteattr(oid)} available="{avail}">', f"<price>{price}</price>"]
    # PriceCreator's update zeroes the strikethrough price when the feed has none,
    # so pass the cabinet's current one through while it is still above the price.
    if price_old is not None and price_old > price:
        out.append(f"<price_old>{price_old}</price_old>")
    out += ["<currencyId>UAH</currencyId>",
           f"<categoryId>{escape(o['category'])}</categoryId>",
           f"<stock_quantity>{qty}</stock_quantity>"]
    for p in o["pictures"][:15]:
        out.append(f"<picture>{escape(p)}</picture>")
    out += [f"<vendor>{escape(o['brand'] or 'Planeta')}</vendor>",
            f"<article>{escape(article)}</article>",
            f"<name>{escape(o['name_ru'] or o['name_ua'])}</name>",
            f"<name_ua>{escape(o['name_ua'] or o['name_ru'])}</name_ua>"]
    if full:
        out += [f"<description>{cdata(o['desc_ru'] or o['desc_ua'] or o['name_ru'])}</description>",
                f"<description_ua>{cdata(o['desc_ua'] or o['desc_ru'] or o['name_ua'])}</description_ua>"]
    else:
        # Existing cards: PriceCreator takes the description only on first import,
        # so a short one keeps the single feed small and leaves manual edits alone.
        out += [f"<description>{cdata(o['name_ru'] or o['name_ua'])}</description>",
                f"<description_ua>{cdata(o['name_ua'] or o['name_ru'])}</description_ua>"]
    for name, _, ua, ru in o["params"]:
        if name.casefold() == "бренд":
            continue
        out.append(f"<param name={quoteattr(name)}>{escape(ua)}</param>")
    out.append("</offer>")
    return CTRL.sub("", "".join(out)) + "\n"


def write_feed(path, cats, offers_xml, now):
    head = ['<?xml version="1.0" encoding="UTF-8"?>\n',
            f'<yml_catalog date="{now:%Y-%m-%d %H:%M}"><shop>',
            "<name>Червоний жук</name><company>Червоний жук</company>",
            '<currencies><currency id="UAH" rate="1"/></currencies><categories>\n']
    used = {c for c, _ in offers_xml}
    for cid in sorted(used):
        name, parent = cats.get(cid, (cid, None))
        attr = f" parentId={quoteattr(parent)}" if parent and parent in used else ""
        head.append(f"<category id={quoteattr(cid)}{attr}>{escape(name)}</category>\n")
    head.append("</categories><offers>\n")
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(head)
        f.writelines(x for _, x in offers_xml)
        f.write("</offers></shop></yml_catalog>\n")
    os.replace(tmp, path)


def write_split(site, base, cats, offers_xml, now):
    chunks, cur, size = [], [], 0
    for item in offers_xml:
        n = len(item[1].encode())
        if cur and size + n > SPLIT_BYTES:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(item)
        size += n
    if cur or not chunks:
        chunks.append(cur)
    names = [f"{base}.xml"] if len(chunks) == 1 else [f"{base}-{i}.xml" for i in range(1, len(chunks) + 1)]
    for name, chunk in zip(names, chunks):
        write_feed(site / name, cats, chunk, now)
    return names


VARIANT_PARAMS = ("колір", "розмір", "цвет", "размер")


def unique_name(o, names):
    """Rozetka rejects identical names in one feed: append colour/size (or sku)."""
    if names[o["name_ru"] or o["name_ua"]] <= 1:
        return o
    ua = [u for n, _, u, _ in o["params"] if n.casefold() in VARIANT_PARAMS]
    ru = [r for n, nr, _, r in o["params"] if n.casefold() in VARIANT_PARAMS or nr.casefold() in VARIANT_PARAMS]
    return {**o, "name_ru": f"{o['name_ru']} {' '.join(ru) or o['sku']}".strip(),
            "name_ua": f"{o['name_ua']} {' '.join(ua) or o['sku']}".strip()}


CODE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-./]*[A-Za-z0-9]|[A-Za-z0-9]")


def sale_costs(merged, cards):
    """Map vendorCode -> purchase cost while the item is on Planeta's sale page.

    A sale card is matched to feed offers by model code (the part of vendorCode
    before the first "_"): codes from the card's variants, else codes that appear
    as words in its title. Only offers whose feed retail price equals the card's
    old price are taken. The public page shows retail prices only; the wholesale
    price gets the same discount (e.g. retail 1320 -> 660, wholesale 880 -> 440),
    so the cost is the feed wholesale x (sale / old).
    """
    by_model = defaultdict(list)
    for sku, o in merged.items():
        model = sku.split("_", 1)[0].upper()
        if len(model) >= 3:
            by_model[model].append(sku)
        # An underscore can also denote a decimal, e.g. a 1.5 litre bottle.
        if "_" in sku:
            by_model[sku.upper()].append(sku)
    costs, stats, conflicts = {}, Counter(), set()
    for card in cards:
        origin, sale = D(str(card["origin"])), D(str(card["sale"]))
        if not 0 < sale < origin:
            raise ValueError("Invalid promotion")
        models = {c.upper() for c in card.get("codes", []) if c.upper() in by_model}
        if not card.get("codes"):
            tokens = {t.upper() for t in CODE_TOKEN.findall(card.get("title", ""))}
            models = {t for t in tokens if t in by_model and any(ch.isdigit() for ch in t)}
        if len(models) > 1 or len(set(card.get("codes", []))) > 1:
            stats["sale card: ambiguous model"] += 1
            continue
        if not models:
            stats["sale card: no matching model in feed"] += 1
            continue
        hits = 0
        for model in models:
            for sku in by_model[model]:
                retail, wholesale = merged[sku]["retail"], merged[sku]["cost"]
                if wholesale and retail > 0 and abs(retail - origin) <= 1:
                    value = (wholesale * sale / origin).quantize(D("0.01"))
                    if costs.setdefault(sku, value) != value:
                        conflicts.add(sku)
                    hits += 1
        stats["sale card: matched" if hits else "sale card: old price differs from feed"] += 1
    for sku in conflicts:
        del costs[sku]
    stats["sale offers with conflicting discounts"] = len(conflicts)
    stats["sale offers"] = len(costs)
    return costs, stats


def new_offer_id(sku):
    return "JUK" + hashlib.sha1(sku.encode("utf-8")).hexdigest()[:10].upper()


# Already exists in PriceCreator 47931. A missing source row is otherwise ignored.
ABSENT_SKU = "IG-9905"


def price_history(path):
    """Price evidence for JUK offers not yet present in the original store export."""
    if not path.exists():
        return {}
    # These offers were already discounted in the 47931 export. Discard their
    # first calculated reference until a prior regular selling price is seen.
    no_reference = {"JUKD4D8F4E5A3", "JUKAD0EB4E0D2", "JUK3A5560EDBE", "JUK943EA8AFCA"}
    evidence = {}
    first_reference = False
    for event, el in ET.iterparse(path, events=("start", "end")):
        if event == "start" and el.tag == "yml_catalog":
            first_reference = el.get("date") in ("2026-12-20 21:29", "2026-12-20 21:46")
        elif event == "end" and el.tag == "offer":
            oid = el.get("id", "")
            if oid.startswith("JUK"):
                key = (oid, text(el, "article"))
                values = {D(text(el, "price"))}
                if text(el, "price_old") and not (first_reference and oid in no_reference):
                    values.add(D(text(el, "price_old")))
                evidence[key] = values
            el.clear()
    if el.findtext("shop/name") != "Червоний жук":
        raise ValueError("Wrong reference store")
    return evidence


def missing_clock(merged, store, used_ids):
    """Zero only the approved card while its exact supplier SKU is missing."""
    sku = ABSENT_SKU
    if sku in merged:
        return None
    card = store.get(sku, {})
    if card.get("offer_id") != sku or card.get("article") != sku or sku in used_ids:
        raise ValueError("Unexpected clock identity")
    price, reference = D(card["price"]), D(card["price_old"])
    if (price, reference) != (D(1569), D("2510.4")):
        raise ValueError("Review changed clock prices before a stock-only override")
    o = dict(category="10662", available=False, qty=0, brand="Zelart", params=[],
             name_ru="Шахматные часы Zelart IG-9905 черный",
             name_ua="Шахові годинники Zelart IG-9905 чорний",
             pictures=["https://content2.rozetka.com.ua/goods/images/original/294635162.jpg"])
    return o["category"], offer_xml(sku, o, price, sku, full=False, price_old=reference)


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--feeds", type=Path, help="folder with already downloaded feeds")
    ap.add_argument("--site", type=Path, default=ROOT / "site")
    ap.add_argument("--state", type=Path, default=ROOT / "state.json",
                    help="previous run counts, used for the shrink check")
    ap.add_argument("--sale", type=Path, help="sale.json from tools/parse_sale.py")
    ap.add_argument("--previous", type=Path, default=ROOT / "before.xml")
    a = ap.parse_args()

    paths = [a.feeds / f"{n}.xml" for n in FEEDS] if a.feeds else download(ROOT / ".feeds")
    try:  # previous report.json (the workflow fetches it from the live site)
        prev = json.loads(a.state.read_text(encoding="utf-8")) if a.state.exists() else {}
    except ValueError:
        prev = {}
    cats, merged, feed_info, conflicts = {}, {}, {}, 0
    for path in paths:
        date, c, offers = parse_feed(path)
        before = prev.get("feeds", {}).get(path.stem, {}).get("offers")
        if before and len(offers) < before * (1 - MAX_DROP):
            sys.exit(f"{path.stem}: {len(offers)} offers vs {before} last run, aborting")
        feed_info[path.stem] = {"date": date, "offers": len(offers)}
        cats.update(c)
        for o in offers:
            if o["sku"] in merged:
                conflicts += 1
                continue
            merged[o["sku"]] = o
        print(f"{path.stem}: {len(offers)} offers, feed date {date}")

    with open(ROOT / "config" / "store.csv", encoding="utf-8") as f:
        store_rows = list(csv.DictReader(f))
    store = {}
    for r in store_rows:  # some cards carry the Planeta code as OFFERID only
        store.setdefault(r["offer_id"], r)
    for r in store_rows:  # cards we created earlier carry article JUK-<vendorCode>
        if r["article"].startswith("JUK-"):
            store.setdefault(r["article"][4:], r)
    store.update({r["article"]: r for r in store_rows})
    store_ids = {r["offer_id"] for r in store_rows}
    amb_path = ROOT / "config" / "ambiguous_articles.txt"
    ambiguous = set(amb_path.read_text(encoding="utf-8").split("\n")) if amb_path.exists() else set()
    ambiguous |= {a[4:] for a in ambiguous if a.startswith("JUK-")}
    ambiguous.discard("")
    comm = Commission(load_tariffs(ROOT / "config" / "tariff.xlsx"), {r["offer_id"]: r for r in store_rows})

    stats, sources = Counter(), Counter()
    # Items on Planeta's sale page: cost = wholesale x retail sale ratio, price by the formula
    # without the "never below the current price" floor, old price = our current one.
    sale = {}
    if a.sale and a.sale.exists():
        sale, sale_stats = sale_costs(merged, json.loads(a.sale.read_text(encoding="utf-8")))
        stats.update(sale_stats)
    stock_xml, new_candidates, matched, used_ids = [], [], [], set()
    names = Counter(o["name_ru"] or o["name_ua"] for o in merged.values())
    for sku, o in sorted(merged.items()):
        if o["cost"] is None or o["cost"] <= 0:
            stats["skip: no wholesale price"] += 1
            continue
        s = store.get(sku)
        if not s and sku in ambiguous:
            stats["skip: several store cards share this article"] += 1
            continue
        if s and s["offer_id"] in used_ids:
            stats["skip: store card already matched to another supplier code"] += 1
            continue
        if s:
            used_ids.add(s["offer_id"])
            sched, src = comm.for_store(s, o["brand"])
            matched.append((o, s, sched))
            current = D(s["price"] or 0)
            old = D(s["price_old"]) if s.get("price_old") else None
            sources[src] += 1
            regular = selling_price(o["cost"], current, sched)  # the usual price
            if sku in sale:
                price = selling_price(sale[sku], 0, sched)
                if price < regular:
                    old = max(regular, old or 0)  # the price it sold at before the sale
                    stats["sale: price lowered"] += 1
                else:
                    price = regular
                    stats["sale: no lower than usual price"] += 1
            else:
                price = regular
                stats["price raised" if price > current else "price kept"] += 1
            if old is not None and old > price:
                stats["price_old kept"] += 1
            stock_xml.append((o["category"], offer_xml(s["offer_id"], unique_name(o, names), price,
                                                       s["article"], full=False, price_old=old)))
        else:
            new_candidates.append(o)
    comm.learn_planeta(matched)
    hold = missing_clock(merged, store, used_ids)
    if hold:
        if hold[0] not in cats:
            raise ValueError("Missing supplier chess category")
        stock_xml.append(hold)
        stats["existing cards zeroed while absent"] += 1

    history = price_history(a.previous)
    new_xml, new_ids = [], []
    for o in new_candidates:
        if not o["pictures"]:
            stats["new skipped: no picture"] += 1
            continue
        oid = new_offer_id(o["sku"])
        if oid in store_ids:
            stats["new skipped: id collision"] += 1
            continue
        o = unique_name(o, names)
        sched, src = comm.for_new(o)
        sources["new:" + src] += 1
        price = selling_price(sale.get(o["sku"], o["cost"]), 0, sched)
        regular = None
        if o["sku"] in sale:
            regular = selling_price(o["cost"], 0, sched)
            stats["sale: new item at sale cost"] += price < regular
            if regular not in history.get((oid, "JUK-" + o["sku"]), ()):
                regular = None
                stats["sale: no verified reference"] += 1
        new_xml.append((o["category"], offer_xml(oid, o, price, "JUK-" + o["sku"], price_old=regular)))
        new_ids.append(oid)

    from continuity import restore
    continuity = restore(a.previous, prev, feed_info, merged, store_rows, stock_xml, new_xml, new_ids)
    a.site.mkdir(parents=True, exist_ok=True)
    now = datetime.now(KYIV)
    # One feed for both jobs: PriceCreator auto-update refreshes price/stock of
    # existing offers, a (re)import of the same URL adds the new ones.
    feed_path = a.site / "feed.xml"
    write_feed(feed_path, cats, stock_xml + new_xml, now)
    size = feed_path.stat().st_size
    if size > MAX_FEED_BYTES:
        sys.exit(f"feed.xml is {size / 2**20:.0f} MB, over the {MAX_FEED_BYTES / 2**20:.0f} MB limit")
    new_files = []
    missing = len(store_rows) - len(stock_xml)
    report = {
        "generated": now.isoformat(timespec="minutes"),
        "feeds": feed_info, "supplier_offers": len(merged), "duplicates_across_feeds": conflicts,
        "store_items": len(store_rows), "store_matched": len(stock_xml), "store_not_in_feeds": missing,
        "new_items": len(new_xml), "feed_mb": round(size / 2**20, 1), "files": ["feed.xml", *new_files],
        "stats": dict(stats), "commission_source": dict(sources), "continuity": continuity,
    }
    (a.site / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    # Offer ids that are not in the store snapshot; the workflow compares this list
    # with the previous run's to decide whether PriceCreator must import new cards.
    (a.site / "new_ids.txt").write_text("\n".join(sorted(new_ids)) + "\n", encoding="utf-8")
    (a.site / "index.html").write_text(
        "<!doctype html><meta charset=utf-8><title>Feeds 47931</title><ul>"
        + "".join(f'<li><a href="{n}">{n}</a></li>' for n in report["files"] + ["report.json"])
        + "</ul>", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
