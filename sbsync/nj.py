"""New Jersey wholesale (Dutchie, Hamilton Grow) -> Zoho CRM.

Kept apart from Michigan (Superbud): every record carries Market_State = "New Jersey" and is
linked only by its Dutchie id (Dutchie_Customer_ID / Dutchie_Product_ID / Dutchie_Transaction_ID),
so a New Jersey product or store is never merged with a Michigan one of the same name.
Every New Jersey record is owned by NJ_OWNER_EMAIL, so the Michigan user does not see them.

  Dutchie customer      -> Dispensary (Account) + Contact when a person's name is given
  Dutchie product       -> Product (price, stock, SKU kept current)
  Dutchie wholesale sale-> Deal (Closed Won) + Sales Order (Delivered) with line items
  voided sale           -> Deal Closed Lost + Sales Order Cancelled
  return / refund       -> Deal "Return" (Closed Lost)
"""
import datetime as dt
from zoneinfo import ZoneInfo

from . import config, mapping
from .retail import g, local_time, num
from .sync import Report, _changed, safe_code
from .zoho import first_id

STATE = "New Jersey"
SOURCE = "Dutchie NJ"
DEAL_HEADER = ("Stage", "Amount", "Closing_Date", "Account_Name", "Deal_Name", "Dutchie_Invoice_Number",
               "Dutchie_Sold_By", "Market_State", "Sync_Source")  # Deal Description is not kept by this layout
SO_HEADER = ("Status", "Subject", "Purchase_Order", "Account_Name", "Deal_Name", "Dutchie_Invoice_Number",
             "Dutchie_Sold_By", "Description", "Market_State", "Sync_Source")


def _s(value):
    return str(value).strip() if value not in (None, "") else None


def _chunks(items, size):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _quote(values):
    return ", ".join("'" + str(v).replace("'", "\\'") + "'" for v in values)


