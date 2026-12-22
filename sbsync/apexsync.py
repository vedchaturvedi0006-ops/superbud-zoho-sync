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


NEW_FIELDS = {"Sales_Rep", "Sales_Rep_Email", "Apex_Updated_At"}   # added with the NJ changes; skipped until they exist in Zoho
WATERMARK = "Apex_Updated_At"   # Apex's updated_at, kept on each synced record: the next run only asks Apex for newer changes
OVERLAP = dt.timedelta(hours=1)
OPTIONAL = {"Phone", "Mobile", "Fax", "Website", "Email", "Billing_Code", "License_number"}   # dropped if Zoho rejects their format
EPOCH = "1970-01-01T00:00:00Z"


def _iso(v):
    """Apex timestamps as one sortable UTC string (YYYY-MM-DDTHH:MM:SSZ)."""
    if not v:
        return None
    try:
        t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _name(v):
    return _s(v.get("name")) if isinstance(v, dict) else _s(v)


def _reps(obj):
    reps = [r for r in (g(obj, "sales_reps") or []) if isinstance(r, dict)]
    names = ", ".join(n for n in (_s(r.get("name")) for r in reps) if n) or None
    email = next((_s(r.get("email")) for r in reps if _s(r.get("email"))), None)
    return names, email


class ApexSync:
    def __init__(self, zoho, api, live=False, since=None):
        self.z, self.api, self.live = zoho, api, live
        self.report = Report()
        self.forced_since = since   # --from=YYYY-MM-DD: re-import from that date
        self.since = since or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=config.NJ_LOOKBACK_DAYS()))
        self._fields = {}

    def has(self, module, field):
        """Whether a Zoho field exists (new fields are only written once they have been added in Zoho)."""
        key = (module, field)
        if key not in self._fields:
            try:
                self.z._call("POST", "/coql", json={"select_query": f"select {field} from {module} where id is not null limit 0, 1"})
                self._fields[key] = True
            except Exception:
                self._fields[key] = False
        return self._fields[key]

    def _keep(self, module, rec):
        """Drop fields this Zoho org does not have yet."""
        return {k: v for k, v in rec.items() if k not in NEW_FIELDS or self.has(module, k)}

    def _from(self, module, rows):
        """Ask Apex only for changes since the newest one already in Zoho (with an hour of overlap)."""
        if self.forced_since:
            return self.forced_since.strftime("%Y-%m-%dT%H:%M:%SZ")
        if not self.has(module, WATERMARK):
            return None
        marks = [r.get(WATERMARK) for r in rows if r.get(WATERMARK)]
        if not marks:
            return None
        newest = dt.datetime.strptime(max(marks), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return (newest - OVERLAP).strftime("%Y-%m-%dT%H:%M:%SZ")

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
                elif what == "created" and res.get("code") == "DUPLICATE_DATA" and module == "Contacts":
                    # the email already belongs to a Zoho contact: use that contact instead of failing
                    dup = ((res.get("details") or {}).get("duplicate_record") or {}).get("id")
                    if dup:
                        self.report.add(kind, "linked existing", label(rec))
                        new[key] = dup
                    else:
                        self.report.add(kind, "error", label(rec), code=safe_code(res))
                elif what == "created" and res.get("code") == "INVALID_DATA" and \
                        (res.get("details") or {}).get("api_name") in OPTIONAL and (res.get("details") or {}).get("api_name") in rec:
                    # a malformed optional value (e.g. a phone number): drop it and create the record without it
                    rec.pop(res["details"]["api_name"])
                    r2 = call(module, [rec])[0]
                    if r2.get("status") in ("success", "dry_run"):
                        self.report.add(kind, what, label(rec))
                        new[key] = (r2.get("details") or {}).get("id")
                    else:
                        self.report.add(kind, "error", label(rec), code=safe_code(r2))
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

    def _sel(self, module, base, extra):
        return ", ".join([base] + [f for f in extra if self.has(module, f)])

    def load(self):
        users = [u for u in self.z.users() if u.get("email")]
        self.users = {u["email"].lower(): u["id"] for u in users}
        uid = self.users.get(config.NJ_OWNER_EMAIL().lower())
        self.owner = {"id": uid} if uid else None
        nj = f"Market_State = '{STATE}'"
        self.accounts = self.z.coql_all(self._sel("Accounts", "id, Account_Name, License_number, Apex_Buyer_ID, Phone, Website, "
                                        "Billing_Street, Billing_City, Billing_Code, Category_Classification, Description, Owner",
                                        ["Sales_Rep", "Sales_Rep_Email", WATERMARK]), "Accounts", nj)
        self.acc = {a["Apex_Buyer_ID"]: a for a in self.accounts if a.get("Apex_Buyer_ID")}
        self.prods = self.z.coql_all(self._sel("Products", "id, Product_Name, Product_Code, Apex_Product_ID, Unit_Price, Brand, "
                                     "Product_Active, Description, Product_Category, Sub_Category, Flavour, Strain_Type", [WATERMARK]),
                                     "Products", nj)
        self.prod = {p["Apex_Product_ID"]: p for p in self.prods if p.get("Apex_Product_ID")}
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
        since = self._from("Accounts", self.accounts)
        rows = self.api.all("/buyers", updated_at_from=since or EPOCH, with_sales_reps="true")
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
            rep, rep_email = _reps(b)
            want.update({"Sales_Rep": rep, "Sales_Rep_Email": rep_email, WATERMARK: _iso(g(b, "updated_at"))})
            rep_user = self.users.get((rep_email or "").lower())
            if rep_user:   # the Apex sales rep is a Zoho user: they own the dispensary
                want["Owner"] = {"id": rep_user}
            want = self._keep("Accounts", {k: v for k, v in want.items() if v is not None})
            name = (_s(g(b, "name")) or f"Apex buyer {bid}")[:200]
            a = self.acc.get(bid) or (by_lic.get(mapping.norm(want.get("License_number", ""))) if want.get("License_number") else None) \
                or by_name.get(mapping.norm(name))
            if a is None:
                rec = self._new(dict(want, Account_Name=name, Billing_State=STATE, Billing_Country="United States"))
                if rep_user:
                    rec["Owner"] = {"id": rep_user}
                creates.append((bid, rec))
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
        since = self._from("Products", self.prods)
        rows = self.api.all("/products", updated_at_from=since or EPOCH)
        creates, updates = [], []
        for p in rows:
            pid = _s(g(p, "id"))
            if not pid:
                continue
            cat = (g(p, "category") or {}).get("name") if isinstance(g(p, "category"), dict) else None
            typ = (g(p, "product_type") or {}).get("name") if isinstance(g(p, "product_type"), dict) else None
            brand = (g(p, "brand") or {}).get("name") if isinstance(g(p, "brand"), dict) else None
            strain = _name(g(p, "cultivar"))
            flavour = _name(g(p, "flavor")) or strain
            want = {"Product_Name": (_s(g(p, "name")) or f"Apex product {pid}")[:120], "Product_Code": _s(g(p, "product_sku")),
                    "Brand": _s(brand), "Product_Active": True,
                    "Product_Category": _s(cat), "Sub_Category": _s(typ), "Flavour": flavour,
                    "Strain_Type": _name(g(p, "cultivar_type")), WATERMARK: _iso(g(p, "updated_at")),
                    "Description": " | ".join(x for x in (f"Category: {cat}" if cat else None, f"Type: {typ}" if typ else None,
                                                          None if g(p, "list_to_buyers", default=True) else "Not listed to buyers") if x) or None}
            want = self._keep("Products", {k: v for k, v in want.items() if v is not None})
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
        since = None
        if not self.forced_since and self.has("Deals", WATERMARK):
            marks = self.z.coql_all(f"id, {WATERMARK}", "Deals", f"Market_State = '{STATE}' and {WATERMARK} is not null")
            since = self._from("Deals", marks)
        since = since or self.since.strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = self.api.all("/shipping-orders", updated_at_from=since, with_items="true")
        ids = [_s(g(o, "id")) for o in rows if g(o, "id")]
        deals = self._existing("Deals", self._sel("Deals", "id, Deal_Name, Stage, Amount, Closing_Date, Account_Name, Apex_Order_ID, "
                                                  "Description", [WATERMARK]), ids)
        sos = self._existing("Sales_Orders", "id, Subject, Status, Purchase_Order, Account_Name, Apex_Order_ID, Description", ids)
        shown = False
        for o in rows:
            try:
                shown = self._order(o, deals, sos, shown)
            except Exception as exc:
                self.report.add("Order", "error", _s(g(o, "id")), code=safe_code(exc))
        try:
            self.samples(rows)
        except Exception as exc:
            self.report.add("Sample Drop", "error", "step failed", code=safe_code(exc))

    def samples(self, rows):
        """Order lines marked as samples in Apex -> the Apex Sample Drops module (one record per line)."""
        module = "Apex_Sample_Drops"
        if not self.has(module, "Apex_Item_ID"):
            return
        lines = []
        for o in rows:
            for it in (_items(o) or []):
                if isinstance(it, dict) and (g(it, "order_sample") or g(it, "is_sample")):
                    lines.append((o, it))
        if not lines:
            return
        item_ids = [_s(g(it, "id")) for _, it in lines if g(it, "id")]
        have = {}
        for i in range(0, len(item_ids), 50):
            for r in self.z.coql_all("id, Apex_Item_ID, Quantity, Order_Status, Delivery_Date, Sales_Rep", module,
                                     f"Apex_Item_ID in ({_quote(item_ids[i:i + 50])})"):
                have[r["Apex_Item_ID"]] = r
        creates, updates = [], []
        for o, it in lines:
            iid = _s(g(it, "id"))
            if not iid:
                continue
            acc = self.acc.get(_s((g(o, "buyer") or {}).get("id") if isinstance(g(o, "buyer"), dict) else g(o, "buyer_id")))
            pid = _s(g(it, "product_id"))
            zp = self.prod.get(pid) or {}
            rep, _ = _reps(o)
            pname = _s(g(it, "product_name")) or zp.get("Product_Name") or f"Apex product {pid}"
            acc_name = (acc or {}).get("Account_Name") or "Unknown buyer"
            want = {"Apex_Order_ID": _s(g(o, "id")), "Invoice_Number": _s(g(o, "invoice_number")),
                    "Dispensary": {"id": acc["id"]} if acc and acc.get("id") else None,
                    "Product": {"id": zp["id"]} if zp.get("id") else None, "Product_Name": pname[:255],
                    "Category": zp.get("Product_Category"), "Sub_Category": zp.get("Sub_Category"), "Strain": zp.get("Flavour"),
                    "Quantity": abs(num(g(it, "order_quantity", "quantity"))) or None, "Sample_Size": _s(g(it, "sample_size")),
                    "Order_Date": str(g(o, "order_date") or "")[:10] or None,
                    "Delivery_Date": str(g(o, "delivery_date") or "")[:10] or None,
                    "Order_Status": _name(g(o, "order_status")), "Sales_Rep": rep, WATERMARK: _iso(g(o, "updated_at"))}
            want = self._keep(module, {k: v for k, v in want.items() if v is not None})
            z = have.get(iid)
            if z is None:
                creates.append((iid, self._new(dict(want, Apex_Item_ID=iid, Name=f"Sample - {acc_name} - {pname}"[:120]))))
            else:
                diff = _changed(z, want)
                if diff:
                    updates.append((iid, dict(diff, id=z["id"])))
                else:
                    self.report.add("Sample Drop", "unchanged", iid)
        self._write("Sample Drop", module, creates, updates, lambda r: r.get("Name") or r.get("id"))

    def visit_reps(self):
        """NJ Market Visits get the dispensary's Apex sales rep (Zoho data only, no Apex calls)."""
        if not self.has("Sample_Drops", "Sales_Rep") or not self.has("Accounts", "Sales_Rep"):
            return
        reps = {a["id"]: a.get("Sales_Rep") for a in self.accounts if a.get("Sales_Rep")}
        visits = self.z.coql_all("id, Name, Account, Sales_Rep", "Sample_Drops", f"Market_State = '{STATE}' and Sales_Rep is null")
        updates = [(v["id"], {"id": v["id"], "Sales_Rep": reps[(v.get("Account") or {}).get("id")]})
                   for v in visits if reps.get((v.get("Account") or {}).get("id"))]
        self._write("Market Visit", "Sample_Drops", [], updates, lambda r: r.get("id"))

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
        rep, _ = _reps(o)
        desc = f"Apex order. Status: {status or 'unknown'}. Payment: {g(o, 'payment_status') or 'unknown'}." + (f" Sales rep: {rep}." if rep else "")
        name = acc.get("Account_Name") or ""
        when = str(g(o, "delivery_date") or g(o, "order_date") or "")[:10] or None
        deal_want = {"Deal_Name": f"{ref} - {name}"[:120], "Account_Name": {"id": acc["id"]},
                     "Stage": "Closed Lost" if cancelled else ("Closed Won" if done else "Negotiation/Review"),
                     "Amount": round(_money(g(o, "total")), 2), "Closing_Date": when, "Description": desc,
                     WATERMARK: _iso(g(o, "updated_at"))}
        deal_want = self._keep("Deals", {k: v for k, v in deal_want.items() if v is not None})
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
        if not _items(detail) and _items(o):
            detail = dict(detail or {}, items=_items(o))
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
        for step in (self.buyers, self.products, self.orders, self.visit_reps):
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
