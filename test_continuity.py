import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from datetime import datetime
import xml.etree.ElementTree as ET

from sync import FEEDS, new_offer_id, write_feed
from refresh_stock import read_feed, update
from continuity import restore, compact


def record(article, offer=None):
    return dict(offer=offer or article, article=article, category="12", name="Bag & ball",
                price="595", old="750", vendor="Example", photo="")


class Continuity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.back = self.root / "before.xml"
        self.ids = self.root / "ids"
        self.archive = self.root / "old.csv"
        self.archive.write_text("offer,article,category,name,price,old,vendor,photo\n", encoding="utf-8")
        self.gen = record("JUK-X", new_offer_id("X"))
        self.base = [record("k" + str(k)) for k in range(50)]
        self.cards = [dict(article=x["article"], offer_id=x["offer"]) for x in self.base]
        self.cats = {"12": ("New", "")}
        self.stats = {key: dict(offers=100, date="2026-12-20 07:12") for key in FEEDS}
        self.before = dict(generated="2026-12-20T08:00+02:00", new_items=1, store_matched=50,
                           store_items=50, feeds=deepcopy(self.stats))
        self.old = [compact(r, 5) for r in self.base] + [compact(self.gen, 3)]
        self.ids.write_text(self.gen["offer"] + "\n")
        self.save(self.old, self.back, 8)

    def save(self, blocks, dest, hour):
        write_feed(dest, self.cats, blocks, datetime(2026, 12, 20, hour))

    def carry(self, vendor=None, generated=None):
        stock = self.old[:-2]
        generated = list(generated or [])
        ids = []
        stats = restore(self.back, self.before, self.stats, vendor or {}, self.cards,
                        stock, generated, ids, initial=self.archive, minimum=40)
        return stock, generated, ids, stats

    def test_night_and_intraday_zero_and_return(self):
        stock, generated, ids, stats = self.carry()
        self.assertEqual((len(stock), len(generated), ids, stats["zero_absent"]), (50, 1, [self.gen["offer"]], 2))
        self.assertEqual(ET.fromstring(generated[0][1]).get("available"), "false")
        self.assertEqual(ET.fromstring(stock[-1][1]).findtext("price_old"), "750")
        destination = self.root / "feed.xml"
        report = dict(self.before, generated="2026-12-20T09:00+02:00", continuity=stats)
        self.save(stock + generated, destination, 9)
        (self.root / "report.json").write_text(json.dumps(report))
        with patch("continuity.seed", return_value={}):
            self.assertTrue(update(self.root, self.back, self.before, self.ids, minimum=40))
        rows = read_feed(destination, report, 40)
        self.assertEqual(rows[self.gen["offer"]], ("JUK-X", 0))
        self.assertEqual(rows["k49"], ("k49", 0))
        self.back.write_bytes(destination.read_bytes())
        self.save(self.old[:-1] + [compact(self.gen, 4)], destination, 10)
        restored = dict(report, generated="2026-12-20T10:00+02:00")
        (self.root / "report.json").write_text(json.dumps(restored))
        with patch("continuity.seed", return_value={}):
            update(self.root, self.back, report, self.ids, minimum=40)
        self.assertEqual(read_feed(destination, restored, 40)[self.gen["offer"]], ("JUK-X", 4))

    def test_missing_picture_or_price_is_not_missing_stock(self):
        stock, generated, _, stats = self.carry(dict(X={}, k49={}))
        self.assertEqual(stats["zero_absent"], 0)
        self.assertEqual(len(stock), 49)
        self.assertFalse(generated)

    def test_bad_identity_or_incomplete_never_zero(self):
        with self.assertRaises(ValueError):
            self.carry(generated=[compact(record("changed", "k49"), 2)])
        for corrupt in ("missing", "small", "old"):
            self.stats = deepcopy(self.before["feeds"])
            if corrupt == "missing":
                del self.stats[FEEDS[0]]
            elif corrupt == "small":
                self.stats[FEEDS[-1]]["offers"] = 60
            else:
                self.stats[FEEDS[2]]["date"] = "2026-12-19 23:01"
            with self.assertRaises(ValueError):
                self.carry()

    def test_ambiguous_or_unrelated_prior_card_not_backfilled(self):
        self.cards.pop()
        self.gen["article"] = "JUK-X-2"
        self.save(self.old[:-1] + [compact(self.gen, 1)], self.back, 8)
        self.assertEqual(self.carry()[-1]["zero_absent"], 0)

    def test_recover_exact_previous_catalog_without_daily_new_listing(self):
        self.cards.append(dict(offer_id="A", article="A"))
        with self.archive.open("a", encoding="utf-8") as stream:
            stream.write("A,A,12,Ball,995,1200,Brand,\n")
        stock, generated, _, stats = self.carry()
        self.assertEqual(stats["from_archive"], 1)
        self.assertEqual(self.carry({"A": {}})[-1]["from_archive"], 0)
        destination = self.root / "feed.xml"
        self.save(stock + generated + [compact(record("extra"), 1)], destination, 10)
        report = dict(self.before, generated="2026-12-20T10:00+02:00", continuity=stats, store_matched=52)
        (self.root / "report.json").write_text(json.dumps(report))
        from continuity import seed
        with patch("continuity.seed", return_value=seed(self.archive)):
            update(self.root, self.back, self.before, self.ids, minimum=40)
        rows = read_feed(destination, json.loads((self.root / "report.json").read_text()), 40)
        self.assertEqual(rows["A"], ("A", 0))
        self.assertNotIn("extra", rows)
