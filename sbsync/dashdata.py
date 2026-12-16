"""Retail Analytics dashboard data: Dutchie sales for every Arizona store -> one compact,
compressed dataset stored privately inside Zoho CRM (module Dashboard_Data).

The CRM widget "Retail Analytics" reads those records, unpacks the dataset and does all the
filtering in the browser, so every filter (store, order type, category, brand, date, weekday)
updates every chart at once - like the Power BI report.

Dataset: pre-summarised tables (see Builder), JSON -> gzip -> base64 -> 32,000-character text fields.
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
    """Pre-summarised sales so the dashboard stays small and fast (all keyed by local day number):
      t   day, store, channel, combo -> net, qty, grams, cost, discount, orders containing it
      o   day, store, channel -> orders, net
      c   day, store, channel, category -> orders containing that category
      ob  day, store, channel, brand -> orders containing that brand
      os  day, store, channel, sub-category -> orders containing that sub-category
      ho  day, store, channel, hour -> orders, net
      hc  day, store, channel, hour, category -> net, orders containing it
      sz  day, store, channel, order-size band -> orders, net   (bands by order total: $0-30, $31-45, $46+)
      hn  day, store, channel, hour -> orders, net, units from new customers (first visit to that store
          in the dataset; history starts at the dataset base date or the store's first sale)
      hu  day, store, channel, hour -> distinct customers who bought in that hour
      umb distinct customers per month, store, channel, band (channel 9 = all)
      ud  distinct customers per day, store, channel (channel 9 = all)
      um / uw  distinct customers per month / per week (Monday day number), store, channel
               (channel 9 = all order types together)
    combo = (category, sub-category, brand). Returns count as -1 order."""

    def __init__(self, base):
        self.base = base
        self.asof = None
        self.stores, self.cats, self.subs, self.brands = [], [], [], []
        self._idx = {}
        self.combos = {"c": [], "s": [], "b": []}
        self._combo = {}
        self._prod = {}
        self.t, self.o, self.c, self.ob, self.os, self.ho, self.hc = {}, {}, {}, {}, {}, {}, {}
        self.um, self.uw, self.ud = {}, {}, {}
        self.sz, self.hn, self.umb, self.hu = {}, {}, {}, {}
        self._seen = set()

    def _ix(self, lst, value):
        key = (id(lst), value)
        if key not in self._idx:
            self._idx[key] = len(lst)
            lst.append(value)
        return self._idx[key]

    def product(self, store, pid, p, item):
        """-> (combo index, category index, grams per unit)"""
        key = (store, pid)
        if key not in self._prod:
            cat = g(p, "masterCategory", default=None) or g(item, "category", default=None) or "Uncategorized"
            sub = g(p, "category", default=None) or cat
            brand = g(p, "brandName", "brand", default=None) or g(item, "brandName", default=None) or "No Brand"
            ci, si, bi = self._ix(self.cats, str(cat)), self._ix(self.subs, str(sub)), self._ix(self.brands, str(brand))
            if (ci, si, bi) not in self._combo:
                self._combo[(ci, si, bi)] = len(self.combos["c"])
                for k, v in (("c", ci), ("s", si), ("b", bi)):
                    self.combos[k].append(v)
            self._prod[key] = (self._combo[(ci, si, bi)], ci, grams_per_unit(p))
        return self._prod[key]

    def add_store(self, label, txs, products, tz):
        s = self._ix(self.stores, label)
        by_id = {g(p, "productId", "id"): p for p in products}
        rows = []
        for tx in txs:
            if g(tx, "isVoid", default=False) is True or g(tx, "voidDate"):
                continue
            when = local_time(tx, tz)
            if when is None or when.date() < self.base:
                continue
            rows.append((when, tx))
        rows.sort(key=lambda r: r[0])  # oldest first, so "new customer" = first visit
        for when, tx in rows:
            ret = bool(g(tx, "isReturn", default=False))
            d = (when.date() - self.base).days
            ch = CH.get(channel(tx), 0)
            hr = when.hour
            combos, cat_net, net_total, units = set(), {}, 0.0, 0.0
            for it in g(tx, "items", default=[]) or []:
                qty = num(g(it, "quantity"))
                gross = num(g(it, "totalPrice"))
                disc = num(g(it, "totalDiscount"))
                cost = num(g(it, "unitCost")) * qty
                if ret:
                    gross, disc, cost, qty = -abs(gross), -abs(disc), -abs(cost), -abs(qty)
                pid = g(it, "productId")
                k, ci, gpu = self.product(label, pid, by_id.get(pid) or {}, it)
                row = self.t.setdefault((d, s, ch, k), [0, 0, 0, 0, 0, 0])
                row[0] += round((gross - disc) * 100)
                row[1] += round(qty * 100)
                row[2] += round(qty * gpu * 10)
                row[3] += round(cost * 100)
                row[4] += round(disc * 100)
                combos.add(k)
                cat_net[ci] = cat_net.get(ci, 0.0) + gross - disc
                net_total += gross - disc
                units += qty
            if not combos:
                continue
            step = -1 if ret else 1
            for k in combos:
                self.t[(d, s, ch, k)][5] += step
            for ci, cn in cat_net.items():
                self.c[(d, s, ch, ci)] = self.c.get((d, s, ch, ci), 0) + step
                hc = self.hc.setdefault((d, s, ch, hr, ci), [0, 0])
                hc[0] += round(cn * 100)
                hc[1] += step
            for bi in {self.combos["b"][k] for k in combos}:
                self.ob[(d, s, ch, bi)] = self.ob.get((d, s, ch, bi), 0) + step
            for si in {self.combos["s"][k] for k in combos}:
                self.os[(d, s, ch, si)] = self.os.get((d, s, ch, si), 0) + step
            for table, key in ((self.o, (d, s, ch)), (self.ho, (d, s, ch, hr))):
                row = table.setdefault(key, [0, 0])
                row[0] += step
                row[1] += round(net_total * 100)
            cid = g(tx, "customerId")
            band = 0 if net_total <= 30.005 else 1 if net_total <= 45.005 else 2
            if not ret:
                row = self.sz.setdefault((d, s, ch, band), [0, 0])
                row[0] += 1
                row[1] += round(net_total * 100)
            if cid and not ret:
                day = when.date()
                m = day.year * 12 + day.month - 1
                for c in (ch, 9):
                    self.um.setdefault((m, s, c), set()).add(cid)
                    self.uw.setdefault((d - day.weekday(), s, c), set()).add(cid)
                    self.ud.setdefault((d, s, c), set()).add(cid)
                    self.umb.setdefault((m, s, c, band), set()).add(cid)
                self.hu.setdefault((d, s, ch, hr), set()).add(cid)
                if (s, cid) not in self._seen:
                    self._seen.add((s, cid))
                    row = self.hn.setdefault((d, s, ch, hr), [0, 0, 0])
                    row[0] += 1
                    row[1] += round(net_total * 100)
                    row[2] += round(units * 100)

    def payload(self):
        def cols(rows, names):
            keys = sorted(rows)
            out = {n: [k[i] for k in keys] for i, n in enumerate(names[0])}
            vals = [rows[k] if isinstance(rows[k], list) else [rows[k]] for k in keys]
            for i, n in enumerate(names[1]):
                out[n] = [v[i] for v in vals]
            return out
        return {"v": 3, "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "asof": self.asof.isoformat() if self.asof else None,
                "base": self.base.isoformat(), "stores": self.stores, "cats": self.cats, "subs": self.subs,
                "brands": self.brands, "k": self.combos,
                "t": cols(self.t, (("d", "s", "ch", "k"), ("n", "q", "g", "co", "x", "o"))),
                "o": cols(self.o, (("d", "s", "ch"), ("o", "n"))),
                "c": cols(self.c, (("d", "s", "ch", "c"), ("o",))),
                "ob": cols(self.ob, (("d", "s", "ch", "b"), ("o",))),
                "os": cols(self.os, (("d", "s", "ch", "x"), ("o",))),
                "ho": cols(self.ho, (("d", "s", "ch", "h"), ("o", "n"))),
                "hc": cols(self.hc, (("d", "s", "ch", "h", "c"), ("n", "o"))),
                "um": cols({k: len(v) for k, v in self.um.items()}, (("m", "s", "ch"), ("u",))),
                "uw": cols({k: len(v) for k, v in self.uw.items()}, (("w", "s", "ch"), ("u",))),
                "ud": cols({k: len(v) for k, v in self.ud.items()}, (("d", "s", "ch"), ("u",))),
                "sz": cols(self.sz, (("d", "s", "ch", "b"), ("o", "n"))),
                "hn": cols(self.hn, (("d", "s", "ch", "h"), ("o", "n", "q"))),
                "hu": cols({k: len(v) for k, v in self.hu.items()}, (("d", "s", "ch", "h"), ("u",))),
                "umb": cols({k: len(v) for k, v in self.umb.items()}, (("m", "s", "ch", "b"), ("u",)))}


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
    # today in Arizona: that day is still in progress, so projections leave it out
    b.asof = dt.datetime.now(ZoneInfo(config.get("RETAIL_TIMEZONE", "America/Phoenix"))).date()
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
            n0 = len(b.t)
            for a, z, _, _ in month_ranges(start, end, tz):
                b.add_store(label, client.transactions(a, z), products, tz)
            print(f"{code}: {len(b.t) - n0} rows")
        except ApiError as exc:
            errors += 1
            print(f"{code}: Dutchie error HTTP {exc.status}")
    payload = b.payload()
    records, raw_len, text_len = pack(payload)
    print(f"dataset: {sum(payload['o']['o'])} orders, {len(payload['t']['d'])} rows, "
          f"{raw_len // 1024} KB raw, {text_len // 1024} KB packed, {len(records)} records")
    if errors and not payload["t"]["d"]:
        return 1
    if not live:
        print("dry run: nothing written")
        return 0
    c, u, res = write(Zoho(live=True), records, payload["built"])
    bad = [r for r in res if isinstance(r, dict) and r.get("code") not in (None, "SUCCESS")]
    print(f"Zoho: {c} created, {u} updated, {len(bad)} errors")
    return 1 if bad or errors else 0
