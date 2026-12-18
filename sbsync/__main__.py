"""Command line:

  python -m sbsync auth <grant_code>   one-time: save the Zoho refresh token
  python -m sbsync check               test both connections (reads only)
  python -m sbsync run                 run the sync (dry run unless LIVE=true in .env)
  python -m sbsync run --live          run and write to Zoho, this run only
  python -m sbsync schema Order        show the real fields of a Superbud type
  python -m sbsync dutchie-check       test the Dutchie store keys (reads only)
  python -m sbsync retail              Dutchie sales -> Zoho "Retail Sales Stats" (this month)
  python -m sbsync retail --backfill   same, for all history Dutchie has
  python -m sbsync nj                  New Jersey Dutchie wholesale -> Zoho CRM (dry run unless LIVE)
  python -m sbsync nj --live --when-due  live, but only every NJ_EVERY_MINUTES (for the frequent run)
  python -m sbsync nj --from=2024-01-01  also import older orders from that date
  python -m sbsync day-report --dates=2025-11-28,2026-11-27 --stores=benson,river
                                       one-off: sales by category for those days -> Zoho ("Day Category")
"""
import datetime as dt
import json
import os
import sys
import traceback

from . import config
from .http import ApiError

LOG_DIR = config.ROOT / "logs"
LOCK = config.ROOT / ".sync.lock"


def _log(text, name):
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"{dt.datetime.now():%Y-%m-%d_%H%M%S}_{name}.txt"
    path.write_text(text, encoding="utf-8")
    # keep the newest 500 logs
    logs = sorted(LOG_DIR.glob("*.txt"))
    for old in logs[:-500]:
        old.unlink()
    return path


def cmd_auth(code):
    from .zoho import exchange_grant_code
    token = exchange_grant_code(code)
    config.save_env_value("ZOHO_REFRESH_TOKEN", token)
    print("Zoho refresh token saved to .env. Next: python -m sbsync check")


def _safe_code(exc):
    """Error type + HTTP status + API error code only - no record data (logs are public)."""
    parts = [type(exc).__name__]
    status = getattr(exc, "status", None)
    if status:
        parts.append(f"HTTP {status}")
    body = getattr(exc, "body", None)
    code = None
    if isinstance(body, dict):
        code = body.get("error") or body.get("code")
        errs = body.get("errors")
        if not code and isinstance(errs, list) and errs and isinstance(errs[0], dict):
            code = (errs[0].get("extensions") or {}).get("code")
    elif str(exc).startswith("SUPERBUD_API_KEY is missing"):
        code = "SUPERBUD_API_KEY missing"
    if code:
        parts.append(str(code)[:60])
    return ", ".join(parts)


def _err(exc):
    return _safe_code(exc) + " (details hidden in public logs)" if config.QUIET_OUTPUT() else str(exc)


def cmd_check():
    from .superbud import Superbud
    from .zoho import Zoho
    ok = True
    missing = [k for k in ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN") if not config.get(k)]
    try:
        if missing:
            raise ApiError(f"{', '.join(missing)} empty in .env. Add the Self Client ID/secret, then run: "
                           "python -m sbsync auth <grant_code>")
        z = Zoho()
        accounts = z.coql_all("id, Account_Name", "Accounts")
        print(f"Zoho OK        - {len(accounts)} Dispensaries readable")
    except ApiError as exc:
        ok = False
        print(f"Zoho FAILED    - {_err(exc)}")
    try:
        sb = Superbud()
        did = sb.distributor_id()
        print(f"Superbud OK    - distributor {'found' if config.QUIET_OUTPUT() else 'id ' + did}")
        for label, fn in (("locations", sb.customer_locations), ("products", sb.products)):
            try:
                print(f"  {label:<10} {len(fn())} found")
            except ApiError as exc:
                ok = False
                print(f"  {label:<10} FAILED: {_err(exc)}")
        try:
            since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=config.ORDER_LOOKBACK_DAYS())) \
                .strftime("%Y-%m-%dT%H:%M:%SZ")
            print(f"  {'orders':<10} {len(sb.orders_since(since))} found in the last {config.ORDER_LOOKBACK_DAYS()} days")
        except ApiError as exc:
            ok = False
            print(f"  {'orders':<10} FAILED: {_err(exc)}")
    except ApiError as exc:
        ok = False
        print(f"Superbud FAILED - {_err(exc)}")
    print("All checks passed." if ok else "Some checks failed - see above.")
    return 0 if ok else 1


