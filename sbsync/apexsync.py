"""New Jersey wholesale (Apex Trading) -> Zoho CRM. Kept apart from Michigan: Market_State = "New Jersey",
owner NJ_OWNER_EMAIL, linked only by Apex ids (Apex_Buyer_ID / Apex_Product_ID / Apex_Order_ID)."""
import datetime as dt

from . import config, mapping
from .apex import client
from .retail import g, num
from .sync import Report, _changed, safe_code
from .zoho import first_id

STATE, SOURCE = "New Jersey", "Apex NJ"
DONE = ("deliver", "complete", "paid", "closed", "fulfill")


def _s(v):
    return str(v).strip() if v not in (None, "") else None


def _money(v):
    if v in (None, ""):
        return 0.0
    try:
        return float(str(v).replace("$", "").replace(",", ""))
    except ValueError:
        return 0.0


def _quote(vals):
    return ", ".join("'" + str(v).replace("'", "\\'") + "'" for v in vals)


def _items(detail):
    """The order's line items: the first list of objects that carry a product."""
    if not isinstance(detail, dict):
        return []
    for key in ("items", "order_items", "line_items", "products"):
        if isinstance(detail.get(key), list):
            return detail[key]
    for v in detail.values():
        if isinstance(v, list) and v and isinstance(v[0], dict) and any("product" in k for k in v[0]):
            return v
    return []


