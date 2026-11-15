#!/usr/bin/env python3
"""Search Receipt Wrangler ITEM categories and total the matching item amounts.

Python 3.9+; standard library only. No receipts are modified.

Quick start:
    rw-items setup
    rw-items "Food/Drink" 2026-10-30 2026-11-02
    rw-items "Clothing" 2026-10-01 2026-10-31 --csv clothing.csv
    rw-items categories
    rw-items groups
    rw-items doctor

Edit ~/.config/rw-items/config.ini (or $XDG_CONFIG_HOME/rw-items/config.ini).
Use --config PATH to select another configuration. RW_API_KEY overrides the
saved key; an empty saved key causes a hidden prompt on each invocation.

Dates are inclusive calendar dates as written in each receipt's date field,
not upload dates. This script fetches ALL pages in the selected group and
filters dates locally to avoid version-dependent server date/timezone rules.
Only top-level purchased items are totaled: payment shares (chargedToUserId)
and linked copies are excluded, as in the application's Items section.
Category matching is exact and case-insensitive unless --contains is used.
An item with several matching categories is counted once. Tax and discounts
are included only if already reflected in the stored matching item amounts.

Compatibility: orderBy must be an allowed field such as date; id is rejected
by Receipt Wrangler. On HTTP 500 with fullReceipts=true, auto mode retries
the list without full details and loads each in-range receipt separately.
--details individual selects that route directly. Errors stop the run before
any total or CSV is produced; --debug prints requests without credentials.

Reference: https://receiptwrangler.io/api/
"""

import argparse
import configparser
import csv
from datetime import date
from decimal import Decimal, InvalidOperation, getcontext
import getpass
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

VERSION = "1.0.0"
getcontext().prec = 40
DEFAULT_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or
                      Path.home() / ".config") / "rw-items" / "config.ini"


class ToolError(Exception):
    pass


