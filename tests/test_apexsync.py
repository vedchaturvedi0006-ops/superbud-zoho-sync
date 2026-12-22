import copy
import re
import unittest

from sbsync.apexsync import ApexSync

NEW = {"Sales_Rep", "Sales_Rep_Email", "Apex_Updated_At", "Apex_Item_ID"}


class FakeZoho:
    def __init__(self, new_fields=True):
        self.db = {m: {} for m in ("Accounts", "Products", "Contacts", "Deals", "Sales_Orders", "Apex_Sample_Drops", "Sample_Drops")}
        self.writes, self.n, self.new_fields = [], 0, new_fields

    def users(self):
        return [{"id": "HEM", "email": "hemp@jbrrothers.com"}, {"id": "REP", "email": "rep@apex.com"}]

    def _call(self, method, path, json=None, **kw):
        field = re.search(r"select (\w+) from (\w+)", json["select_query"])
        if field.group(1) in NEW and not self.new_fields:
            raise RuntimeError("INVALID_QUERY")
        return {}

    def coql_all(self, select, module, where="id is not null"):
        rows = [copy.deepcopy(r) for r in self.db[module].values()]
        if "Market_State = 'New Jersey'" in where:
            rows = [r for r in rows if r.get("Market_State") == "New Jersey"]
        m = re.search(r"(Apex_\w+_ID) in \((.*)\)", where)
        if m:
            ids = set(re.findall(r"'([^']*)'", m.group(2)))
            rows = [r for r in rows if r.get(m.group(1)) in ids]
        if "Sales_Rep is null" in where:
            rows = [r for r in rows if not r.get("Sales_Rep")]
        if "Apex_Updated_At is not null" in where:
            rows = [r for r in rows if r.get("Apex_Updated_At")]
        return rows

    def create(self, module, recs):
        out = []
        for r in recs:
            self.n += 1
            rid = f"{module}-{self.n}"
            self.db[module][rid] = dict(copy.deepcopy(r), id=rid)
            self.writes.append(("create", module, r))
            out.append({"status": "success", "details": {"id": rid}})
        return out

    def update(self, module, recs):
        for r in recs:
            self.db[module][r["id"]].update(copy.deepcopy(r))
            self.writes.append(("update", module, r))
        return [{"status": "success"} for _ in recs]


class FakeApex:
    def __init__(self):
        self.calls = []

    def all(self, path, **kw):
        self.calls.append((path, kw))
        return {"/buyers": [{"id": 7, "name": "Garden State Dispo", "state_license": "RE-1", "updated_at": "2026-12-10T10:00:00Z",
                             "sales_reps": [{"id": 1, "name": "Rita Rep", "email": "rep@apex.com"}]}],
                "/products": [{"id": 50, "name": "Blue Dream 3.5g", "product_sku": "BD35", "brand": {"name": "Hamilton"},
                               "category": {"name": "Flower"}, "product_type": {"name": "Eighths"}, "cultivar": {"name": "Blue Dream"},
                               "cultivar_type": {"name": "Hybrid"}, "updated_at": "2026-12-09T08:00:00Z"}],
                "/shipping-orders": [{"id": 900, "invoice_number": "1001", "total": "$1,250.00", "cancelled": False,
                                      "order_status": {"name": "Delivered"}, "buyer": {"id": 7}, "order_date": "2026-12-01",
                                      "delivery_date": "2026-12-03", "updated_at": "2026-12-11T09:00:00Z",
                                      "sales_reps": [{"name": "Rita Rep", "email": "rep@apex.com"}],
                                      "items": [{"id": 1, "product_id": 50, "order_quantity": 25, "order_price": "$50.00"},
                                                {"id": 2, "product_id": 50, "order_quantity": 2, "order_sample": True, "sample_size": "1g"}]}]}[path]

    def get(self, path, **kw):
        return {"order": {"id": 900, "buyer_contact_name": "Ana Ruiz", "buyer_contact_email": "ana@x.com"}}


