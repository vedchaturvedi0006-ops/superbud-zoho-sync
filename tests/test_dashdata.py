import datetime as dt
import unittest
from zoneinfo import ZoneInfo

from sbsync.dashdata import Builder

TZ = ZoneInfo("America/Phoenix")


def tx(tid, cust, when, total=20.0):
    return {"transactionId": tid, "customerId": cust, "transactionDate": when.astimezone(dt.timezone.utc).isoformat(),
            "isInStore": True, "items": [{"productId": 1, "quantity": 1, "totalPrice": total, "totalDiscount": 0}]}


class DailyUniqueTests(unittest.TestCase):
    def test_distinct_customers_per_day(self):
        b = Builder(dt.date(2026, 12, 1))
        day1 = dt.datetime(2026, 12, 1, 10, tzinfo=TZ)
        txs = [tx(1, "A", day1), tx(2, "A", day1 + dt.timedelta(hours=3)),   # same customer, two hours: counted once
               tx(3, "B", day1 + dt.timedelta(hours=1)),
               tx(4, "A", day1 + dt.timedelta(days=1))]
        b.add_store("Store", txs, [{"productId": 1, "masterCategory": "Flower"}], TZ)
        ud = b.payload()["ud"]
        per_day = {(d, ch): u for d, s, ch, u in zip(ud["d"], ud["s"], ud["ch"], ud["u"])}
        self.assertEqual(per_day[(0, 9)], 2)
        self.assertEqual(per_day[(1, 9)], 1)
        # the hourly table would have over-counted day 1 (A in two different hours)
        hu = b.payload()["hu"]
        self.assertEqual(sum(u for d, u in zip(hu["d"], hu["u"]) if d == 0), 3)


if __name__ == "__main__":
    unittest.main()


class MonthCacheTests(unittest.TestCase):
    def raw(self):
        day = dt.datetime(2026, 11, 3, 15, tzinfo=TZ)
        t1 = tx(1, "A", day)
        t1.update({"customerName": "Jane Doe", "address": "1 Main St", "orderType": "Delivery",
                   "TransactionDateLocalTime": None})
        t1["items"][0].update({"unitCost": 4.5, "brandName": "Acme", "batchName": "B-12", "packageId": "PKG"})
        t2 = tx(2, "B", day + dt.timedelta(hours=2), total=50)
        t2["isReturn"] = True
        t3 = tx(3, "C", day + dt.timedelta(hours=3))
        t3["isVoid"] = True
        return [t1, t2, t3]

    def build(self, txs):
        b = Builder(dt.date(2026, 11, 1))
        b.add_store("Store", txs, [{"productId": 1, "masterCategory": "Flower", "brandName": "Acme"}], TZ)
        p = b.payload()
        p.pop("built")
        return p

    def test_slim_builds_the_same_dataset_and_drops_personal_fields(self):
        from sbsync.dashdata import slim
        raw = self.raw()
        s = slim(raw)
        self.assertEqual(self.build(raw), self.build(s))
        self.assertNotIn("customerName", s[0])
        self.assertNotIn("address", s[0])
        self.assertNotIn("batchName", s[0]["items"][0])

    def test_round_trip_and_wrong_key(self):
        import tempfile
        from sbsync.dashdata import MonthCache, slim
        with tempfile.TemporaryDirectory() as d:
            txs = slim(self.raw())
            MonthCache(d, "secret-1").save("river", dt.date(2026, 10, 1), txs)
            self.assertEqual(MonthCache(d, "secret-1").load("river", dt.date(2026, 10, 1)), txs)
            self.assertIsNone(MonthCache(d, "other").load("river", dt.date(2026, 10, 1)))
            self.assertIsNone(MonthCache(d, "secret-1").load("river", dt.date(2026, 9, 1)))
            raw = open(next(f for f in __import__("os").scandir(d)).path, "rb").read()
            self.assertNotIn(b"Flower", raw)
            self.assertNotIn(b"customerId", raw)

    def test_only_months_before_last_month_are_cached(self):
        from sbsync.dashdata import closed_before
        self.assertEqual(closed_before(dt.datetime(2026, 12, 18, 9, tzinfo=TZ)), dt.date(2026, 11, 1))
        self.assertEqual(closed_before(dt.datetime(2026, 1, 1, 0, 5, tzinfo=TZ)), dt.date(2025, 12, 1))


