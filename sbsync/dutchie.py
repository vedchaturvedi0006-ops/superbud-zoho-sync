"""Dutchie POS API client (one API key = one store location).

Keys come from the environment only (.env on the PC, GitHub Secrets on GitHub):
  DUTCHIE_KEY_BENSON   Earth's Healing - Benson
  DUTCHIE_KEY_RIVER    Earth's Healing - River
  DUTCHIE_KEY_DOWNTOWN D2 - Downtown
  DUTCHIE_KEY_EASTSIDE D2 - Eastside
"""
import datetime as dt

from . import config
from .http import ApiError, request

BASE = "https://api.pos.dutchie.com"

STORES = {
    "benson": ("Earth's Healing - Benson", "DUTCHIE_KEY_BENSON"),
    "river": ("Earth's Healing - River", "DUTCHIE_KEY_RIVER"),
    "downtown": ("D2 - Downtown", "DUTCHIE_KEY_DOWNTOWN"),
    "eastside": ("D2 - Eastside", "DUTCHIE_KEY_EASTSIDE"),
}

# store group -> (code used in record keys, Store value of the combined rows, member store codes)
# Earth's Healing keeps "All Stores" so the existing dashboards keep working.
GROUPS = {
    "eh": ("all", "All Stores", ("benson", "river")),
    "d2": ("d2all", "D2 - All Stores", ("downtown", "eastside")),
}
# every store in Arizona together (sales month totals only)
ARIZONA = ("az", "Arizona - All Stores")


def group_of(code):
    for g, (_, _, members) in GROUPS.items():
        if code in members:
            return g
    return None


# New Jersey wholesale (Hamilton Grow, JBrothers LLC - NJ): synced into the CRM (Dispensaries,
# Deals, Sales Orders, Products), never into the Arizona retail sales statistics above.
WHOLESALE = {
    "hamilton": ("JBrothers NJ - Hamilton Grow", "DUTCHIE_KEY_NJ"),
}


def wholesale_stores():
    """[(code, label, Dutchie client)] for the wholesale accounts whose key is set."""
    return [(code, label, Dutchie(config.get(env))) for code, (label, env) in WHOLESALE.items() if config.get(env)]


def configured_stores():
    """[(code, label, Dutchie client)] for every store whose key is set."""
    out = []
    for code, (label, env) in STORES.items():
        key = config.get(env)
        if key:
            out.append((code, label, Dutchie(key)))
    return out


class Dutchie:
    def __init__(self, api_key):
        self._auth = (api_key, "")

    def _get(self, path, **params):
        params = {k: v for k, v in params.items() if v is not None}
        resp = request("GET", f"{BASE}{path}", auth=self._auth, params=params,
                       headers={"Accept": "application/json"}, timeout=180, min_interval=0.25)
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = {"raw": resp.text[:300]}
            raise ApiError(f"Dutchie GET {path} -> HTTP {resp.status_code}", resp.status_code, body)
        return resp.json() if resp.content else None

    def whoami(self):
        return self._get("/whoami")

    def transactions(self, start, end, detail=True):
        """Sales between two UTC datetimes (line items, taxes and order ids included)."""
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        return self._get("/reporting/transactions", FromDateUTC=start.strftime(fmt), ToDateUTC=end.strftime(fmt),
                         IncludeDetail=str(detail).lower(), IncludeTaxes="true", IncludeOrderIds="true",
                         IncludeFeesAndDonations="true") or []

    def products(self):
        return self._get("/reporting/products") or []

    def discounts(self):
        """Every deal set up in Dutchie (deleted ones too): name, valid dates, weekdays and hours."""
        return self._get("/reporting/discounts", includeDeleted="true") or []

    def inventory(self):
        return self._get("/reporting/inventory") or []

    def customers(self, since):
        """Customers changed since `since` (only id, sign-up date and type are used)."""
        return self._get("/reporting/customers", fromLastModifiedDateUTC=since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                         includeAnonymous="false") or []

    def customer_list(self, since):
        """Full customer records (address, phone, email, licence) changed since `since`."""
        return self._get("/customer/customers", fromLastModifiedDateUTC=since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                         includeAnonymous="false") or []

    def employees(self):
        return self._get("/employees") or []


def utc_days_ago(days):
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    return now - dt.timedelta(days=days), now
