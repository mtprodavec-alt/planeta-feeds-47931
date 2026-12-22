"""Apply stock and optionally pricing to existing offers, preserving all other fields."""
import json
import re
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sync import FEEDS, MAX_FEED_BYTES, ABSENT_SKU


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read_feed(path, report, minimum, prices=None):
    require(set(report["feeds"]) == set(FEEDS) and
            all(v["offers"] > 0 for v in report["feeds"].values()), "Seven complete feeds required")
    require(0 < path.stat().st_size <= MAX_FEED_BYTES, "Feed outside the safe size range")
    result = {}
    generated = datetime.fromisoformat(report["generated"])
    require(generated.tzinfo is not None, "Feed timestamp has no timezone")
    for _, el in ET.iterparse(path):
        if el.tag == "offer":
            oid, article = el.get("id"), el.findtext("article")
            raw = el.findtext("stock_quantity", "")
            require(oid and article and oid not in result, "Missing or duplicate identity")
            require(raw.isascii() and raw.isdigit() and int(raw) <= 100000 and
                    el.get("available") == ("true" if int(raw) else "false"), "Invalid stock")
            result[oid] = (article, int(raw))
            if prices is not None:
                price, reference = el.findtext("price"), el.findtext("price_old")
                require(len(el.findall("price")) == 1 and len(el.findall("price_old")) <= 1
                        and all(re.fullmatch(r"\d+(?:\.\d+)?", x or "") and Decimal(x) > 0
                                for x in ([price, reference] if reference is not None else [price]))
                        and (reference is None or Decimal(reference) > Decimal(price)), "Invalid prices")
                prices[oid] = (price, reference)
            el.clear()
    require(el.tag == "yml_catalog" and el.findtext("shop/name") == "Червоний жук" and
            el.get("date") == generated.strftime("%Y-%m-%d %H:%M"), "Unexpected store or generation")
    require(len(result) == report["store_matched"] + report["new_items"] and
            len(result) >= minimum, "Incomplete feed")
    return result


