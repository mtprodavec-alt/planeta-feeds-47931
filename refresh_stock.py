"""Apply stock and optionally pricing to existing offers, preserving all other fields."""
import json
import re
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sync import FEEDS, MAX_FEED_BYTES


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
    prices = {k: (proposed if with_prices else prior)[k] for k in keep}
    changed = {k for k in prices if prices[k] != prior[k]}
    moved = sum(Decimal(prices[k][0]) != Decimal(prior[k][0]) for k in changed)
    require(moved <= len(old) * .10, "Unexpected number of retail price changes")
    # Retain exact bytes of the previous offers, including CDATA.
    # Missing offers stay absent, never turn an unknown supplier quantity into zero.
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
        output.write(blocks[-1])
    # The next full import still needs to detect all newly discovered IDs.
    ids = set(new_ids.read_text(encoding="utf-8").splitlines())
    require(len(ids.intersection(old)) == previous["new_items"], "Inconsistent new item list")
    shutil.copyfile(new_ids, site / "new_ids.txt")
    report["new_items"] = len(ids.intersection(keep))
    report["store_matched"] = len(keep) - report["new_items"]
    report["store_not_in_feeds"] = report["store_items"] - report["store_matched"]
    report["feed_mb"] = round(path.stat().st_size / 2**20, 1)
    report["stock_refresh"] = {"changed": changes, "absent": len(old)-len(keep),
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
    return bool(changes or changed or len(keep) != len(old))


if __name__ == "__main__":
    import sys
    with_prices = "--prices" in sys.argv
    if not update(Path("site"), Path("before.xml"),
                  json.loads(Path("state.json").read_text(encoding="utf-8")), Path("prev_new_ids.txt"),
                  with_prices=with_prices):
        print("No feed changes. Retaining the published feed and timestamp.")
        Path("unchanged.flag").touch()