class NJSync:
    def __init__(self, zoho, dutchie, live=False, since=None, until=None):
        self.z, self.d, self.live = zoho, dutchie, live
        self.report = Report()
        self.until = until or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.since = since or self.until - dt.timedelta(days=config.NJ_LOOKBACK_DAYS())

    # -- setup ------------------------------------------------------------------
    def load(self):
        users = {u["email"].lower(): u["id"] for u in self.z.users() if u.get("email")}
        uid = users.get(config.NJ_OWNER_EMAIL().lower())
        self.owner = {"id": uid} if uid else None
        if not uid:
            self.report.add("Setup", "error", "NJ owner is not a Zoho user", code="NJ_OWNER_EMAIL")
        self.tz = ZoneInfo((self.d.whoami() or {}).get("timeZone") or "America/New_York")
        nj = f"Market_State = '{STATE}'"
        self.accounts = self.z.coql_all("id, Account_Name, License_number, Dutchie_Customer_ID, Phone, Website, "
                                        "Billing_Street, Billing_City, Billing_State, Billing_Code, Billing_Country, "
                                        "Category_Classification, Description, Market_State", "Accounts", nj)
        self.acc_by_cust = {a["Dutchie_Customer_ID"]: a for a in self.accounts if a.get("Dutchie_Customer_ID")}
        self.contacts = self.z.coql_all("id, First_Name, Last_Name, Email, Phone, Mobile, Dutchie_Customer_ID, "
                                        "Account_Name, Market_State", "Contacts", nj)
        self.con_by_cust = {c["Dutchie_Customer_ID"]: c for c in self.contacts if c.get("Dutchie_Customer_ID")}
        self.products = self.z.coql_all("id, Product_Name, Product_Code, Dutchie_Product_ID, Unit_Price, Qty_in_Stock, "
                                        "Brand, Product_Active, Description, Market_State", "Products", nj)
        self.prod_by_pid = {p["Dutchie_Product_ID"]: p for p in self.products if p.get("Dutchie_Product_ID")}

    def _new(self, record):
        record["Market_State"] = STATE
        if self.owner:
            record["Owner"] = self.owner
        return record

    def _write(self, kind, module, creates, updates, label_of):
        """creates/updates: [(key, record)]; returns {key: new id} for creates."""
        new_ids = {}
        for call, items, outcome in ((self.z.create, creates, "created"), (self.z.update, updates, "updated")):
            if not items:
                continue
            results = call(module, [r for _, r in items])
            if module == "Products" and outcome == "created":
                results = self._retry_duplicate_names(items, results)
            elif module == "Products":
                # renaming would clash with another product: keep the Zoho name, apply the rest
                clash = [i for i, res in enumerate(results) if res.get("code") == "DUPLICATE_DATA"
                         and items[i][1].pop("Product_Name", None) is not None and len(items[i][1]) > 1]
                if clash:
                    results = list(results)
                    for i, res in zip(clash, self.z.update(module, [items[i][1] for i in clash])):
                        results[i] = res
            for (key, rec), res in zip(items, results):
                if res.get("status") in ("success", "dry_run"):
                    self.report.add(kind, outcome, label_of(rec))
                    if outcome == "created":
                        new_ids[key] = (res.get("details") or {}).get("id")
                else:
                    self.report.add(kind, "error", label_of(rec), code=safe_code(res))
        return new_ids

    def _retry_duplicate_names(self, items, results):
        """Zoho allows each product name only once. A New Jersey product whose name is already
        taken gets its SKU (or Dutchie id) added in brackets and is created again."""
        retry = [i for i, res in enumerate(results)
                 if res.get("code") == "DUPLICATE_DATA" and (res.get("details") or {}).get("api_name") == "Product_Name"]
        if not retry:
            return results
        for i in retry:
            rec = items[i][1]
            tag = rec.get("Product_Code") or f"ID {rec.get('Dutchie_Product_ID')}"
            rec["Product_Name"] = f"{rec['Product_Name'][:120 - len(tag) - 3]} ({tag})"
        again = self.z.create("Products", [items[i][1] for i in retry])
        results = list(results)
        for i, res in zip(retry, again):
            results[i] = res
        # same name and SKU taken too: use the Dutchie id, which is unique
        last = [i for i in retry if results[i].get("code") == "DUPLICATE_DATA"]
        for i in last:
            rec = items[i][1]
            tag = f"ID {rec.get('Dutchie_Product_ID')}"
            base = rec["Product_Name"].rpartition(" (")[0] or rec["Product_Name"]
            rec["Product_Name"] = f"{base[:120 - len(tag) - 3]} ({tag})"
        if last:
            for i, res in zip(last, self.z.create("Products", [items[i][1] for i in last])):
                results[i] = res
        return results

    # -- customers ----------------------------------------------------------------
    def sync_customers(self):
        customers = self.d._get("/customer/customers", includeAnonymous="false") or []
        self.cust_by_id = {}
        by_licence = {mapping.norm(a.get("License_number") or ""): a for a in self.accounts if a.get("License_number")}
        by_name = {mapping.norm(a.get("Account_Name") or ""): a for a in self.accounts}
        creates, updates = [], []
        for c in customers:
            cid = _s(g(c, "customerId", "id"))
            if not cid:
                continue
            self.cust_by_id[cid] = c
            person = " ".join(x for x in (g(c, "firstName"), g(c, "lastName")) if x).strip()
            name = (_s(g(c, "name")) or person or f"Dutchie customer {cid}")[:200]
            licence = _s(g(c, "mmjidNumber"))
            street = ", ".join(x for x in (g(c, "address1"), g(c, "address2")) if x) or None
            wanted = {
                "Dutchie_Customer_ID": cid, "License_number": licence,
                "Phone": _s(g(c, "phone", "cellPhone")),
                "Billing_Street": street, "Billing_City": _s(g(c, "city")),
                "Billing_State": mapping.state_name(_s(g(c, "state"))), "Billing_Code": _s(g(c, "postalCode")),
                "Billing_Country": "United States" if street or g(c, "city") else None,
                "Category_Classification": _s(g(c, "customerType")),
                "Description": _s(g(c, "notes")),
            }
            if str(g(c, "status", default="")).lower() == "archived":
                wanted["Description"] = ("Archived in Dutchie. " + (wanted["Description"] or "")).strip()
            wanted = {k: v for k, v in wanted.items() if v is not None}
            acc = self.acc_by_cust.get(cid) or (by_licence.get(mapping.norm(licence)) if licence else None) \
                or by_name.get(mapping.norm(name))
            if acc is None:
                creates.append((cid, self._new(dict(wanted, Account_Name=name))))
                continue
            self.acc_by_cust[cid] = acc
            diff = _changed(acc, wanted)
            if diff:
                updates.append((cid, dict(diff, id=acc["id"])))
                acc.update(diff)
            else:
                self.report.add("Dispensary", "unchanged", acc.get("Account_Name") or cid)
        new = self._write("Dispensary", "Accounts", creates, updates,
                          lambda r: r.get("Account_Name") or r.get("Dutchie_Customer_ID") or r.get("id"))
        for (cid, rec) in creates:
            if new.get(cid):
                self.acc_by_cust[cid] = dict(rec, id=new[cid])
        self.sync_contacts(customers)

    def sync_contacts(self, customers):
        creates, updates = [], []
        for c in customers:
            cid = _s(g(c, "customerId", "id"))
            first, last = _s(g(c, "firstName")), _s(g(c, "lastName"))
            acc = self.acc_by_cust.get(cid)
            if not cid or not (first or last) or not acc:
                continue
            wanted = {"Dutchie_Customer_ID": cid, "First_Name": first, "Last_Name": last or first,
                      "Email": _s(g(c, "emailAddress", "email")), "Phone": _s(g(c, "phone")),
                      "Mobile": _s(g(c, "cellPhone")), "Account_Name": {"id": acc["id"]}}
            wanted = {k: v for k, v in wanted.items() if v is not None}
            con = self.con_by_cust.get(cid)
            if con is None:
                creates.append((cid, self._new(wanted)))
                continue
            diff = _changed(con, wanted)
            if diff:
                updates.append((cid, dict(diff, id=con["id"])))
        new = self._write("Contact", "Contacts", creates, updates,
                          lambda r: " ".join(x for x in (r.get("First_Name"), r.get("Last_Name")) if x) or r.get("id"))
        for cid, rec in creates:
            if new.get(cid):
                self.con_by_cust[cid] = dict(rec, id=new[cid])

    # -- products -----------------------------------------------------------------
    def _product_record(self, p, stock):
        bits = [f"{k}: {v}" for k, v in (("Category", g(p, "masterCategory", "category")),
                                          ("Type", g(p, "category")), ("Strain", g(p, "strain")),
                                          ("Vendor", g(p, "vendorName", "vendor"))) if v]
        rec = {
            "Product_Name": (_s(g(p, "productName", "name")) or f"Dutchie product {g(p, 'productId')}")[:120],
            "Product_Code": _s(g(p, "sku")),
            "Unit_Price": round(num(g(p, "price", "unitPrice", "recPrice", "medPrice")), 2) or None,
            "Qty_in_Stock": max(0, round(stock, 2)) if stock is not None else None,
            "Brand": _s(g(p, "brandName", "brand")),
            # Zoho refuses inactive products on Sales Orders, so they stay active in Zoho and the
            # Dutchie status is shown in the description instead
            "Product_Active": True,
            "Description": " | ".join(bits + ([] if g(p, "isActive", default=True) else ["Inactive in Dutchie"]))[:2000]
            or None,
        }
        return {k: v for k, v in rec.items() if v is not None}

    def sync_products(self):
        products = self.d.products()
        stock = {}
        for row in self.d.inventory():
            pid = _s(g(row, "productId"))
            if pid:
                stock[pid] = stock.get(pid, 0) + num(g(row, "quantityAvailable", "quantity"))
        creates, updates = [], []
        self.dutchie_products = {}
        for p in products:
            pid = _s(g(p, "productId", "id"))
            if not pid:
                continue
            self.dutchie_products[pid] = p
            wanted = self._product_record(p, stock.get(pid, 0))
            zp = self.prod_by_pid.get(pid)
            if zp is None:
                creates.append((pid, self._new(dict(wanted, Dutchie_Product_ID=pid))))
                continue
            have = zp.get("Product_Name") or ""
            if have != wanted["Product_Name"] and have.endswith(")") and \
                    have.startswith(wanted["Product_Name"][:max(1, len(have) - len(have.rpartition(" (")[2]) - 2)]):
                wanted.pop("Product_Name")  # name was made unique with its SKU; keep it
            diff = _changed(zp, wanted)
            if diff:
                updates.append((pid, dict(diff, id=zp["id"])))
            else:
                self.report.add("Product", "unchanged", have or pid)
        new = self._write("Product", "Products", creates, updates, lambda r: r.get("Product_Name") or r.get("id"))
        for pid, rec in creates:
            if new.get(pid):
                self.prod_by_pid[pid] = dict(rec, id=new[pid])

    def _product_for_line(self, item):
        """Zoho product id for a sale line; creates the product if Dutchie no longer lists it."""
        pid = _s(g(item, "productId"))
        if not pid:
            return None
        if pid not in self.prod_by_pid:
            rec = self._new({"Dutchie_Product_ID": pid, "Product_Active": True, "Description": "Inactive in Dutchie",
                             "Product_Name": (_s(g(item, "productName")) or f"Dutchie product {pid}")[:120],
                             "Product_Code": _s(g(item, "sku"))})
            rec = {k: v for k, v in rec.items() if v is not None}
            new = self._write("Product", "Products", [(pid, rec)], [], lambda r: r.get("Product_Name"))
            if not new.get(pid):
                return None
            self.prod_by_pid[pid] = dict(rec, id=new[pid])
        return self.prod_by_pid[pid]["id"]

    # -- orders -------------------------------------------------------------------
    def fetch_transactions(self):
        out, start = [], self.since
        while start < self.until:
            end = min(start + dt.timedelta(days=31), self.until)
            out.extend(self.d.transactions(start, end, detail=True))
            start = end
        seen, txs = set(), []
        for t in out:
            tid = _s(g(t, "transactionId", "id"))
            if tid and tid not in seen:
                seen.add(tid)
                txs.append(t)
        return txs

    def _existing(self, module, fields, tids):
        found = {}
        for chunk in _chunks(tids, 50):
            for r in self.z.coql_all(fields, module, f"Dutchie_Transaction_ID in ({_quote(chunk)})"):
                found[r["Dutchie_Transaction_ID"]] = r
        return found

    def sync_orders(self):
        txs = self.fetch_transactions()
        tids = [_s(g(t, "transactionId", "id")) for t in txs]
        deals = self._existing("Deals", "id, Deal_Name, Stage, Amount, Closing_Date, Account_Name, Dutchie_Transaction_ID, "
                               "Dutchie_Invoice_Number, Dutchie_Sold_By, Description, Market_State, Sync_Source", tids)
        orders = self._existing("Sales_Orders", "id, Subject, Status, Purchase_Order, Account_Name, Deal_Name, "
                                "Dutchie_Transaction_ID, Dutchie_Invoice_Number, Dutchie_Sold_By, Description, "
                                "Market_State, Sync_Source", tids)
        employees = {_s(g(e, "userId", "employeeId", "id")): e for e in (self.d.employees() or [])}
        had_deal = {(r.get("Account_Name") or {}).get("id") for r in deals.values()}
        for t in sorted(txs, key=lambda x: str(g(x, "transactionDate", default=""))):
            try:
                self._one_order(t, deals, orders, employees, had_deal)
            except Exception as exc:  # one bad order must not stop the rest
                self.report.add("Order", "error", _s(g(t, "transactionId")), code=safe_code(exc))

    def _one_order(self, t, deals, orders, employees, had_deal):
        tid = _s(g(t, "transactionId", "id"))
        cid = _s(g(t, "customerId"))
        acc = self.acc_by_cust.get(cid)
        if acc is None or not acc.get("id"):
            self.report.add("Order", "needs review", f"{tid}: customer not in Zoho yet")
            return
        void = g(t, "isVoid", default=False) is True or bool(g(t, "voidDate"))
        returned = bool(g(t, "isReturn", default=False))
        invoice = _s(g(t, "invoiceNumber", "invoiceName")) or tid
        ref = f"DT-{invoice}"
        when = local_time(t, self.tz)
        items = g(t, "items", default=[]) or []
        total = abs(num(g(t, "total", "totalPrice", default=None)) or
                    (num(g(t, "subtotal")) - num(g(t, "totalDiscount")) + num(g(t, "tax", "totalTax"))))
        emp = employees.get(_s(g(t, "employeeId", "completedByUserId", "responsibleForSaleUserId"))) or {}
        sold_by = _s(g(emp, "fullName", "name", "loginId")) or _s(g(t, "employeeName", "completedByUser"))
        status = "Voided" if void else ("Return" if returned else "Completed")
        acc_name = acc.get("Account_Name") or cid
        deal_wanted = {
            "Deal_Name": f"{ref}{' - Return' if returned else ''} - {acc_name}"[:120],
            "Account_Name": {"id": acc["id"]},
            "Stage": "Closed Lost" if (void or returned) else "Closed Won",
            "Amount": round(total, 2),
            "Closing_Date": f"{when:%Y-%m-%d}" if when else None,
            "Dutchie_Invoice_Number": invoice, "Dutchie_Sold_By": sold_by,
            "Description": f"Dutchie wholesale {status.lower()}, {len(items)} line(s)."
                           + (f" Voided {str(g(t, 'voidDate'))[:10]}." if void and g(t, "voidDate") else ""),
            "Market_State": STATE, "Sync_Source": SOURCE,
        }
        deal_wanted = {k: v for k, v in deal_wanted.items() if v is not None}
        con = self.con_by_cust.get(cid)
        deal = deals.get(tid)
        if deal is None:
            rec = self._new(dict(deal_wanted, Dutchie_Transaction_ID=tid,
                                 Type="Existing Business" if acc["id"] in had_deal else "New Business"))
            if con and con.get("id"):
                rec["Contact_Name"] = {"id": con["id"]}
            new_id = first_id(self.z.create("Deals", [rec]))
            if not new_id:
                self.report.add("Deal", "error", ref)
                return
            deal = dict(rec, id=new_id)
            deals[tid] = deal
            had_deal.add(acc["id"])
            self.report.add("Deal", "created", f"{rec['Deal_Name']} - {rec['Stage']}")
        else:
            diff = _changed(deal, {k: v for k, v in deal_wanted.items() if k in DEAL_HEADER})
            if diff:
                self.z.update("Deals", [dict(diff, id=deal["id"])])
                self.report.add("Deal", "updated", f"{ref} ({', '.join(diff)})")
            else:
                self.report.add("Deal", "unchanged", ref)
        if returned:
            return  # refunds are recorded on the Deal only

        so_wanted = {
            "Subject": f"{ref} - {acc_name}"[:120], "Purchase_Order": ref,
            "Status": "Cancelled" if void else "Delivered",
            "Account_Name": {"id": acc["id"]}, "Deal_Name": {"id": deal["id"]},
            "Dutchie_Invoice_Number": invoice, "Dutchie_Sold_By": sold_by,
            "Description": deal_wanted["Description"], "Market_State": STATE, "Sync_Source": SOURCE,
        }
        so_wanted = {k: v for k, v in so_wanted.items() if v is not None}
        so = orders.get(tid)
        if so is not None:
            diff = _changed(so, so_wanted)
            if diff:
                self.z.update("Sales_Orders", [dict(diff, id=so["id"])])
                self.report.add("Sales Order", "updated", f"{ref} ({', '.join(diff)})")
            else:
                self.report.add("Sales Order", "unchanged", ref)
            return
        lines = []
        for it in items:
            prod_id = self._product_for_line(it)
            if not prod_id:
                continue
            qty = abs(num(g(it, "quantity"))) or 1
            lines.append({"Product_Name": {"id": prod_id}, "Quantity": qty,
                          "List_Price": round(abs(num(g(it, "unitPrice"))) or abs(num(g(it, "totalPrice"))) / qty, 2),
                          "Discount": round(abs(num(g(it, "totalDiscount"))), 2)})
        if not lines:
            self.report.add("Sales Order", "needs review", f"{ref}: no line items")
            return
        rec = self._new(dict(so_wanted, Dutchie_Transaction_ID=tid, Ordered_Items=lines))
        if con and con.get("id"):
            rec["Contact_Name"] = {"id": con["id"]}
        results = self.z.create("Sales_Orders", [rec])
        if first_id(results):
            orders[tid] = rec
            self.report.add("Sales Order", "created", f"{ref}: {len(lines)} line(s)")
        else:
            self.report.add("Sales Order", "error", ref, code=safe_code({"data": results}))

    def run(self):
        self.load()
        if not self.owner:
            return self.report
        for step in (self.sync_customers, self.sync_products, self.sync_orders):
            try:
                step()
            except Exception as exc:
                self.report.add(step.__name__, "error", "step failed", code=safe_code(exc))
        return self.report
