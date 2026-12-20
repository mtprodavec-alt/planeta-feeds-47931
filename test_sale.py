import unittest
import tempfile
from pathlib import Path
from decimal import Decimal as D

from pricing import selling_price
from sync import sale_costs, price_history
from tools.parse_sale import collect, parse, STEP


def card(url="one", buttons=(42,)):
    return ('<article class="product-cut"><a class="product-cut__title-link" href="' + url +
            '">ABC1 black</a><span class="product-price__old-value">85</span>'
            '<span class="product-price__main-value">42</span><span class="product-price__main-coins">,5</span>' +
            ''.join(f'<input data-product-variant--id="{i}" data-product-variant--price="{v}">'
                    for i, v in enumerate(buttons)) + '</article>')


class SaleTests(unittest.TestCase):
    def test_old_price_requires_previous_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "before.xml"
            self.assertFalse(price_history(path))
            doc = ('<yml_catalog date="2026-12-20 21:46"><shop><name>Червоний жук</name>'
                   '<offers><offer id="JUK943EA8AFCA"><article>JUK-ZB-5784_M</article>'
                   '<price>1112</price><price_old>2122</price_old></offer></offers></shop></yml_catalog>')
            path.write_text(doc, encoding="utf-8")
            k = ("JUK943EA8AFCA", "JUK-ZB-5784_M")
            self.assertEqual(price_history(path)[k], {1112})
            path.write_text(doc.replace("21:46", "23:00"), encoding="utf-8")
            self.assertEqual(price_history(path)[k], {1112, 2122})

    def test_validate_variants_and_cents(self):
        self.assertEqual(parse(card(buttons=(42, 42)))[0]["sale"], 42.5)
        self.assertEqual(parse(card(buttons=(42, 85))), [])
        select = card().replace("<input ", '<option data-product-variant--origin-val="85" '
                                         'data-product-variant--coins=",5" ')
        self.assertEqual(parse(select)[0]["prices"], [42.5])
        self.assertEqual(parse(select.replace('val="85"', 'val="98"')), [])

    def test_partial_or_repeating_page(self):
        first = f"rasprodazha?per_page={STEP}" + ''.join(card(str(i)) for i in range(STEP))
        pages = {0: first, STEP: card()}
        self.assertEqual(len(collect(pages.get)[0]), STEP + 1)
        for broken in ("", first):
            pages[STEP] = broken
            with self.assertRaises(ValueError):
                collect(pages.get)
        with self.assertRaises(ValueError):
            collect(lambda _: card(), previous_count=200)

    def test_model_retail_and_conflicts(self):
        feed = {"ABC1_XL": {"retail": D(85), "cost": D(60)},
                "ABC1_S": {"retail": D(95), "cost": D(72)},
                "DEF1": {"retail": D(85), "cost": D(71)}}
        item = parse(card())[0]
        self.assertEqual(sale_costs(feed, [item])[0], {"ABC1_XL": D(30)})
        self.assertFalse(sale_costs(feed, [dict(item, codes=["XX4"])])[0])
        self.assertFalse(sale_costs(feed, [dict(item, title="ABC1 DEF1")])[0])
        self.assertFalse(sale_costs(feed, [item, dict(item, sale=31)])[0])

    def test_prior_rates_and_price_floor(self):
        schedule = [(0, None, D("15.12"))]
        self.assertEqual(selling_price(630, 0, schedule), 1416)
        self.assertEqual(selling_price(630, 1500, schedule), 1500)
        self.assertEqual(selling_price(315, 0, schedule), 758)

    def test_decimal_in_model_does_not_discount_other_size(self):
        feed = {sku: {"retail": D(85), "cost": D(60)} for sku in ("TY-9194-2", "TY-9194-2_5")}
        item = dict(parse(card())[0], codes=["TY-9194-2_5"])
        self.assertEqual(sale_costs(feed, [item])[0], {"TY-9194-2_5": D(30)})