def update(site, before, previous, new_ids, minimum=32000, with_prices=False):
    report = json.loads((site / "report.json").read_text(encoding="utf-8"))
    require(datetime.fromisoformat(report["generated"]) > datetime.fromisoformat(previous["generated"]),
            "Already published or stale generation")
    prior, proposed = {}, {}
    old = read_feed(before, previous, minimum, prior)
    path = site / "feed.xml"
    fresh = read_feed(path, report, minimum, proposed)
    keep = {k: v for k, v in fresh.items() if k in old}
    require(all(v[0] == old[k][0] for k, v in keep.items()), "Article conflict")
    require(len(keep) >= max(minimum, 0.90 * len(old)), "Unexpected loss of offer IDs")
    changes = sum(v != old[k] for k, v in keep.items())
    require(changes <= len(old) * .10, "Unexpected number of stock changes")
    # Also keep the earlier, separately authorized clock exception.
    clock = b""
    if ABSENT_SKU not in old and fresh.get(ABSENT_SKU) == (ABSENT_SKU, 0):
        require(not any(a == ABSENT_SKU for a, _ in old.values()), "Duplicate clock article")
        require(tuple(map(Decimal, proposed[ABSENT_SKU])) == (Decimal(1569), Decimal("2510.4")),
                "Unexpected clock price")
        with path.open("rb") as candidate:
            lines = [line for line in candidate if line.startswith(b'<offer id="IG-9905" available="false">')]
        require(len(lines) == 1 and lines[0].endswith(b"</offer>\n"), "Missing clock block")
        clock = lines[0]
    # A backfill is allowed only for an exact seller record in the verified prior catalog.
    # Regular day runs still cannot add a new supplier offer. Keep existing retail prices.
    restored = {}
    if report.get("continuity"):
        from continuity import compact, seed
        history = seed()
        articles = {a for a, _ in old.values()}
        for oid in sorted((fresh.keys() - old.keys()) & history.keys()):
            info = history[oid]
            article, qty = fresh[oid]
            require(info["article"] == article and article not in articles, "Unconfirmed returning article")
            cat, xml = compact(info, qty)
            restored[oid] = (cat, xml.encode(), (info["price"], info["old"] or None))
        require(len(restored) + changes <= .10 * len(old), "Review large stock change")
    prices = {k: (proposed if with_prices else prior)[k] for k in keep}
    changed = {k for k in prices if prices[k] != prior[k]}
    moved = sum(Decimal(prices[k][0]) != Decimal(prior[k][0]) for k in changed)
    require(moved <= len(old) * .10, "Unexpected number of retail price changes")
    # Retain exact bytes of the previous offers, including CDATA.
    # Missing is only converted to zero by the complete, identity-checked supplier build.
    head, sep, body = before.read_bytes().partition(b"<offers>\n")
    require(sep and body.endswith(b"</offers></shop></yml_catalog>\n"), "Unexpected XML format")
    blocks = body.split(b"</offer>\n")
    require(len(blocks) == len(old) + 1, "Ambiguous offer boundary")
    header = re.sub(rb'(<yml_catalog date=")[^"]+"', lambda m: m[1] +
                    datetime.fromisoformat(report["generated"]).strftime("%Y-%m-%d %H:%M").encode() + b'"',
                    head, count=1)
    with path.open("wb") as output:
        output.write(header + sep)
        for oid, block in zip(old, blocks):
            if oid not in keep:
                continue
            if oid in changed:
                price, reference = prices[oid]
                tags = f"<price>{price}</price>"
                if reference is not None:
                    tags += f"<price_old>{reference}</price_old>"
                block, replaced = re.subn(rb'^([^>]*>)[ \t]*<price>[^<]+</price>(?:<price_old>[^<]+</price_old>)?',
                                          lambda m: m[1] + tags.encode(), block, count=1)
                require(replaced == 1, "Unexpected price fields")
            if old[oid] != keep[oid]:
                qty = keep[oid][1]
                block = re.sub(rb' available="(false|true)"', b' available="true"' if qty else
                               b' available="false"', block, count=1)
                block = re.sub(rb'<stock_quantity>\d+</stock_quantity>',
                               f"<stock_quantity>{qty}</stock_quantity>".encode(), block, count=1)
            output.write(block + b"</offer>\n")
        if clock:
            require(b'<category id="10662"' in head, "Missing chess category in published XML")
            output.write(clock)
        for oid, (cat, xml, evidence) in restored.items():
            require(b'<category id="' + cat.encode() + b'"' in head, "Check existing category")
            output.write(xml)
            keep[oid] = fresh[oid]
            prices[oid] = evidence
        output.write(blocks[-1])
    if clock:
        keep[ABSENT_SKU] = fresh[ABSENT_SKU]
        prices[ABSENT_SKU] = proposed[ABSENT_SKU]
    # The next full import still needs to detect all newly discovered IDs.
    ids = set(new_ids.read_text(encoding="utf-8").splitlines())
    require(len(ids.intersection(old)) == previous["new_items"], "Inconsistent new item list")
    if restored:
        from sync import new_offer_id
        ids.update(oid for oid in restored if fresh[oid][0].startswith("JUK-")
                   and new_offer_id(fresh[oid][0][4:]) == oid)
        (site / "new_ids.txt").write_text("\n".join(sorted(ids)) + "\n", encoding="utf-8")
    else:
        shutil.copyfile(new_ids, site / "new_ids.txt")
    report["new_items"] = len(ids.intersection(keep))
    report["store_matched"] = len(keep) - report["new_items"]
    report["store_not_in_feeds"] = report["store_items"] - report["store_matched"]
    report["feed_mb"] = round(path.stat().st_size / 2**20, 1)
    report["stock_refresh"] = {"changed": changes, "absent": len(old.keys()-keep.keys()),
                               "restored_as_zero": int(bool(clock)) + sum(keep[o][1] == 0 for o in restored),
                               "recovered": len(restored),
                               "deferred": len(fresh)-len(keep)}
    if with_prices:
        report["price_refresh"] = {"checked": len(keep), "changed": moved, "including_reference": len(changed)}
        print("Price changes:", report["price_refresh"])
    else:
        for name in ("stats", "commission_source"):
            report.pop(name, None)
    verified = {}
    require(read_feed(path, report, minimum, verified) == keep and verified == prices,
            "Published data verification failed")
    (site / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("Stock refresh:", report["stock_refresh"])
    return bool(changes or changed or clock or restored or len(keep) != len(old))


if __name__ == "__main__":
    import sys
    with_prices = "--prices" in sys.argv
    if not update(Path("site"), Path("before.xml"),
                  json.loads(Path("state.json").read_text(encoding="utf-8")), Path("prev_new_ids.txt"),
                  with_prices=with_prices):
        print("All seven feeds checked. Publish the fresh verification time even if stock is unchanged.")