class ApiError(ToolError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def clean(value):
    """Keep remote text from injecting terminal control characters."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value))


def api_url(value):
    parts = urlsplit(value.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ToolError("URL must start with http:// or https:// and include a host.")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ToolError("Use the server URL without credentials, query, or fragment.")
    try:
        parts.port
    except ValueError as exc:
        raise ToolError("Invalid port in server URL.") from exc
    path = parts.path.rstrip("/")
    if not path.endswith("/api"):
        path += "/api"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def integer(value, label, minimum=1):
    try:
        result = int(str(value))
    except (TypeError, ValueError) as exc:
        raise ToolError(f"{label} must be an integer.") from exc
    if result < minimum:
        raise ToolError(f"{label} must be at least {minimum}.")
    return result


def read_config(path):
    config = configparser.ConfigParser(interpolation=None)
    if path.exists():
        try:
            with path.open(encoding="utf-8") as handle:
                config.read_file(handle)
        except configparser.Error as exc:
            # Do not echo parser errors: the offending line could contain a key.
            raise ToolError(f"Invalid INI configuration in {path}.") from exc
    return dict(config["receipt_wrangler"]) if config.has_section("receipt_wrangler") else {}


def setup(path):
    old = read_config(path)

    def prompt(label, current):
        suffix = f" [{current}]" if current else ""
        return input(f"{label}{suffix}: ").strip() or str(current)

    base = api_url(prompt("Receipt Wrangler URL", old.get("url", "")))
    group = integer(prompt("Group ID", old.get("group", "1")), "Group ID")
    print("The API key is stored in your config file with owner-only permissions.")
    label = "New API key (Enter keeps saved key): " if old.get("api_key") else \
            "API key (Enter prompts each time instead of saving): "
    key = getpass.getpass(label).strip() or old.get("api_key", "")
    values = dict(old, url=base, group=str(group), api_key=key)
    values.setdefault("page_size", "100")
    values.setdefault("timeout", "120")
    values.setdefault("details", "auto")
    config = configparser.ConfigParser(interpolation=None)
    config["receipt_wrangler"] = values
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("# Edit URL/group here; keep api_key private. Blank key = prompt.\n")
            handle.write("# details: auto, full, or individual. page_size: positive or -1 (all).\n")
            config.write(handle)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print(f"Saved {path}\nNext: rw-items doctor")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Ask for the final URL instead of forwarding an API key to another host.
        return None


class Client:
    def __init__(self, settings, args):
        self.base = api_url(args.url or settings.get("url", ""))
        self.group = integer(args.group or settings.get("group", "1"), "Group ID")
        self.timeout = integer(args.timeout or settings.get("timeout", "120"), "Timeout")
        self.key = (os.environ.get("RW_API_KEY") or settings.get("api_key") or
                    getpass.getpass("Receipt Wrangler API key: ")).strip()
        if not self.key:
            raise ToolError("An API key is required. Run rw-items setup.")
        if any(ch.isspace() for ch in self.key):
            raise ToolError("API key contains whitespace; paste the complete key only.")
        self.debug = args.debug
        self.opener = build_opener(NoRedirect())

    def redact(self, text):
        text = str(text).replace(self.key, "[REDACTED]")
        return re.sub(r"rw\.\d+\.[A-Za-z0-9_+/=-]+\.[A-Za-z0-9_+/=-]+",
                      "[REDACTED]", text)

    def request(self, path, payload=None):
        method = "GET" if payload is None else "POST"
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        if self.debug:
            print(f"{method} {self.base}{path}", file=sys.stderr)
            if payload is not None:
                print("Request: " + json.dumps(payload), file=sys.stderr)
        req = Request(self.base + path, data=body, method=method, headers={
            "Authorization": self.key, "Content-Type": "application/json",
            "Accept": "application/json", "User-Agent": "rw-items/" + VERSION})
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                data = response.read()
        except HTTPError as exc:
            response = self.redact(exc.read(8192).decode("utf-8", errors="replace"))
            hint = ""
            if 300 <= exc.code < 400:
                hint = "\nUse the final server URL; redirects are not followed."
            elif exc.code in (401, 403):
                hint = "\nCheck the API key and its user's access to this group."
            elif exc.code == 500:
                hint = "\nOn the Docker host: docker compose logs --since=5m --tail=200"
            raise ApiError(exc.code, f"{method} {path}: HTTP {exc.code}\n"
                           f"{clean(response)[:3000]}{hint}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise ToolError(f"Connection failed: {clean(self.redact(exc))}") from exc
        try:
            return json.loads(data, parse_float=Decimal)
        except (ValueError, UnicodeError) as exc:
            raise ToolError(f"{method} {path} returned non-JSON data. "
                            "Check the URL and any proxy sign-in page.") from exc


def page_payload(page, size, full):
    return {"page": page, "pageSize": size, "orderBy": "date",
            "sortDirection": "asc", "filter": {}, "fullReceipts": full}


def unpack_page(result):
    if not isinstance(result, dict) or "data" not in result or "totalCount" not in result:
        raise ToolError("Unexpected receipt-list response; expected data and totalCount.")
    rows = result["data"] if result["data"] is not None else []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ToolError("Unexpected receipt-list data.")
    return rows, integer(result["totalCount"], "API totalCount", minimum=0)


def receipts(client, size, mode):
    full, page, seen, expected = mode != "individual", 1, set(), None
    while True:
        path = f"/receipt/group/{client.group}"
        try:
            result = client.request(path, page_payload(page, size, full))
        except ApiError as exc:
            if mode != "auto" or not full or exc.status != 500:
                raise
            print("Full receipt list failed (HTTP 500); retrying with individual "
                  "receipt loading.", file=sys.stderr)
            full = False
            result = client.request(path, page_payload(page, size, False))
        batch, total = unpack_page(result)
        if expected is None:
            expected = total
        elif total != expected:
            raise ToolError("Receipt count changed during the search. Rerun after uploads finish.")
        if not batch:
            if len(seen) != total:
                raise ToolError("The API ended pagination early; no total will be produced.")
            return
        for receipt in batch:
            rid = integer(receipt.get("id"), "Receipt ID")
            if rid in seen:
                raise ToolError("A receipt was repeated across pages. Try --page-size -1 "
                                "to request the group in one response.")
            seen.add(rid)
            yield receipt, full
        if len(seen) > total:
            raise ToolError("API receipt count is inconsistent; no total will be produced.")
        if len(seen) == total:
            return
        if size == -1:
            raise ToolError("The API truncated an unlimited request. Try --page-size 100.")
        page += 1


def calendar_day(value):
    text = str(value)
    if not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|[T ])", text):
        raise ToolError("A receipt has an invalid date; no total will be produced.")
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ToolError("A receipt has an invalid date; no total will be produced.") from exc


def item_rows(receipt):
    if "receiptItems" not in receipt:
        raise ToolError(f"Receipt {receipt.get('id')} has no receiptItems field. "
                        "Try --details individual.")
    items = receipt["receiptItems"] or []
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ToolError("Unexpected receiptItems data.")
    linked_ids = {str(child["id"]) for item in items
                  for child in item.get("linkedItems") or [] if child.get("id")}
    seen = set()
    for item in items:
        item_id = str(item.get("id") or "")
        if item_id in linked_ids:
            continue
        if item.get("chargedToUserId") not in (None, 0, "0", ""):
            continue
        if item_id and item_id in seen:
            raise ToolError("Duplicate purchased item in one receipt; no total produced.")
        seen.add(item_id)
        yield item


def category_names(item):
    values = item.get("categories") or []
    if not isinstance(values, list) or not all(isinstance(c, dict) and
            isinstance(c.get("name"), str) for c in values):
        raise ToolError("Unexpected item categories; expected objects with names.")
    return [c["name"] for c in values]


def amount(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ToolError("A matching item has an invalid amount; no total produced.") from exc
    if not result.is_finite():
        raise ToolError("A matching item has a non-finite amount; no total produced.")
    return result


def money(value):
    # Show cents normally, but preserve any stored fractions of a cent.
    return f"{value:.2f}" if value == value.quantize(Decimal("0.01")) else format(value, "f")


def search(client, args, settings):
    start, end = calendar_day(args.start), calendar_day(args.end)
    if start > end:
        raise ToolError("Start date must be on or before end date.")
    size = integer(args.page_size or settings.get("page_size", "100"), "Page size", -1)
    if size == 0:
        raise ToolError("Page size must be positive or -1 for all receipts.")
    mode = args.details or settings.get("details", "auto")
    if mode not in ("auto", "full", "individual"):
        raise ToolError("details must be auto, full, or individual.")
    wanted = args.category.strip().casefold()
    if not wanted:
        raise ToolError("Category cannot be blank.")
    rows, checked, in_range, no_items, uncategorized = [], 0, 0, 0, 0
    print("Reading receipts...", file=sys.stderr)
    for receipt, fully_loaded in receipts(client, size, mode):
        checked += 1
        day = calendar_day(receipt.get("date"))
        if not start <= day <= end:
            continue
        rid = receipt["id"]
        if not fully_loaded or "receiptItems" not in receipt:
            receipt = client.request(f"/receipt/{rid}")
            if not isinstance(receipt, dict) or str(receipt.get("id")) != str(rid):
                raise ToolError(f"Unexpected detail response for receipt {rid}.")
            if calendar_day(receipt.get("date")) != day:
                raise ToolError(f"Receipt {rid} changed during the search; rerun it.")
        in_range += 1
        items = list(item_rows(receipt))
        no_items += not bool(items)
        for item in items:
            names = category_names(item)
            uncategorized += not bool(names)
            matched = any(wanted in n.strip().casefold() if args.contains else
                          wanted == n.strip().casefold() for n in names)
            if matched:
                rows.append((day.isoformat(), str(rid), str(receipt.get("name") or ""),
                             str(item.get("name") or ""), "; ".join(names),
                             amount(item.get("amount"))))
    rows.sort(key=lambda row: (row[0], int(row[1]), row[3].casefold()))
    total = sum((row[5] for row in rows), Decimal("0"))
    headings = ("DATE", "RECEIPT_ID", "RECEIPT", "ITEM", "CATEGORIES", "AMOUNT")
    if args.csv:
        # Do not accidentally overwrite an earlier export.
        with Path(args.csv).expanduser().open("x", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(headings)
            for row in rows:
                text = [clean(v) for v in row[:5]]
                text = ["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v
                        for v in text]
                writer.writerow(text + [money(row[5])])
    print("\t".join(headings))
    for row in rows:
        print("\t".join(clean(v) for v in row[:5]) + "\t" + money(row[5]))
    print(f"\nTOTAL ({clean(args.category)}): {money(total)} | {len(rows)} matching items")
    print(f"Receipt dates: {start} through {end} inclusive; group {client.group}")
    print(f"Checked {checked} receipts; {in_range} in range; "
          f"{no_items} without purchased items; {uncategorized} uncategorized items.")
    print("Total uses stored item amounts; no additional tax/discount allocation.")
    if args.csv:
        print(f"CSV saved: {Path(args.csv).expanduser()}")


def list_names(client, endpoint):
    result = client.request(endpoint)
    if not isinstance(result, list):
        raise ToolError("Expected a list of IDs and names from " + endpoint)
    print("ID\tNAME")
    for value in result:
        print(f"{clean(value.get('id'))}\t{clean(value.get('name'))}")


def doctor(client):
    print(f"API: {client.base}\nGroup: {client.group}\nAPI key: configured (hidden)")
    failures = 0
    probes = [("Group access", f"/group/{client.group}", None),
              ("Basic receipt list", f"/receipt/group/{client.group}", page_payload(1, 1, False)),
              ("Receipt list with items", f"/receipt/group/{client.group}", page_payload(1, 1, True))]
    for label, path, payload in probes:
        try:
            result = client.request(path, payload)
            if payload is not None:
                batch, total = unpack_page(result)
                print(f"PASS: {label} ({total} receipts in group)")
                if not payload["fullReceipts"] and batch:
                    detail = client.request(f"/receipt/{integer(batch[0].get('id'), 'Receipt ID')}")
                    print(f"PASS: Individual receipt loading ({len(list(item_rows(detail)))} purchased items)")
            else:
                if not isinstance(result, dict) or str(result.get("id")) != str(client.group):
                    raise ToolError("Unexpected group response.")
                print(f"PASS: {label} ({clean(result.get('name', ''))})")
        except ToolError as exc:
            failures += 1
            print(f"FAIL: {label}\n{exc}")
    return 1 if failures else 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=VERSION)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, help_text in (("setup", "Save or update connection settings"),
                               ("config", "Print your configuration file path"),
                               ("doctor", "Test connection, group and receipt loading"),
                               ("groups", "List accessible groups and IDs"),
                               ("categories", "List category names and IDs"),
                               ("search", "Find items and total their amounts")):
        sub = commands.add_parser(command, help=help_text)
        sub.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        if command in ("setup", "config"):
            continue
        sub.add_argument("--url", help="Override configured server URL")
        sub.add_argument("--group", help="Override configured group ID")
        sub.add_argument("--timeout", help="Timeout in seconds per HTTP request")
        sub.add_argument("--debug", action="store_true", help="Print requests without API keys")
        if command == "search":
            sub.add_argument("category", help="Item category name")
            sub.add_argument("start", help="First receipt date, YYYY-MM-DD")
            sub.add_argument("end", help="Last receipt date, YYYY-MM-DD (inclusive)")
            sub.add_argument("--contains", action="store_true", help="Match part of a category name")
            sub.add_argument("--csv", metavar="FILE", help="Also save a new CSV file")
            sub.add_argument("--page-size", help="Receipts per page; -1 requests all")
            sub.add_argument("--details", choices=("auto", "full", "individual"))
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    explicit = {"setup", "config", "doctor", "groups", "categories", "search",
                "--help", "-h", "--version"}
    if argv and argv[0] not in explicit:
        argv.insert(0, "search")
    args = build_parser().parse_args(argv)
    args.config = args.config.expanduser()
    try:
        if args.command == "setup":
            setup(args.config)
            return 0
        if args.command == "config":
            print(args.config)
            return 0
        settings = read_config(args.config)
        if not args.url and not settings.get("url"):
            raise ToolError("No server URL configured. Run rw-items setup first.")
        # Validate dates before making connections or requesting credentials.
        if args.command == "search":
            if calendar_day(args.start) > calendar_day(args.end):
                raise ToolError("Start date must be on or before end date.")
        client = Client(settings, args)
        if args.command == "doctor":
            return doctor(client)
        if args.command == "groups":
            list_names(client, "/group")
        elif args.command == "categories":
            list_names(client, "/category/")
        else:
            search(client, args, settings)
        return 0
    except (ToolError, OSError, EOFError) as exc:
        message = str(exc)
        if "client" in locals():
            message = client.redact(message)
        print(f"Error: {message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
