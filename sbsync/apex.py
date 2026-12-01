"""Apex Trading (New Jersey wholesale) API client - https://app.apextrading.com/api/v1 (Bearer token)."""
from . import config
from .http import ApiError, request

BASE = "https://app.apextrading.com/api/v1"


class Apex:
    def __init__(self, token):
        self.token = token

    def get(self, path, **params):
        resp = request("GET", BASE + path, min_interval=0.1, params=params,
                       headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"})
        if resp.status_code >= 400:
            raise ApiError(f"Apex {path} returned HTTP {resp.status_code}", status=resp.status_code)
        try:
            return resp.json()
        except ValueError:
            raise ApiError(f"Apex {path} did not return JSON", status=resp.status_code)

    def all(self, path, per_page=500, **params):
        out, page = [], 1
        while True:
            body = self.get(path, page=page, per_page=per_page, **params)
            rows = body
            if isinstance(body, dict):
                key = "data" if isinstance(body.get("data"), list) else next(
                    (k for k, v in body.items() if isinstance(v, list) and k not in ("links",)), None)
                rows = body.get(key) if key else []
            if not isinstance(rows, list):
                return []
            out.extend(rows)
            meta = body.get("meta") or {} if isinstance(body, dict) else {}
            if not meta or meta.get("current_page", page) >= meta.get("last_page", page) or not rows:
                return out
            page += 1


def client():
    token = config.get("APEX_API_TOKEN")
    return Apex(token) if token else None


def _shape(rows, limit=60):
    """Field names and value types only (no values) - safe for public logs."""
    keys = {}
    for r in rows[:50]:
        if isinstance(r, dict):
            for k, v in r.items():
                keys.setdefault(k, type(v).__name__)
    return ", ".join(f"{k}:{t}" for k, t in list(keys.items())[:limit])


PROBE = ["/welcome", "/buyers", "/companies", "/products", "/batches", "/orders", "/shipping-orders",
         "/invoices", "/order-items", "/contacts", "/users", "/brands", "/product-types", "/order-statuses"]


def check():
    api = client()
    if not api:
        print("APEX_API_TOKEN is not set.")
        return 1
    for path in PROBE:
        try:
            body = api.get(path, per_page=5, updated_at_from="1970-01-01T00:00:00Z")
        except ApiError as exc:
            print(f"{path}: {exc}")
            continue
        lkey = None
        if isinstance(body, dict):
            lkey = "data" if isinstance(body.get("data"), list) else next(
                (k for k, v in body.items() if isinstance(v, list) and v and isinstance(v[0], dict)), None)
        if lkey:
            total = (body.get("meta") or {}).get("total")
            print(f"{path}: OK, list under '{lkey}', total={total}, top keys: {', '.join(body.keys())} | fields: {_shape(body[lkey])}")
            for r in body[lkey][:1]:
                for k, v in (r.items() if isinstance(r, dict) else []):
                    if isinstance(v, list) and v and isinstance(v[0], dict):
                        print(f"   {path}.{k}[]: {_shape(v)}")
                    elif isinstance(v, dict):
                        print(f"   {path}.{k}{{}}: {_shape([v])}")
        elif isinstance(body, dict):
            print(f"{path}: OK (object) keys: {', '.join(list(body.keys())[:40])}")
            perms = body.get("permissions") or body.get("data", {}).get("permissions") if isinstance(body.get("data"), dict) else body.get("permissions")
            if isinstance(perms, list):
                print(f"   permissions: {', '.join(map(str, perms))[:800]}")
        else:
            print(f"{path}: OK ({type(body).__name__})")
    return 0