class CmdCacheTests(unittest.TestCase):
    def test_second_run_downloads_only_recent_months_and_matches(self):
        import tempfile
        from unittest import mock
        from sbsync import dashdata

        calls = []

        class FakeDutchie:
            def whoami(self):
                return {"timeZone": "America/Phoenix"}

            def products(self):
                return [{"productId": 1, "masterCategory": "Flower"}]

            def transactions(self, a, z):
                calls.append(a)
                mid = a + (z - a) / 2
                return [tx(int(a.timestamp()), "C%d" % a.month, mid)]

        built = []

        def fake_pack(payload):
            p = dict(payload)
            p.pop("built")
            built.append(p)
            return [], 0, 0

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict("os.environ", {"DASH_CACHE_DIR": d, "ZOHO_CLIENT_SECRET": "s"}), \
                mock.patch.object(dashdata, "configured_stores", lambda: [("river", "River", FakeDutchie())]), \
                mock.patch.object(dashdata, "pack", fake_pack):
            dashdata.cmd(live=False, since="2026-01-01")
            first = len(calls)
            calls.clear()
            dashdata.cmd(live=False, since="2026-01-01")
            self.assertEqual(len(calls), 2)          # this month and last month only
            self.assertGreater(first, 2)
            calls.clear()
            dashdata.cmd(live=False, since="2026-01-01", full=True)
            self.assertEqual(len(calls), first)      # --full downloads everything again
        self.assertEqual(built[0], built[1])
        self.assertEqual(built[0], built[2])


class DealTests(unittest.TestCase):
    def test_deals_by_day_brand_category_and_schedule(self):
        from sbsync.dashdata import Builder, schedule_rows, slim
        b = Builder(dt.date(2026, 12, 1))
        day = dt.datetime(2026, 12, 2, 15, tzinfo=TZ)
        deal = {"discountId": 7, "discountName": "Wax  Wednesday", "amount": 5.0, "discountReason": "note"}
        txs = slim([
            {"transactionId": 1, "customerId": "A", "transactionDate": day.astimezone(dt.timezone.utc).isoformat(), "isInStore": True,
             "items": [{"productId": 1, "quantity": 1, "totalPrice": 30.0, "totalDiscount": 5.0, "discounts": [deal]},
                       {"productId": 2, "quantity": 1, "totalPrice": 20.0, "totalDiscount": 0}]},
            {"transactionId": 2, "customerId": "B", "transactionDate": day.astimezone(dt.timezone.utc).isoformat(), "isInStore": True,
             "items": [{"productId": 2, "quantity": 2, "totalPrice": 40.0, "totalDiscount": 0}]}])
        self.assertNotIn("discountReason", txs[0]["items"][0]["discounts"][0])
        prods = [{"productId": 1, "masterCategory": "Concentrate", "brandName": "Brand X"}, {"productId": 2, "masterCategory": "Flower", "brandName": "Brand Y"}]
        b.add_store("Store", txs, prods, TZ)
        b.sched += schedule_rows(0, [{"discountName": "Wax Wednesday", "validFrom": "2026-11-01T00:00:00", "isActive": True,
                                     "weeklyRecurrenceInfo": {"appliesOnWednesday": True, "startTime": "09:00"}}])
        p = b.payload()
        self.assertEqual(p["deals"], ["Wax Wednesday"])
        dl = p["dl"]
        self.assertEqual((dl["d"][0], dl["o"][0], dl["n"][0], dl["x"][0], dl["on"][0]), (1, 1, 2500, 500, 4500))
        self.assertEqual((p["dlo"]["o"][0], p["dlo"]["n"][0]), (1, 4500))
        self.assertEqual(p["brands"][p["dlb"]["b"][0]], "Brand X")
        self.assertEqual(p["cats"][p["dlc"]["c"][0]], "Concentrate")
        self.assertEqual(p["dsched"][0][:5], [0, "Wax Wednesday", "2026-11-01", None, 4])
