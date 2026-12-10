"""The fixtures repeat the text and table order of the chain pages on 2026-12-10;
the HTML tags around them are simplified."""
import re
import sys
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import scrape  # noqa: E402

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=scrape.RIGA_TZ)
PAGES = {s["url"]: (ROOT / "tests" / "fixtures" / f"{slug}.html").read_text(encoding="utf-8")
         for slug, s in scrape.SOURCES.items()}


def run(now=NOW, previous=None, broken=()):
    def get(url):
        if any(scrape.SOURCES[slug]["url"] == url for slug in broken):
            raise RuntimeError("HTTP 403")
        return PAGES[url]
    return scrape.collect(now, previous, get)


def station(prices, chain, address):
    return next(s for s in prices["stations"] if s["chain"] == chain and s["address"].startswith(address))


class CollectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prices = run()

    def fuel(self, chain, address, fuel):
        cell = station(self.prices, chain, address)["fuels"][fuel]
        return cell["p"], cell["k"]

    def test_named_stations_get_an_exact_price(self):
        self.assertEqual(self.fuel("viada", "Kārļa Ulmaņa gatve 67", "95"), (1.547, "station"))
        self.assertEqual(self.fuel("viada", "Zemnieku iela 58", "diesel"), (1.747, "station"))
        self.assertEqual(self.fuel("viada", "Andreja Saharova iela 10", "lpg"), (1.117, "station"))
        self.assertEqual(self.fuel("circle-k", "Anniņmuižas bulvāris 25A", "98"), (1.664, "station"))
        self.assertEqual(self.fuel("circle-k", "Tvaika iela 2A", "dplus"), (1.954, "station"))

    def test_every_named_address_is_found_once(self):
        named = lambda chain, fuel: sorted(
            s["address"] for s in self.prices["stations"]
            if s["chain"] == chain and s["fuels"].get(fuel, {}).get("k") == "station")
        self.assertEqual(len(named("viada", "95")), 6)
        self.assertEqual(len(named("viada", "diesel")), 5)
        self.assertEqual(len(named("circle-k", "95")), 2)
        self.assertEqual(len(named("circle-k", "diesel")), 3)
        self.assertEqual(len(named("circle-k", "lpg")), 1)

    def test_other_stations_get_an_estimate(self):
        self.assertEqual(self.fuel("viada", "Krasta iela 78", "95"), (1.547, "min"))
        self.assertEqual(self.fuel("circle-k", "Krasta iela 47", "diesel"), (1.824, "min"))

    def test_station_price_beats_chain_minimum(self):
        self.assertEqual(self.fuel("viada", "Dārzciema iela 62", "diesel"), (1.884, "station"))

    def test_old_virsi_prices_are_only_an_estimate(self):
        self.assertEqual(self.fuel("virsi", "Brīvības gatve 297", "95"), (1.709, "min"))
        fresh = run(NOW.replace(day=3))
        cell = station(fresh, "virsi", "Brīvības gatve 297")["fuels"]
        self.assertEqual((cell["diesel"]["p"], cell["diesel"]["k"]), (1.834, "station"))
        self.assertEqual(station(fresh, "virsi", "Lubānas iela 102a")["fuels"]["lpg"]["k"], "network")

    def test_straujupite(self):
        cells = [s["fuels"] for s in self.prices["stations"] if s["chain"] == "straujupite"]
        self.assertTrue(cells)
        self.assertEqual({(c["95"]["p"], c["diesel"]["p"], c["95"]["ch"]) for c in cells},
                         {(1.704, 1.814, "2026-12-07T00:00")})
        self.assertTrue(all("lpg" not in c for c in cells))

    def test_dates(self):
        self.assertEqual(station(self.prices, "viada", "Krasta iela 78")["fuels"]["95"]["ch"], "2026-12-10T00:00")
        self.assertEqual(station(self.prices, "circle-k", "Krasta iela 47")["fuels"]["95"]["ch"], "2026-12-04T00:00")

    def test_chains_without_a_source_are_not_shown(self):
        self.assertEqual({s["chain"] for s in self.prices["stations"]}, {"viada", "circle-k", "virsi", "straujupite"})


