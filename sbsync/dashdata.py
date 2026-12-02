"""Retail Analytics dashboard data: Dutchie sales for every Arizona store -> one compact,
compressed dataset stored privately inside Zoho CRM (module Dashboard_Data).

The CRM widget "Retail Analytics" reads those records, unpacks the dataset and does all the
filtering in the browser, so every filter (store, order type, category, brand, date, weekday)
updates every chart at once - like the Power BI report.

Dataset (JSON, then gzip, then base64, then split into 32,000-character text fields):
  stores, cats, subs, brands             lookup lists
  p:  c, s, b, g                         per product: category, sub-category, brand, grams per unit
  o:  d, s, ch, cu, h, n                 per order: day number, store, channel (0 in-store,
                                         1 pickup, 2 delivery), customer, hour, number of lines
  l:  p, q, n, k, x                      per line (in order sequence): product, qty x100,
                                         net cents, cost cents, discount cents
Nothing is ever deleted: records are reused by Chunk_Seq, unused ones are blanked.
"""
import base64
import datetime as dt
import gzip
import json
from zoneinfo import ZoneInfo

from . import config
from .dutchie import configured_stores
from .http import ApiError
from .retail import channel, g, local_time, month_ranges, num

MODULE = "Dashboard_Data"
FIELDS = ["Data_Chunk"] + [f"Data_Chunk_{i}" for i in range(2, 11)]
FIELD_LEN = 32000
CH = {"In_Store_Sales": 0, "Pickup_Sales": 1, "Delivery_Sales": 2}
GRAMS = {"g": 1.0, "gram": 1.0, "grams": 1.0, "mg": 0.001, "oz": 28.3495, "ounce": 28.3495, "lb": 453.592, "lbs": 453.592}


def grams_per_unit(p):
    w = num(g(p, "netWeight", "weight", "unitWeight", default=0))
    if not w:
        return 0.0
    unit = str(g(p, "netWeightUnit", "weightUnit", "unitOfWeight", default="g") or "g").strip().lower()
    return round(w * GRAMS.get(unit, 1.0), 3)


class Builder:
    def __init__(self, base):
        self.base = base
        self.stores, self.cats, self.subs, self.brands = [], [], [], []
        self._idx = {}
        self.p = {"c": [], "s": [], "b": [], "g": []}
        self._prod = {}
        self._cust = {}
        self.o = {"d": [], "s": [], "ch": [], "cu": [], "h": [], "n": []}
        self.l = {"p": [], "q": [], "n": [], "k": [], "x": []}

    def _ix(self, lst, value):
        key = (id(lst), value)
        if key not in self._idx:
            self._idx[key] = len(lst)
            lst.append(value)
        return self._idx[key]

    def product(self, store, pid, p, item):
        key = (store, pid)
        if key not in self._prod:
            cat = g(p, "masterCategory", default=None) or g(item, "category", default=None) or "Uncategorized"
            sub = g(p, "category", default=None) or cat
            brand = g(p, "brandName", "brand", default=None) or g(item, "brandName", default=None) or "No Brand"
            self._prod[key] = len(self.p["c"])
            self.p["c"].append(self._ix(self.cats, str(cat)))
            self.p["s"].append(self._ix(self.subs, str(sub)))
            self.p["b"].append(self._ix(self.brands, str(brand)))
            self.p["g"].append(grams_per_unit(p))
        return self._prod[key]

    def add_store(self, label, txs, products, tz):
        s = self._ix(self.stores, label)
        by_id = {g(p, "productId", "id"): p for p in products}
        for tx in txs:
            if g(tx, "isVoid", default=False) is True or g(tx, "voidDate"):
                continue
            when = local_time(tx, tz)
            if when is None or when.date() < self.base:
                continue
            ret = bool(g(tx, "isReturn", default=False))
            lines = 0
            for it in g(tx, "items", default=[]) or []:
                qty = num(g(it, "quantity"))
                gross = num(g(it, "totalPrice"))
                disc = num(g(it, "totalDiscount"))
                cost = num(g(it, "unitCost")) * qty
                if ret:
                    gross, disc, cost, qty = -abs(gross), -abs(disc), -abs(cost), -abs(qty)
                pid = g(it, "productId")
                self.l["p"].append(self.product(label, pid, by_id.get(pid) or {}, it))
                self.l["q"].append(round(qty * 100))
                self.l["n"].append(round((gross - disc) * 100))
                self.l["k"].append(round(cost * 100))
                self.l["x"].append(round(disc * 100))
                lines += 1
            if not lines:
                continue
            cid = g(tx, "customerId")
            self.o["d"].append((when.date() - self.base).days)
            self.o["s"].append(s)
            self.o["ch"].append(CH.get(channel(tx), 0))
            self.o["cu"].append(self._cust.setdefault(cid, len(self._cust)) if cid else -1)
            self.o["h"].append(when.hour)
            self.o["n"].append(lines)

    def payload(self):
        return {"v": 1, "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "base": self.base.isoformat(), "stores": self.stores, "cats": self.cats, "subs": self.subs,
                "brands": self.brands, "p": self.p, "o": self.o, "l": self.l}