class ApexSync:
    def __init__(self, zoho, api, live=False, since=None):
        self.z, self.api, self.live = zoho, api, live
        self.report = Report()
        self.since = since or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=config.NJ_LOOKBACK_DAYS()))

    def _new(self, rec):
        rec["Market_State"] = STATE
        if self.owner:
            rec["Owner"] = self.owner
        return {k: v for k, v in rec.items() if v is not None}

    def _write(self, kind, module, creates, updates, label):
        new = {}
        for call, items, what in ((self.z.create, creates, "created"), (self.z.update, updates, "updated")):
            if not items:
                continue
            for (key, rec), res in zip(items, call(module, [r for _, r in items])):
                if res.get("status") in ("success", "dry_run"):
                    self.report.add(kind, what, label(rec))
                    if what == "created":
                        new[key] = (res.get("details") or {}).get("id")
                elif res.get("code") == "DUPLICATE_DATA" and module == "Products" and what == "created":
                    rec["Product_Name"] = f"{rec['Product_Name'][:100]} ({rec.get('Product_Code') or 'ID ' + key})"
                    r2 = call(module, [rec])[0]
                    if r2.get("status") in ("success", "dry_run"):
                        self.report.add(kind, what, label(rec))
                        new[key] = (r2.get("details") or {}).get("id")
                    else:
                        self.report.add(kind, "error", label(rec), code=safe_code(r2))
                else:
                    self.report.add(kind, "error", label(rec), code=safe_code(res))
        return new

    def load(self):
        users = {u["email"].lower(): u["id"] for u in self.z.users() if u.get("email")}
        uid = users.get(config.NJ_OWNER_EMAIL().lower())
        self.owner = {"id": uid} if uid else None
        nj = f"Market_State = '{STATE}'"
        self.accounts = self.z.coql_all("id, Account_Name, License_number, Apex_Buyer_ID, Phone, Website, Billing_Street, "
                                        "Billing_City, Billing_Code, Category_Classification, Description", "Accounts", nj)
        self.acc = {a["Apex_Buyer_ID"]: a for a in self.accounts if a.get("Apex_Buyer_ID")}
        prods = self.z.coql_all("id, Product_Name, Product_Code, Apex_Product_ID, Unit_Price, Brand, Product_Active, "
                                "Description", "Products", nj)
        self.prod = {p["Apex_Product_ID"]: p for p in prods if p.get("Apex_Product_ID")}
        cons = self.z.coql_all("id, First_Name, Last_Name, Email, Phone, Account_Name", "Contacts", nj)
        self.con = {self._ckey((c.get("Account_Name") or {}).get("id"), c.get("Email"),
                               " ".join(x for x in (c.get("First_Name"), c.get("Last_Name")) if x)): c for c in cons}

    @staticmethod
    def _ckey(acc_id, email, name):
        return (acc_id, (email or "").strip().lower() or mapping.norm(name or ""))

    def _contact(self, acc, detail):
        """The order's buyer contact as a Zoho Contact under the dispensary (created once)."""
        name, email = _s(g(detail, "buyer_contact_name")), _s(g(detail, "buyer_contact_email"))
        phone = _s(g(detail, "buyer_contact_phone"))
        if not (name or email):
            return None
        key = self._ckey(acc["id"], email, name)
        if key in self.con:
            return self.con[key]
        parts = (name or email.split("@")[0]).split()
        rec = self._new({"First_Name": " ".join(parts[:-1]) or None, "Last_Name": parts[-1][:80], "Email": email,
                         "Phone": phone, "Account_Name": {"id": acc["id"]}})
        nid = self._write("Contact", "Contacts", [(str(key), rec)], [], lambda r: r.get("Last_Name")).get(str(key))
        self.con[key] = dict(rec, id=nid) if nid else {}
        return self.con[key]

    def buyers(self):
        rows = self.api.all("/buyers", updated_at_from="1970-01-01T00:00:00Z")
        by_lic = {mapping.norm(a.get("License_number") or ""): a for a in self.accounts if a.get("License_number")}
        by_name = {mapping.norm(a.get("Account_Name") or ""): a for a in self.accounts}
        creates, updates = [], []
        for b in rows:
            bid = _s(g(b, "id"))
            if not bid:
                continue
            street = ", ".join(x for x in (g(b, "line_one"), g(b, "line_two")) if x) or None
            want = {"Apex_Buyer_ID": bid, "License_number": _s(g(b, "state_license")), "Phone": _s(g(b, "phone")),
                    "Website": _s(g(b, "website_url")), "Billing_Street": street, "Billing_City": _s(g(b, "city")),
                    "Billing_Code": _s(g(b, "zip")), "Category_Classification": _s(g(b, "buyer_type", "type")),
                    "Description": ("Disabled in Apex. " if g(b, "disabled") else "") + (_s(g(b, "memo")) or "") or None}
            want = {k: v for k, v in want.items() if v is not None}
            name = (_s(g(b, "name")) or f"Apex buyer {bid}")[:200]
            a = self.acc.get(bid) or (by_lic.get(mapping.norm(want.get("License_number", ""))) if want.get("License_number") else None) \
                or by_name.get(mapping.norm(name))
            if a is None:
                creates.append((bid, self._new(dict(want, Account_Name=name, Billing_State=STATE, Billing_Country="United States"))))
                continue
            self.acc[bid] = a
            diff = _changed(a, want)
            if diff:
                updates.append((bid, dict(diff, id=a["id"])))
            else:
                self.report.add("Dispensary", "unchanged", name)
        new = self._write("Dispensary", "Accounts", creates, updates, lambda r: r.get("Account_Name") or r.get("id"))
        for bid, rec in creates:
            if new.get(bid):
                self.acc[bid] = dict(rec, id=new[bid])

    def products(self):
        rows = self.api.all("/products", updated_at_from="1970-01-01T00:00:00Z")
        creates, updates = [], []
        for p in rows:
            pid = _s(g(p, "id"))
            if not pid:
                continue
            cat = (g(p, "category") or {}).get("name") if isinstance(g(p, "category"), dict) else None
            typ = (g(p, "product_type") or {}).get("name") if isinstance(g(p, "product_type"), dict) else None
            brand = (g(p, "brand") or {}).get("name") if isinstance(g(p, "brand"), dict) else None
            want = {"Product_Name": (_s(g(p, "name")) or f"Apex product {pid}")[:120], "Product_Code": _s(g(p, "product_sku")),
                    "Brand": _s(brand), "Product_Active": True,
                    "Description": " | ".join(x for x in (f"Category: {cat}" if cat else None, f"Type: {typ}" if typ else None,
                                                          None if g(p, "list_to_buyers", default=True) else "Not listed to buyers") if x) or None}
            want = {k: v for k, v in want.items() if v is not None}
            z = self.prod.get(pid)
            if z is None:
                creates.append((pid, self._new(dict(want, Apex_Product_ID=pid))))
                continue
            have = z.get("Product_Name") or ""
            if have != want["Product_Name"] and have.startswith(want["Product_Name"][:100]) and have.endswith(")"):
                want.pop("Product_Name")
            diff = _changed(z, want)
            if diff:
                updates.append((pid, dict(diff, id=z["id"])))
            else:
                self.report.add("Product", "unchanged", have or pid)
        new = self._write("Product", "Products", creates, updates, lambda r: r.get("Product_Name") or r.get("id"))
        for pid, rec in creates:
            if new.get(pid):
                self.prod[pid] = dict(rec, id=new[pid])

    def _existing(self, module, fields, ids):
        found = {}
        ids = list(ids)
        for i in range(0, len(ids), 50):
            for r in self.z.coql_all(fields, module, f"Apex_Order_ID in ({_quote(ids[i:i + 50])})"):
                found[r["Apex_Order_ID"]] = r
        return found

    def orders(self):
        rows = self.api.all("/shipping-orders", updated_at_from=self.since.strftime("%Y-%m-%dT%H:%M:%SZ"))
        ids = [_s(g(o, "id")) for o in rows if g(o, "id")]
        deals = self._existing("Deals", "id, Deal_Name, Stage, Amount, Closing_Date, Account_Name, Apex_Order_ID, Description", ids)
        sos = self._existing("Sales_Orders", "id, Subject, Status, Purchase_Order, Account_Name, Apex_Order_ID, Description", ids)
        shown = False
        for o in rows:
            try:
                shown = self._order(o, deals, sos, shown)
            except Exception as exc:
                self.report.add("Order", "error", _s(g(o, "id")), code=safe_code(exc))

    def _order(self, o, deals, sos, shown):
        oid = _s(g(o, "id"))
        buyer = g(o, "buyer") or {}
        acc = self.acc.get(_s(buyer.get("id")))
        if not acc or not acc.get("id"):
            self.report.add("Order", "needs review", f"{oid}: buyer not in Zoho")
            return shown
        status = ((g(o, "order_status") or {}).get("name") or "")
        cancelled = bool(g(o, "cancelled"))
        done = any(w in status.lower() for w in DONE)
        ref = f"AP-{_s(g(o, 'invoice_number')) or oid}"
        reps = g(o, "sales_reps") or []
        rep = reps[0].get("name") if reps and isinstance(reps[0], dict) else None
        desc = f"Apex order. Status: {status or 'unknown'}. Payment: {g(o, 'payment_status') or 'unknown'}." + (f" Sales rep: {rep}." if rep else "")
        name = acc.get("Account_Name") or ""
        when = str(g(o, "delivery_date") or g(o, "order_date") or "")[:10] or None
        deal_want = {"Deal_Name": f"{ref} - {name}"[:120], "Account_Name": {"id": acc["id"]},
                     "Stage": "Closed Lost" if cancelled else ("Closed Won" if done else "Negotiation/Review"),
                     "Amount": round(_money(g(o, "total")), 2), "Closing_Date": when, "Description": desc}
        deal_want = {k: v for k, v in deal_want.items() if v is not None}
        d = deals.get(oid)
        if d is None:
            rec = self._new(dict(deal_want, Apex_Order_ID=oid, Sync_Source=SOURCE))
            nid = first_id(self.z.create("Deals", [rec]))
            if not nid:
                self.report.add("Deal", "error", ref)
                return shown
            d = dict(rec, id=nid)
            self.report.add("Deal", "created", ref)
        else:
            diff = _changed(d, deal_want)
            if diff:
                self.z.update("Deals", [dict(diff, id=d["id"])])
                self.report.add("Deal", "updated", f"{ref} ({', '.join(diff)})")
            else:
                self.report.add("Deal", "unchanged", ref)
        so_want = {"Subject": f"{ref} - {name}"[:120], "Purchase_Order": ref, "Account_Name": {"id": acc["id"]},
                   "Status": "Cancelled" if cancelled else ("Delivered" if done else "Approved"), "Description": desc}
        s = sos.get(oid)
        if s is not None:
            diff = _changed(s, so_want)
            if diff:
                self.z.update("Sales_Orders", [dict(diff, id=s["id"])])
                self.report.add("Sales Order", "updated", f"{ref} ({', '.join(diff)})")
            else:
                self.report.add("Sales Order", "unchanged", ref)
            return shown
        detail = self.api.get(f"/shipping-orders/{oid}")
        detail = detail.get("order", detail.get("data", detail)) if isinstance(detail, dict) else detail
        items = _items(detail)
        con = self._contact(acc, detail) if isinstance(detail, dict) else None
        if con and con.get("id") and d.get("id") and "Contact_Name" not in d:
            self.z.update("Deals", [{"id": d["id"], "Contact_Name": {"id": con["id"]}}])
        if not shown:
            keys = sorted({k for it in items[:20] if isinstance(it, dict) for k in it})
            print(f"Apex order detail keys: {', '.join(sorted(detail.keys())) if isinstance(detail, dict) else type(detail).__name__}")
            print(f"Apex line item keys: {', '.join(keys) or 'none found'}")
            shown = True
        lines = []
        for it in items:
            pid = _s(g(it, "product_id") or (g(it, "product") or {}).get("id") if isinstance(g(it, "product"), dict) else g(it, "product_id"))
            zp = self.prod.get(pid)
            if pid and not zp:  # product no longer listed in Apex: add it from the order line
                rec = self._new({"Apex_Product_ID": pid, "Product_Active": True, "Description": "Not in Apex product list",
                                 "Product_Name": (_s(g(it, "product_name")) or f"Apex product {pid}")[:120],
                                 "Product_Code": _s(g(it, "product_sku"))})
                nid = self._write("Product", "Products", [(pid, rec)], [], lambda r: r.get("Product_Name")).get(pid)
                if nid:
                    zp = self.prod[pid] = dict(rec, id=nid)
            if not zp or not zp.get("id"):
                continue
            qty = abs(num(g(it, "order_quantity", "quantity", "qty"))) or 1
            price = _money(g(it, "order_price", "price", "unit_price", "wholesale_price"))
            lines.append({"Product_Name": {"id": zp["id"]}, "Quantity": qty, "List_Price": round(price, 2)})
        if not lines:
            self.report.add("Sales Order", "needs review", f"{ref}: no line items matched")
            return shown
        rec = self._new(dict(so_want, Apex_Order_ID=oid, Sync_Source=SOURCE, Ordered_Items=lines))
        if con and con.get("id"):
            rec["Contact_Name"] = {"id": con["id"]}
        res = self.z.create("Sales_Orders", [rec])
        self.report.add("Sales Order", "created" if first_id(res) else "error", ref,
                        **({} if first_id(res) else {"code": safe_code({"data": res})}))
        return shown

    def run(self):
        self.load()
        if not self.owner:
            self.report.add("Setup", "error", "NJ owner is not a Zoho user", code="NJ_OWNER_EMAIL")
            return self.report
        for step in (self.buyers, self.products, self.orders):
            try:
                step()
            except Exception as exc:
                self.report.add(step.__name__, "error", "step failed", code=safe_code(exc))
        return self.report


def cmd(live_flag=False, when_due=False, from_date=None):
    import json
    from .zoho import Zoho
    now = dt.datetime.now(dt.timezone.utc)
    if when_due and not from_date and (now.hour * 60 + now.minute) % max(1, config.NJ_EVERY_MINUTES()) >= 5:
        print("New Jersey (Apex): not due this run.")
        return 0
    api = client()
    if not api:
        print("APEX_API_TOKEN is not set - skipped.")
        return 0
    live = live_flag or config.LIVE()
    since = dt.datetime.fromisoformat(from_date).replace(tzinfo=dt.timezone.utc) if from_date else None
    zoho = Zoho(live=live)
    report = ApexSync(zoho, api, live=live, since=since).run()
    print(report.render(live, details=not config.QUIET_OUTPUT()).replace("SUPERBUD -> ZOHO SYNC", "APEX NJ -> ZOHO SYNC"))
    return 1 if any(k.endswith(": error") for k in report.counts) else 0