class FailureTests(unittest.TestCase):
    def test_failed_chain_keeps_stale_prices_then_disappears(self):
        first = run()
        later = run(NOW.replace(day=11), first, broken=["viada"])
        self.assertEqual(later["failed_chains"], ["viada"])
        st = station(later, "viada", "Kārļa Ulmaņa gatve 67")
        self.assertTrue(st["stale"])
        self.assertEqual(st["fuels"]["95"]["p"], 1.547)
        self.assertEqual(scrape.scope_stats(later["stations"], NOW)["95"]["chain"], "circle-k")
        gone = run(NOW.replace(day=14), later, broken=["viada"])
        self.assertNotIn("viada", {s["chain"] for s in gone["stations"]})

    def test_prices_of_the_old_source_are_never_reused(self):
        old = {"stations": [{**s, "fuels": {"95": {"p": 1.0, "k": "station"}}} for s in run()["stations"]]}
        self.assertNotIn("viada", {s["chain"] for s in run(previous=old, broken=["viada"])["stations"]})

    def test_viada_products_as_pictures(self):
        html = PAGES[scrape.SOURCES["viada"]["url"]]
        for name, file in (("95 Multi FX plus", "dus-multi_fx_95_plus"), ("95 Multi FX", "dus-multi_fx_95"),
                           ("D Multi FX", "dus-d_multi_fx"), ("D", "dus-d")):
            html = re.sub(rf"<td><img[^>]*>{name}</td>",
                          f'<td><img src="https://www.viada.lv/wp-content/uploads/2026/09/{file}.png"></td>', html)
        offers = scrape.parse_source("viada", html, NOW.date())["offers"]
        self.assertEqual([(o["fuel"], o["p"]) for o in offers],
                         [("95", 1.547), ("98", 1.722), ("diesel", 1.884), ("diesel", 1.747), ("lpg", 1.117)])

    def test_all_failed_is_an_error(self):
        with self.assertRaises(RuntimeError):
            run(broken=list(scrape.SOURCES))

    def test_changed_layout_is_an_error(self):
        with self.assertRaises(RuntimeError):
            scrape.parse_source("viada", "<table><tr><td>a</td><td>b</td><td>c</td></tr></table>", NOW.date())


class HelperTests(unittest.TestCase):
    def test_price_sanity(self):
        self.assertEqual(scrape.parse_price("1.847\xa0€"), 1.847)
        self.assertIsNone(scrape.parse_price("—"))
        self.assertIsNone(scrape.parse_price("9.999 €"))

    def test_address_matching(self):
        hit = lambda address, text: bool(scrape.address_pattern(address).search(scrape.fold(text)))
        self.assertTrue(hit("Gunāra Astras iela 7, Rīga", "DUS Astras G.Astras iela 7, Rīga"))
        self.assertTrue(hit("Brīvības gatve 297, Rīga", "Brivibas street 297, Rīga, LV-1006"))
        self.assertFalse(hit("Krasta iela 7", "Krasta iela 78"))
        self.assertFalse(hit("Brīvības iela 203", "Brīvības gatve 203"))

    def test_future_date_is_ignored(self):
        self.assertIsNone(scrape.parse_date("Cenas spēkā no 10.12.2027.", date(2026, 12, 10)))


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.prices = run()
        self.history = scrape.update_history(ROOT / "tests" / "_none.json", self.prices, NOW)
        self.cur = self.history["days"]["2026-12-10"]["riga"]["95"]

    def add_day(self, day, diff):
        self.history["days"][day] = {"riga": {"95": {**self.cur, "min": round(self.cur["min"] + diff, 3)}}}

    def test_report(self):
        report = scrape.build_report(self.prices, self.history, NOW)
        self.assertEqual((report["fuels"]["95"]["price"], report["fuels"]["95"]["chain"]), (1.547, "Viada"))
        self.assertEqual(report["fuels"]["diesel"]["price"], 1.747)
        self.assertEqual(report["alerts"], [])

    def test_alerts_on_drop_and_low(self):
        for day, diff in (("2026-12-07", .05), ("2026-12-08", .04), ("2026-12-09", .03)):
            self.add_day(day, diff)
        report = scrape.build_report(self.prices, self.history, NOW)
        self.assertTrue(report["fuels"]["95"]["low30"])
        self.assertEqual(report["fuels"]["95"]["delta"], -.03)
        self.assertIn("минимум за 30 дней", report["text_ru"])

    def test_no_comparison_after_a_gap(self):
        self.add_day("2026-12-05", .03)
        self.assertIsNone(scrape.build_report(self.prices, self.history, NOW)["fuels"]["95"]["delta"])


if __name__ == "__main__":
    unittest.main()
