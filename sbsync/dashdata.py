"""Retail Analytics dashboard data: Dutchie sales for every Arizona store -> one compact,
compressed dataset stored privately inside Zoho CRM (module Dashboard_Data).

The CRM widget "Retail Analytics" reads those records, unpacks the dataset and does all the
filtering in the browser, so every filter (store, order type, category, brand, date, weekday)
updates every chart at once - like the Power BI report.

Dataset: pre-summarised tables (see Builder), JSON -> gzip -> base64 -> 32,000-character text fields.
Nothing is ever deleted: records are reused by Chunk_Seq, unused ones are blanked.

Month cache (for the 15-minute refresh): finished months - everything before last month - are kept
in DASH_CACHE_DIR, trimmed to the fields the Builder reads and encrypted with a key derived from
ZOHO_CLIENT_SECRET (the repository is public; its Actions cache must not hold readable sales).
A normal run downloads only this month and last month and replays the rest from the cache, so the
dataset is built exactly as before. A --full run downloads everything and rewrites the cache.
"""
import base64
import datetime as dt
import gzip
import hashlib
import json
import os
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


# ------------------------------------------------------------------ month cache --
# Every field name the Builder (and retail.g / local_time / channel) may read. g() also matches
# names case-insensitively, so trimming compares lower-case names.
TX_KEYS = {k.lower() for k in (
    "isVoid", "voidDate", "isReturn", "customerId", "items",
    "transactionDateLocalTime", "transactionDateLocal", "transactionDate", "transactionDateUTC", "checkInDate",
    "orderType", "orderSource", "orderMethod", "wasPreOrdered")}
ITEM_KEYS = {k.lower() for k in ("quantity", "totalPrice", "totalDiscount", "unitCost", "productId", "category", "brandName",
                                  "discounts")}
DEAL_KEYS = {k.lower() for k in ("discountId", "discountName", "amount")}   # no free-text reasons


def slim(txs):
    """Keep only what the Builder reads (drops names, addresses, notes and other details)."""
    out = []
    for tx in txs or []:
        if not isinstance(tx, dict):
            continue
        t = {k: v for k, v in tx.items() if k.lower() in TX_KEYS}
        for k in [k for k in t if k.lower() == "items"]:
            t[k] = [{a: (_slim_deals(b) if a.lower() == "discounts" else b) for a, b in it.items() if a.lower() in ITEM_KEYS}
                    for it in (t[k] or []) if isinstance(it, dict)]
        out.append(t)
    return out


def _slim_deals(deals):
    return [{a: b for a, b in d.items() if a.lower() in DEAL_KEYS} for d in (deals or []) if isinstance(d, dict)]


def deal_name(d):
    return " ".join(str(g(d, "discountName", default="") or "").split()) or f"Deal {g(d, 'discountId', default='?')}"


def schedule_rows(store, deals):
    """[store, name, valid from, valid until, weekday mask (Mon=1 .. Sun=64), start, end, active, deleted, type, amount]"""
    days = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    out = []
    for d in deals or []:
        if not isinstance(d, dict):
            continue
        w = g(d, "weeklyRecurrenceInfo", default=None) or {}
        mask = sum(1 << i for i, day in enumerate(days) if g(w, "appliesOn" + day, default=False)) if w else 127
        out.append([store, deal_name(d), str(g(d, "validFrom", default="") or "")[:10] or None,
                    str(g(d, "validUntil", default="") or "")[:10] or None, mask or 127,
                    (g(w, "startTime", default=None) or None) if w else None, (g(w, "endTime", default=None) or None) if w else None,
                    1 if g(d, "isActive", default=True) else 0, 1 if g(d, "isDeleted", default=False) else 0,
                    g(d, "discountType", default=None), num(g(d, "discountAmount", default=0))])
    return out


class MonthCache:
    """Encrypted per-store, per-month files of trimmed Dutchie sales."""

    def __init__(self, folder, secret):
        self.folder = folder
        self.box = None
        if folder and secret:
            from cryptography.fernet import Fernet
            key = hashlib.sha256(("retail-dashboard-cache-v2:" + secret).encode()).digest()
            self.box = Fernet(base64.urlsafe_b64encode(key))
            os.makedirs(folder, exist_ok=True)

    def _path(self, store, first_day):
        return os.path.join(self.folder, f"{store}-{first_day.isoformat()}.bin")

    def load(self, store, first_day):
        if not self.box:
            return None
        try:
            with open(self._path(store, first_day), "rb") as fh:
                return json.loads(gzip.decompress(self.box.decrypt(fh.read())))
        except Exception:  # missing, from an older key, or damaged: download again
            return None

    def save(self, store, first_day, txs):
        if not self.box:
            return
        data = self.box.encrypt(gzip.compress(json.dumps(txs, separators=(",", ":")).encode(), 6))
        tmp = self._path(store, first_day) + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, self._path(store, first_day))