class ApexSyncTests(unittest.TestCase):
    def test_reps_categories_samples_and_incremental(self):
        z, api = FakeZoho(), FakeApex()
        z.db["Sample_Drops"]["V1"] = {"id": "V1", "Market_State": "New Jersey", "Account": None}
        ApexSync(z, api, live=True).run()
        acc = next(a for a in z.db["Accounts"].values())
        self.assertEqual((acc["Sales_Rep"], acc["Sales_Rep_Email"], acc["Owner"]), ("Rita Rep", "rep@apex.com", {"id": "REP"}))
        prod = next(iter(z.db["Products"].values()))
        self.assertEqual((prod["Product_Category"], prod["Sub_Category"], prod["Flavour"], prod["Strain_Type"]),
                         ("Flower", "Eighths", "Blue Dream", "Hybrid"))
        samples = list(z.db["Apex_Sample_Drops"].values())
        self.assertEqual(len(samples), 1)
        s = samples[0]
        self.assertEqual((s["Apex_Item_ID"], s["Quantity"], s["Sample_Size"], s["Category"], s["Dispensary"], s["Sales_Rep"]),
                         ("2", 2, "1g", "Flower", {"id": acc["id"]}, "Rita Rep"))
        so = next(iter(z.db["Sales_Orders"].values()))
        self.assertEqual(len(so["Ordered_Items"]), 2)
        # first run asks Apex for everything; the next run only for changes since the newest one stored (minus an hour)
        self.assertEqual(api.calls[0], ("/buyers", {"updated_at_from": "1970-01-01T00:00:00Z", "with_sales_reps": "true"}))
        api.calls.clear(); z.writes.clear()
        ApexSync(z, api, live=True).run()
        froms = {p: kw["updated_at_from"] for p, kw in api.calls}
        self.assertEqual(froms, {"/buyers": "2026-12-10T09:00:00Z", "/products": "2026-12-09T07:00:00Z",
                                 "/shipping-orders": "2026-12-11T08:00:00Z"})
        self.assertEqual(z.writes, [])

    def test_visit_gets_dispensary_rep(self):
        z, api = FakeZoho(), FakeApex()
        ApexSync(z, api, live=True).run()
        acc = next(a for a in z.db["Accounts"].values())
        z.db["Sample_Drops"]["V1"] = {"id": "V1", "Market_State": "New Jersey", "Account": {"id": acc["id"]}}
        ApexSync(z, api, live=True).run()
        self.assertEqual(z.db["Sample_Drops"]["V1"]["Sales_Rep"], "Rita Rep")

    def test_works_before_new_fields_exist(self):
        z, api = FakeZoho(new_fields=False), FakeApex()
        ApexSync(z, api, live=True).run()
        acc = next(a for a in z.db["Accounts"].values())
        self.assertNotIn("Sales_Rep", acc)
        self.assertNotIn("Apex_Updated_At", acc)
        self.assertEqual(z.db["Apex_Sample_Drops"], {})


if __name__ == "__main__":
    unittest.main()

class RejectingZoho(FakeZoho):
    """Zoho that rejects a bad phone on dispensaries and an email that already exists on contacts."""
    def create(self, module, recs):
        out = []
        for r in recs:
            if module == "Accounts" and r.get("Phone") == "bad":
                out.append({"status": "error", "code": "INVALID_DATA", "details": {"api_name": "Phone"}})
            elif module == "Contacts":
                out.append({"status": "error", "code": "DUPLICATE_DATA", "details": {"api_name": "Email", "duplicate_record": {"id": "C-OLD"}}})
            else:
                out.extend(FakeZoho.create(self, module, [r]))
        return out


class RejectionTests(unittest.TestCase):
    def test_bad_phone_dropped_and_existing_contact_linked(self):
        api = FakeApex()
        base = api.all
        api.all = lambda path, **kw: [dict(b, phone="bad") for b in base(path, **kw)] if path == "/buyers" else base(path, **kw)
        z = RejectingZoho()
        rep = ApexSync(z, api, live=True).run()
        accs = list(z.db["Accounts"].values())
        self.assertEqual(len(accs), 1)
        self.assertNotIn("Phone", accs[0])
        deal = list(z.db["Deals"].values())[0]
        self.assertEqual(deal.get("Contact_Name"), {"id": "C-OLD"})
