"""Build a stock-only revision of the current PriceCreator feed, using the same mapper as nightly."""
import json
import re
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from sync import FEEDS, MAX_FEED_BYTES


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read_feed(path, report, minimum):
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
            el.clear()
    require(el.tag == "yml_catalog" and el.findtext("shop/name") == "Червоний жук" and
            el.get("date") == generated.strftime("%Y-%m-%d %H:%M"), "Unexpected store or generation")
    require(len(result) == report["store_matched"] + report["new_items"] and
            len(result) >= minimum, "Incomplete feed")
    return result


def update(site, before, previous, new_ids, minimum=32000):
    report = json.loads((site / "report.json").read_text(encoding="utf-8"))
    require(datetime.fromisoformat(report["generated"]) > datetime.fromisoformat(previous["generated"]),
            "Already published or stale generation")
    old = read_feed(before, previous, minimum)
    path = site / "feed.xml"
    fresh = read_feed(path, report, minimum)
    keep = {k: v for k, v in fresh.items() if k in old}
    require(all(v[0] == old[k][0] for k, v in keep.items()), "Article conflict")
    require(len(keep) >= max(minimum, 0.90 * len(old)), "Unexpected loss of offer IDs")
    changes = sum(v != old[k] for k, v in keep.items())
    require(changes <= len(old) * .10, "Unexpected number of stock changes")
    # Retain exact bytes of the previous offers, including CDATA and retail prices.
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
    for name in ("stats", "commission_source"):
        report.pop(name, None)
    require(read_feed(path, report, minimum) == keep, "Published data verification failed")
    (site / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("Stock only:", report["stock_refresh"])
    return bool(changes or len(keep) != len(old))


if __name__ == "__main__":
    if not update(Path("site"), Path("before.xml"),
                  json.loads(Path("state.json").read_text(encoding="utf-8")), Path("prev_new_ids.txt")):
        print("Stock unchanged. Retaining the published feed and timestamp.")
        Path("unchanged.flag").touch()