def cmd_run(live_flag):
    from .superbud import Superbud
    from .sync import Sync
    from .zoho import Zoho
    live = live_flag or config.LIVE()
    if LOCK.exists() and (dt.datetime.now().timestamp() - LOCK.stat().st_mtime) < 3600:
        print("Another sync is still running (remove .sync.lock if that is wrong).")
        return 1
    LOCK.write_text(str(os.getpid()))
    try:
        zoho = Zoho(live=live)
        sync = Sync(zoho, Superbud(), live=live)
        report = sync.run()
        text = report.render(live)
        if not live:
            text += "\n\nWOULD WRITE TO ZOHO:\n" + json.dumps(zoho.writes, indent=2, default=str)
        path = _log(text, "live" if live else "dryrun")
        quiet = config.QUIET_OUTPUT()
        print(report.render(live, details=not quiet))
        if not quiet:
            print(f"\nFull report: {path}")
        return 1 if any(k.endswith(": error") for k in report.counts) else 0
    except Exception as exc:
        path = _log(traceback.format_exc(), "crash")
        if config.QUIET_OUTPUT():
            # error text can contain record data, so only the error type goes to public logs
            print(f"Sync crashed ({_safe_code(exc)}). Run it on your PC to see the details.")
            return 1
        print(f"Sync crashed - details in {path}")
        raise
    finally:
        LOCK.unlink(missing_ok=True)


def _fields(rows):
    keys = set()
    for row in rows[:200]:
        if isinstance(row, dict):
            keys |= set(row)
    return ", ".join(sorted(keys)) or "-"


def _how_many(n):
    """Exact counts on the PC; only a rough size in public GitHub logs."""
    if not config.QUIET_OUTPUT():
        return str(n)
    return "none" if n == 0 else ("some (under 100)" if n < 100 else "100 or more")


# Labels only (no names, emails or money) - safe to show in public logs
_ENUM_FIELDS = ("orderType", "orderSource", "transactionType", "isReturn", "isVoid", "isMedical",
                "customerTypeId", "customerType", "status", "state", "category", "masterCategory",
                "productCategory", "unitWeightUnit")


def _labels(rows, field):
    vals = {str(r.get(field)) for r in rows if isinstance(r, dict) and r.get(field) not in (None, "")}
    return ", ".join(sorted(vals)[:25])


def cmd_dutchie_check():
    from .dutchie import STORES, WHOLESALE, configured_stores, utc_days_ago, wholesale_stores
    stores = configured_stores() + wholesale_stores()
    if not stores:
        print("No Dutchie keys set. Add DUTCHIE_KEY_BENSON, DUTCHIE_KEY_RIVER, DUTCHIE_KEY_DOWNTOWN, DUTCHIE_KEY_EASTSIDE as secrets.")
        return 1
    ok = True
    for code, label, d in stores:
        print(f"\n=== {label} ===")
        try:
            who = d.whoami() or {}
            name = str(who.get("locationName") or who.get("name") or "")
            expected = code in name.lower()
            print(f"  key works      yes (location {'matches' if expected else 'does NOT match'} '{code}')")
            print(f"  whoami fields  {_fields([who])}")
        except ApiError as exc:
            ok = False
            print(f"  key works      NO - {_err(exc)}")
            continue
        start, end = utc_days_ago(7)
        checks = (("transactions (7 days)", lambda: d.transactions(start, end)),
                  ("products", d.products), ("inventory", d.inventory), ("employees", d.employees))
        if code in WHOLESALE:  # wholesale: the customers are the dispensaries
            recent = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)
            iso = recent.strftime("%Y-%m-%dT%H:%M:%SZ")
            variants = (("reporting/customers 30d", "/reporting/customers", {"fromLastModifiedDateUTC": iso}),
                        ("customer/customers 30d", "/customer/customers", {"fromLastModifiedDateUTC": iso}),
                        ("customer/customers", "/customer/customers", {}),
                        ("customer/customers-paginated", "/customer/customers-paginated",
                         {"PageNumber": 1, "PageSize": 100}),
                        ("reporting/customers", "/reporting/customers", {}))
            for name, path, params in variants:
                try:
                    rows = d._get(path, **params) or []
                    if isinstance(rows, dict):
                        rows = rows.get("data") or rows.get("customers") or [rows]
                    print(f"  {name:<28} {_how_many(len(rows))}")
                    print(f"    fields: {_fields(rows)}")
                    for f in _ENUM_FIELDS:
                        vals = _labels(rows, f)
                        if vals:
                            print(f"    {f}: {vals}")
                except ApiError as exc:
                    # Dutchie error messages describe the request, not customer data
                    print(f"  {name:<28} FAILED - {_err(exc)} - {str(exc)[:200]}")
        for name, fn in checks:
            try:
                rows = fn()
                print(f"  {name:<22} {_how_many(len(rows))}")
                print(f"    fields: {_fields(rows)}")
                items = [i for r in rows if isinstance(r, dict) for i in (r.get("items") or [])]
                if items:
                    print(f"    line item fields: {_fields(items)}")
                for f in _ENUM_FIELDS:
                    vals = _labels(rows, f)
                    if vals:
                        print(f"    {f}: {vals}")
            except ApiError as exc:
                ok = False
                print(f"  {name:<22} FAILED - {_err(exc)}")
    missing = [lbl for c, (lbl, env) in list(STORES.items()) + list(WHOLESALE.items()) if not config.get(env)]
    if missing:
        print("\nNo key set for: " + ", ".join(missing))
    print("\nAll Dutchie checks passed." if ok else "\nSome Dutchie checks failed - see above.")
    return 0 if ok else 1


