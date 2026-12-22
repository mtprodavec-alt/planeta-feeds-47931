"""Carry forward only known seller offers that vanished from all seven valid feeds."""
import csv
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

CATALOG = Path(__file__).resolve().parent / "config" / "previous_47931.csv"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def checked_inputs(previous, current, names, max_drop):
    for bundle in (previous, current):
        require(set(bundle) == set(names), "All seven Planeta feeds required")
        for r in bundle.values():
            require(type(r.get("offers")) is int and r["offers"] > 0, "Missing feed quantity")
    for key, new in current.items():
        prev = previous[key]
        require(new["offers"] >= prev["offers"] * (1 - max_drop), "Large supplier drop")
        require(datetime.fromisoformat(new["date"]) >= datetime.fromisoformat(prev["date"]),
                "Supplier snapshot went backwards")


def seed(file=CATALOG):
    """Once verified in the seller catalog and a historical supplier export, before this fix."""
    with file.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    require(len({r["offer"] for r in rows}) == len({r["article"] for r in rows}) == len(rows),
            "Ambiguous prior offer")
    return {r["offer"]: r for r in rows}


def key(oid, article, store, generated):
    if article.startswith("JUK-") and generated(article[4:]) == oid:
        return "generated"
    if (oid, article) in store:
        return "store"
    return ""


def absent(oid, article, supplier):
    # Filtering a present item due to a price, photo or mapping issue is NOT proof of absence.
    candidates = {oid, article}
    if article.startswith("JUK-"):
        candidates.add(article[4:])
    return candidates.isdisjoint(supplier)


def compact(info, quantity):
    from sync import offer_xml
    price, old = Decimal(info["price"]), Decimal(info.get("old") or "0")
    require(price.is_finite() and price > 0 and old.is_finite() and (not old or old > price),
            "No confirmed previous price")
    require(info["category"] and info["name"] and info["article"], "Missing historical offer data")
    require(type(quantity) is int and 0 <= quantity <= 100000, "Bad stock")
    product = dict(category=info["category"], available=quantity > 0, qty=quantity,
                   brand=info["vendor"], params=[], name_ua=info["name"], name_ru=info["name"],
                   pictures=[info["photo"]] if info.get("photo") else [])
    return info["category"], offer_xml(info["offer"], product, price, info["article"],
                                       full=False, price_old=old or None)


def restore(previous_xml, previous_report, feeds, supplier, store_rows, stock, generated_rows, new_ids,
            *, initial=CATALOG, minimum=32000):
    """A disappeared offer keeps its published id, article and retail price until its return."""
    from sync import FEEDS, MAX_DROP, new_offer_id
    from refresh_stock import read_feed
    if not previous_xml.exists() and not previous_report:
        return {}
    checked_inputs(previous_report["feeds"], feeds, FEEDS, MAX_DROP)
    prior = read_feed(previous_xml, previous_report, minimum, {})
    store = {(r["offer_id"], r["article"]) for r in store_rows}
    current = {}
    for group in (stock, generated_rows):
        for _, block in group:
            offer = ET.fromstring(block)
            oid, sku = offer.get("id"), offer.findtext("article")
            require(oid and sku and oid not in current and (oid not in prior or prior[oid][0] == sku),
                    "Seller offer changed identity or duplicated")
            current[oid] = sku
    require(len(current.keys() & prior.keys()) >= max(minimum, .9 * len(prior)), "Missing prior offers")
    counts = Counter(v[0] for v in prior.values())
    present = set(current.values())
    historical = seed(initial)
    for oid, old in historical.items():
        require((oid not in prior or prior[oid][0] == old["article"])
                and (oid not in current or current[oid] == old["article"]), "Historical identity changed")
    # Recover missing offers from the last valid generation, including before the daily full build.
    pending = {oid for oid, (sku, _) in prior.items() if oid not in current and sku not in present
               and counts[sku] == 1 and absent(oid, sku, supplier) and key(oid, sku, store, new_offer_id)}
    candidates = {}
    if pending:
        for _, offer in ET.iterparse(previous_xml):
            if offer.tag != "offer":
                continue
            oid = offer.get("id")
            if oid in pending:
                candidates[oid] = dict(offer=oid, article=offer.findtext("article"),
                        category=offer.findtext("categoryId"), name=offer.findtext("name_ua") or offer.findtext("name"),
                        price=offer.findtext("price"), old=offer.findtext("price_old"),
                        vendor=offer.findtext("vendor") or "", photo=offer.findtext("picture") or "")
            offer.clear()
        require(candidates.keys() == pending, "Missing previous offer records")
    inherited = {oid: rec for oid, rec in historical.items() if oid not in prior and oid not in current
                 and rec["article"] not in present and not counts[rec["article"]]
                 and absent(oid, rec["article"], supplier)}
    candidates.update(inherited)
    require(len({r["article"] for r in candidates.values()}) == len(candidates), "Duplicate prior article")
    require(sum(prior[o][1] > 0 for o in pending) + len(inherited) <= max(1, .10 * len(prior)),
            "Large loss of confirmed supplier stock")
    for oid, rec in sorted(candidates.items()):
        kind = key(oid, rec["article"], store, new_offer_id)
        require(kind, "Unconfirmed offer")
        (stock if kind == "store" else generated_rows).append(compact(rec, 0))
        if kind == "generated":
            new_ids.append(oid)
    return dict(zero_absent=len(candidates), prior_zero=sum(prior[o][1] == 0 for o in pending),
                from_archive=len(inherited))