def pack(payload):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    text = base64.b64encode(gzip.compress(raw, 9)).decode()
    pieces = [text[i:i + FIELD_LEN] for i in range(0, len(text), FIELD_LEN)]
    per = len(FIELDS)
    return [pieces[i:i + per] for i in range(0, len(pieces), per)], len(raw), len(text)


def write(zoho, records, version):
    """Store record chunks in Dashboard_Data, reusing records by Chunk_Seq (no deletes)."""
    have = {}
    for r in zoho.coql_all("id, Chunk_Seq", MODULE):
        seq = r.get("Chunk_Seq")
        if seq is not None and int(seq) not in have:
            have[int(seq)] = r["id"]
    creates, updates = [], []
    for seq in range(max(len(records), max(have) + 1 if have else 0)):
        parts = records[seq] if seq < len(records) else []
        rec = {"Name": f"Retail dataset part {seq + 1}" if parts else f"Unused part {seq + 1}",
               "Chunk_Seq": seq, "Dataset_Version": version if parts else ""}
        for i, f in enumerate(FIELDS):
            rec[f] = parts[i] if i < len(parts) else ""
        if seq in have:
            rec["id"] = have[seq]
            updates.append(rec)
        else:
            creates.append(rec)
    # small batches: each record carries up to 320,000 characters
    out = []
    for call, items in ((zoho.create, creates), (zoho.update, updates)):
        for i in range(0, len(items), 2):
            out += call(MODULE, items[i:i + 2]) or []
    return len(creates), len(updates), out


def cmd(live=False, since=None):
    from .zoho import Zoho
    base = dt.date.fromisoformat(since or config.get("DASH_FROM", "2025-01-01"))
    b = Builder(base)
    errors = 0
    for code, label, client in configured_stores():
        try:
            tz = ZoneInfo((client.whoami() or {}).get("timeZone") or config.get("RETAIL_TIMEZONE", "America/Phoenix"))
        except Exception:
            tz = ZoneInfo(config.get("RETAIL_TIMEZONE", "America/Phoenix"))
        try:
            products = client.products()
            start = dt.datetime(base.year, base.month, base.day, tzinfo=tz).astimezone(dt.timezone.utc)
            end = dt.datetime.now(dt.timezone.utc)
            n0 = len(b.o["d"])
            for a, z, _, _ in month_ranges(start, end, tz):
                b.add_store(label, client.transactions(a, z), products, tz)
            print(f"{code}: {len(b.o['d']) - n0} orders")
        except ApiError as exc:
            errors += 1
            print(f"{code}: Dutchie error HTTP {exc.status}")
    payload = b.payload()
    records, raw_len, text_len = pack(payload)
    print(f"dataset: {len(payload['o']['d'])} orders, {len(payload['l']['p'])} lines, "
          f"{raw_len // 1024} KB raw, {text_len // 1024} KB packed, {len(records)} records")
    if errors and not payload["o"]["d"]:
        return 1
    if not live:
        print("dry run: nothing written")
        return 0
    c, u, res = write(Zoho(live=True), records, payload["built"])
    bad = [r for r in res if isinstance(r, dict) and r.get("code") not in (None, "SUCCESS")]
    print(f"Zoho: {c} created, {u} updated, {len(bad)} errors")
    return 1 if bad or errors else 0