def cmd_retail(backfill, only=None):
    from .dutchie import configured_stores
    from .retail import RetailSync
    from .sync import Report
    from .zoho import Zoho
    live = config.LIVE()
    stores = configured_stores()
    if not stores:
        print("No Dutchie keys set (DUTCHIE_KEY_BENSON / RIVER / DOWNTOWN / EASTSIDE).")
        return 1
    report = Report()
    zoho = Zoho(live=live)
    rs = RetailSync(zoho, report)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    if backfill:
        start = dt.datetime(int(config.get("RETAIL_HISTORY_FROM_YEAR", "2018")), 1, 1, tzinfo=dt.timezone.utc)
    else:
        local_today = now.astimezone(rs.tz)
        first = local_today.replace(day=1, hour=0, minute=0, second=0)
        if local_today.day <= 3:  # late returns/edits for last month
            first = (first - dt.timedelta(days=1)).replace(day=1)
        start = first.astimezone(dt.timezone.utc)
    for code, label, client in stores:
        if only and code not in only:
            continue  # e.g. backfill just the newly added stores
        try:
            rs.sync_store(code, label, client, start, now, seen=set() if backfill else None)
        except ApiError as exc:
            report.add("Retail stats", "error", f"{label}: {exc}", code=_safe_code(exc))
    try:
        today = now.astimezone(rs.tz).date()
        # cheap (built from the daily rows already in Zoho), so always redo all months
        first = dt.date(int(config.get("RETAIL_HISTORY_FROM_YEAR", "2018")), 1, 1)
        rs.month_totals({label: code for code, label, _ in stores}, first, today)
    except ApiError as exc:
        report.add("Retail stats", "error", f"month totals: {exc}", code=_safe_code(exc))
    try:
        from .inventory import InventorySync
        InventorySync(zoho, report).run(stores)
    except ApiError as exc:
        report.add("Inventory", "error", str(exc), code=_safe_code(exc))
    text = report.render(live)
    _log(text, "retail")
    print(report.render(live, details=not config.QUIET_OUTPUT()))
    return 1 if any(k.endswith(": error") for k in report.counts) else 0


def cmd_schema(type_name):
    from .superbud import Superbud
    print(json.dumps(Superbud().type_fields(type_name), indent=2))