def closed_before(now_local):
    """First day of last month: months starting before it are finished and safe to cache."""
    first = now_local.date().replace(day=1)
    return (first - dt.timedelta(days=1)).replace(day=1)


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
        self.deals, self.sched = [], []
        self.dl, self.dlo, self.dlb, self.dlc = {}, {}, {}, {}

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
            deal_rows = {}   # deal index -> [item net, discount, units, {brand}, {category}]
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
                if not ret:
                    for dd in g(it, "discounts", default=[]) or []:
                        if not isinstance(dd, dict):
                            continue
                        di = self._ix(self.deals, deal_name(dd))
                        r = deal_rows.setdefault(di, [0.0, 0.0, 0.0, {}, {}])
                        if not r[3].get(("i", id(it))):          # an item counts once per deal
                            r[3][("i", id(it))] = 1
                            r[0] += gross - disc
                            r[2] += qty
                            bi = self.combos["b"][k]
                            r[3][bi] = r[3].get(bi, 0.0) + gross - disc
                            r[4][ci] = r[4].get(ci, 0.0) + gross - disc
                        r[1] += abs(num(g(dd, "amount", default=0)))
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
            if deal_rows and not ret:
                m = when.date().year * 12 + when.date().month - 1
                row = self.dlo.setdefault((d, s, ch), [0, 0])
                row[0] += 1
                row[1] += round(net_total * 100)
                for di, (dn, dx, dq, brands, cats) in deal_rows.items():
                    row = self.dl.setdefault((d, s, ch, di), [0, 0, 0, 0, 0])
                    row[0] += 1                       # orders using the deal
                    row[1] += round(dn * 100)         # net revenue of the items it applied to
                    row[2] += round(dx * 100)         # discount given
                    row[3] += round(dq * 100)         # units
                    row[4] += round(net_total * 100)  # whole-order net of those orders
                    for bi, v in brands.items():
                        if isinstance(bi, int):
                            r2 = self.dlb.setdefault((m, s, ch, di, bi), [0, 0])
                            r2[0] += round(v * 100)
                            r2[1] += 1
                    for ci2, v in cats.items():
                        r2 = self.dlc.setdefault((m, s, ch, di, ci2), [0, 0])
                        r2[0] += round(v * 100)
                        r2[1] += 1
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
                "umb": cols({k: len(v) for k, v in self.umb.items()}, (("m", "s", "ch", "b"), ("u",))),
                "deals": self.deals, "dsched": self.sched,
                "dl": cols(self.dl, (("d", "s", "ch", "i"), ("o", "n", "x", "q", "on"))),
                "dlo": cols(self.dlo, (("d", "s", "ch"), ("o", "n"))),
                "dlb": cols(self.dlb, (("m", "s", "ch", "i", "b"), ("n", "o"))),
                "dlc": cols(self.dlc, (("m", "s", "ch", "i", "c"), ("n", "o")))}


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


def cmd(live=False, since=None, full=False):
    from .zoho import Zoho
    base = dt.date.fromisoformat(since or config.get("DASH_FROM", "2025-01-01"))
    b = Builder(base)
    # today in Arizona: that day is still in progress, so projections leave it out
    b.asof = dt.datetime.now(ZoneInfo(config.get("RETAIL_TIMEZONE", "America/Phoenix"))).date()
    cache = MonthCache(config.get("DASH_CACHE_DIR"), config.get("ZOHO_CLIENT_SECRET"))
    errors = 0
    for code, label, client in configured_stores():
        try:
            tz = ZoneInfo((client.whoami() or {}).get("timeZone") or config.get("RETAIL_TIMEZONE", "America/Phoenix"))
        except Exception:
            tz = ZoneInfo(config.get("RETAIL_TIMEZONE", "America/Phoenix"))
        try:
            products = client.products()
            try:
                b.sched += schedule_rows(b._ix(b.stores, label), client.discounts())
            except Exception as exc:   # e.g. a key without access to the deal list: deals still come from sales
                print(f"{code}: deal list unavailable ({getattr(exc, 'status', None) or type(exc).__name__})")
            start = dt.datetime(base.year, base.month, base.day, tzinfo=tz).astimezone(dt.timezone.utc)
            end = dt.datetime.now(dt.timezone.utc)
            n0 = len(b.t)
            cutoff = closed_before(end.astimezone(tz))
            hits = fetched = 0
            for a, z, first_day, _ in month_ranges(start, end, tz):
                finished = first_day < cutoff
                txs = None if full or not finished else cache.load(code, first_day)
                if txs is None:
                    txs = slim(client.transactions(a, z))
                    fetched += 1
                    if finished:
                        cache.save(code, first_day, txs)
                else:
                    hits += 1
                b.add_store(label, txs, products, tz)
            print(f"{code}: {len(b.t) - n0} rows ({fetched} months downloaded, {hits} from cache)")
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
