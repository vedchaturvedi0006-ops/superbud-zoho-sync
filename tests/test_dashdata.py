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