def cmd_nj(live_flag, when_due=False, from_date=None):
    from .dutchie import wholesale_stores
    from .nj import NJSync
    from .zoho import Zoho
    now = dt.datetime.now(dt.timezone.utc)
    every = max(1, config.NJ_EVERY_MINUTES())
    if when_due and not from_date and (now.hour * 60 + now.minute) % every >= 5:
        print("New Jersey: not due this run.")
        return 0
    stores = wholesale_stores()
    if not stores:
        print("New Jersey: DUTCHIE_KEY_NJ is not set - skipped.")
        return 0
    live = live_flag or config.LIVE()
    since = None
    from_date = from_date or config.NJ_BACKFILL_FROM()
    if from_date:
        since = dt.datetime.fromisoformat(from_date).replace(tzinfo=dt.timezone.utc)
    code = 0
    for _, label, client in stores:
        try:
            zoho = Zoho(live=live)
            report = NJSync(zoho, client, live=live, since=since).run()
            text = report.render(live).replace("SUPERBUD -> ZOHO SYNC", "DUTCHIE NJ -> ZOHO SYNC")
            if not live:
                text += "\n\nWOULD WRITE TO ZOHO:\n" + json.dumps(zoho.writes, indent=2, default=str)
            _log(text, "nj-live" if live else "nj-dryrun")
            print(report.render(live, details=not config.QUIET_OUTPUT())
                  .replace("SUPERBUD -> ZOHO SYNC", f"DUTCHIE NJ ({label}) -> ZOHO SYNC"))
            if any(k.endswith(": error") for k in report.counts):
                code = 1
        except Exception as exc:
            _log(traceback.format_exc(), "nj-crash")
            print(f"New Jersey sync crashed ({_safe_code(exc)}).")
            code = 1
    return code


def cmd_day_report(dates, only=None):
    from zoneinfo import ZoneInfo
    from .dutchie import configured_stores
    from .retail import RetailSync, day_category_rows
    from .sync import Report
    from .zoho import Zoho
    days = sorted(dt.date.fromisoformat(d) for d in dates)
    report = Report()
    rs = RetailSync(Zoho(live=True), report)
    for code, label, client in configured_stores():
        if only and code not in only:
            continue
        try:
            tz = ZoneInfo((client.whoami() or {}).get("timeZone") or "America/Phoenix")
            products = client.products()
            try:
                employees = client.employees()
            except ApiError:
                employees = []
            rows = {}
            for day in days:
                a = dt.datetime.combine(day, dt.time(), tz)
                b = a + dt.timedelta(days=1)
                txs = client.transactions(a.astimezone(dt.timezone.utc), b.astimezone(dt.timezone.utc))
                rows.update(day_category_rows(txs, products, employees, tz, day))
            have = rs.existing(label, days[0], days[-1], stat_type="Day Category")
            c, u = rs.write(code, label, rows, have)
            report.add("Day report", "written", f"{label}: {c} new, {u} updated")
        except Exception as exc:
            report.add("Day report", "error", label, code=_safe_code(exc))
    print(report.render(True, details=not config.QUIET_OUTPUT()))
    return 1 if any(k.endswith(": error") for k in report.counts) else 0


def main(argv):
    if not argv:
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "auth" and rest:
        return cmd_auth(rest[0]) or 0
    if cmd == "check":
        return cmd_check()
    if cmd == "dashdata":
        from .dashdata import cmd as dash_cmd
        frm = next((a.split("=", 1)[1] for a in rest if a.startswith("--from=") and a.split("=", 1)[1]), None)
        return dash_cmd("--live" in rest, frm, "--full" in rest)
    if cmd == "run":
        return cmd_run("--live" in rest)
    if cmd == "schema" and rest:
        return cmd_schema(rest[0]) or 0
    if cmd == "dutchie-check":
        return cmd_dutchie_check()
    if cmd == "apex":
        from .apexsync import cmd as apex_cmd
        frm = next((a.split("=", 1)[1] for a in rest if a.startswith("--from=") and a.split("=", 1)[1]), None)
        return apex_cmd("--live" in rest, "--when-due" in rest, frm)
    if cmd == "apex-check":
        from .apex import check
        return check()
    if cmd == "day-report":
        arg = lambda n: next((a.split("=", 1)[1] for a in rest if a.startswith(f"--{n}=")), "")
        only = {c.strip() for c in arg("stores").split(",") if c.strip()} or None
        return cmd_day_report([d.strip() for d in arg("dates").split(",") if d.strip()], only)
    if cmd == "nj":
        frm = next((a.split("=", 1)[1] for a in rest if a.startswith("--from=") and a.split("=", 1)[1]), None)
        return cmd_nj("--live" in rest, "--when-due" in rest, frm)
    if cmd == "retail":
        only = next((a.split("=", 1)[1] for a in rest if a.startswith("--stores=")), "")
        return cmd_retail("--backfill" in rest, {c.strip() for c in only.split(",") if c.strip()} or None)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
