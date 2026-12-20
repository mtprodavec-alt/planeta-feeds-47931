import json
import tempfile
import unittest
from pathlib import Path

import xml.etree.ElementTree as ET
from sync import FEEDS, supplier_stock, ABSENT_SKU, missing_clock
from refresh_stock import update, read_feed


class StockTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name)
        self.old = self.site / "prior.xml"
        self.ids = self.site / "prior.txt"
        self.ids.write_text("o16\no20\n")
        self.report = {"generated": "2026-12-20T09:00+02:00",
                       "feeds": {key: {"offers": 10} for key in FEEDS},
                       "store_items": 18, "store_matched": 18, "new_items": 2}
        self.next = dict(self.report, generated="2026-12-20T12:00+02:00")
        self.candidate = self.site / "feed.xml"
        self.old.write_bytes(self.build("09", 500))
        self.candidate.write_bytes(self.build("12", 600))

    def build(self, hour, price):
        offers = ''.join(f'<offer id="o{i}" available="true"><price>{price}</price>'
                         f'<stock_quantity>5</stock_quantity><article>s{i}</article>'
                         '<description><![CDATA[old & new]]></description></offer>\n' for i in range(1,21))
        return (f'<yml_catalog date="2026-12-20 {hour}:00"><shop><name>Червоний жук</name>'
                f'<offers>\n{offers}</offers></shop></yml_catalog>\n').encode()

    def run_refresh(self):
        (self.site / "report.json").write_text(json.dumps(self.next))
        update(self.site, self.old, self.report, self.ids, minimum=17)
        report = json.loads((self.site / "report.json").read_text())
        return read_feed(self.candidate, report, 17)

    def test_price_unchanged_zero_and_absence_distinct(self):
        data = self.candidate.read_bytes().replace(b'"true"', b'"false"', 1)
        data = data.replace(b'>5</stock_quantity>', b'>0</stock_quantity>', 1)
        self.candidate.write_bytes(data.replace(b'"o20"', b'"o21"').replace(b'>s20<', b'>s21<'))
        result = self.run_refresh()
        self.assertEqual(result["o1"], ("s1", 0))
        self.assertNotIn("o20", result)
        self.assertNotIn("o21", result)
        self.assertIn(b'<![CDATA[old & new]]>', self.candidate.read_bytes())
        self.assertEqual(self.candidate.read_bytes().count(b'<price>500</price>'),19)
        self.assertEqual(self.ids.read_bytes(), (self.site / "new_ids.txt").read_bytes())

    def test_refuse_bad_inputs(self):
        original = self.candidate.read_bytes()
        for before, after in [(b'"o1"', b'"o2"'), (b'>s1<',b'>changed<'), (b'>5<',b'>-1<'),
                              (b'>5<',b'>0<'), (b'>5<',b'>1<'), (b'12:00',b'18:00'),
                              (b'<name>',b'<name>Other'),(b' id="o', b' id="new')]:
            with self.subTest(before=before, after=after), self.assertRaises(ValueError):
                self.candidate.write_bytes(original.replace(before,after))
                self.run_refresh()

    def test_no_partial_runs_or_stale_snapshots(self):
        self.next['feeds'] = {}
        with self.assertRaises(ValueError):
            self.run_refresh()
        self.next = self.report
        with self.assertRaises(ValueError):
            self.run_refresh()

    def test_reject_unknown_quantity(self):
        self.assertEqual(supplier_stock(ET.fromstring('<offer available="false"/>')), 0)
        for node in ['<offer/>', '<offer available="true"/>',
                     '<offer available="true"><quantity_in_stock>-1</quantity_in_stock></offer>']:
            with self.assertRaises(ValueError):
                supplier_stock(ET.fromstring(node))

    def test_no_stock_change_skips_publish(self):
        (self.site / "report.json").write_text(json.dumps(self.next))
        self.assertFalse(update(self.site, self.old, self.report, self.ids, minimum=17))

    def test_promo_start_end_and_preserve_other_fields(self):
        data = self.old.read_bytes().replace(b'09:00', b'12:00')
        promo = b'<price>320</price><price_old>500</price_old>'
        full = b'<price>500</price>'
        for start, end in [(full, promo), (promo, full)]:
            with self.subTest(start=start):
                self.old.write_bytes(self.build("09", 500).replace(full, start, 1))
                self.candidate.write_bytes(data.replace(full, end, 1).replace(b'old & new', b'changed'))
                (self.site / "report.json").write_text(json.dumps(self.next))
                self.assertTrue(update(self.site, self.old, self.report, self.ids, 17, with_prices=True))
                self.assertEqual(self.candidate.read_bytes(), data.replace(full, end, 1))

    def test_invalid_prices_block_update(self):
        for value in (b'0', b'NaN', b'-3', b'300</price><price>40', b'90</price><price_old>80</price_old><price>90'):
            data = self.build("12", 500).replace(b'>500</price>', b'>' + value + b'</price>', 1)
            self.candidate.write_bytes(data)
            (self.site / "report.json").write_text(json.dumps(self.next))
            with self.assertRaises(ValueError):
                update(self.site, self.old, self.report, self.ids, 17, with_prices=True)

    def test_mass_repricing_block(self):
        (self.site / "report.json").write_text(json.dumps(self.next))
        with self.assertRaisesRegex(ValueError, "retail price changes"):
            update(self.site, self.old, self.report, self.ids, 17, with_prices=True)

    def test_clock_zero_and_return(self):
        sku = ABSENT_SKU
        card = {sku: dict(article=sku, offer_id=sku, price="1569", price_old="2510.4")}
        self.assertIsNone(missing_clock({sku: {}}, card, set()))
        with self.assertRaises(ValueError):
            missing_clock({}, card, {sku})
        xml = missing_clock({}, card, set())[1].encode()
        self.old.write_bytes(self.old.read_bytes().replace(
            b"<offers>", b'<categories><category id="10662">chess</category></categories><offers>'))
        self.candidate.write_bytes(self.candidate.read_bytes().replace(b"</offers>", xml+b"</offers>"))
        self.next["store_matched"] += 1
        data = self.run_refresh()
        self.assertEqual(data[sku], (sku, 0))
        self.assertEqual(self.candidate.read_bytes(), self.old.read_bytes().replace(
            b"09:00", b"12:00").replace(b"</offers>", xml+b"</offers>"))
        self.old.write_bytes(self.candidate.read_bytes().replace(b"12:00",b"09:00"))
        self.report["store_matched"] += 1
        self.candidate.write_bytes(self.candidate.read_bytes().replace(
            b'available="false"', b'available="true"').replace(b">0</stock_quantity>", b">2</stock_quantity>"))
        self.assertEqual(self.run_refresh()[sku], (sku, 2))
