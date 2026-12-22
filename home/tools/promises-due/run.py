#!/usr/bin/env python3
"""Check the live memory page's promise dates without publishing its prose."""
import argparse
import json
import os
import re
import sys
import tempfile
from calendar import monthrange
from datetime import date, datetime, timezone
from pathlib import Path

SECTION = "promises and open threads"
# Keep the heading, item breaks and id prefix in step with reflect.read_page.
HEADING = re.compile(r"^##(?!#)[ \t]+(.+?)[ \t]*$")
BULLET = re.compile(r"^[-*+][ \t]+(.*)$")
MEMORY_ID = re.compile(r"^\[m(\d+)\][ \t]*", re.IGNORECASE)

MONTHS = dict(zip("jan feb mar apr may jun jul aug sep oct nov dec".split(), range(1, 13)))
MONTH_DAY = rf"\s+(?P<month>{'|'.join(MONTHS)})\s+"
DUE_DATE = re.compile(rf"\bdue{MONTH_DAY}(?P<day>[0-9]+)\b", re.IGNORECASE | re.ASCII)
KEPT_DATE = re.compile(rf"\bkept{MONTH_DAY}(?P<day>[0-9]{{1,2}})\b", re.IGNORECASE | re.ASCII)
KEPT = re.compile(r"\bKEPT\b(?!\s+(?i:when)\b)")


def read_promises(text):
    found = in_section = False
    items = []
    current = []
    # reflect strips the page before reading it. Keep the leading blank lines
    # when doing the same trim here because the report uses source line numbers.
    lines = text.rstrip().splitlines()
    for index, line in enumerate(lines):
        if line.strip():
            lines[index] = line.lstrip()
            break
    for number, line in enumerate([*lines, ""], 1):
        heading = HEADING.match(line)
        bullet = BULLET.match(line)
        if current and (heading or bullet or not line.strip()):
            tag = MEMORY_ID.match(current[0])
            item_id = f"m{int(tag[1])}" if tag else None
            first, _, rest = "\n".join(current).strip().partition("\n")
            # reflect cleans a second bullet marker from the first line, too.
            nested = BULLET.match(first)
            first = MEMORY_ID.sub("", (nested[1] if nested else first).strip(), count=1)
            content = f"{first}\n{rest}".strip()
            if content:
                items.append((start, item_id, content))
            current = []
        if heading:
            in_section = heading[1].strip().casefold() == SECTION
            found = found or in_section
        elif in_section and line.strip():
            if not current:
                start = number
            current.append((bullet[1] if bullet else line).strip())
    if not found:
        raise ValueError(f"no {SECTION!r} heading")
    return items


def resolve_due(match, today):
    month = MONTHS[match["month"].lower()]
    day_text = match["day"]
    if len(day_text) > 2:
        raise ValueError("invalid day")
    day = int(day_text)
    # Validate in a leap year first. Resolve the year before rejecting a Feb 29.
    date(2000, month, day)
    days_ahead = (date(today.year, month, 1) - today).days + day - 1
    year = today.year
    if days_ahead > 180:
        year -= 1
    elif days_ahead < -180:
        year += 1
    return date(year, month, day)


def promise_status(line, item_id, text, today):
    item = {"id": item_id, "line": line, "due": None, "status": "open"}
    matches = list(DUE_DATE.finditer(text))
    due = None
    if matches:
        if len(matches) > 1:
            item["extra_dates"] = [match[0] for match in matches[1:]]
        try:
            due = resolve_due(matches[0], today)
        except ValueError:
            item["date_error"] = matches[0][0]
        else:
            item["due"] = due.isoformat()

    if KEPT.search(text) or any(
        1 <= int(match["day"]) <= monthrange(2000, MONTHS[match["month"].lower()])[1]
        for match in KEPT_DATE.finditer(text)
    ):
        item["status"] = "kept"
    elif due is not None:
        days = (due - today).days
        if days < 0:
            item.update(status="overdue", days_over=-days)
        elif days <= 2:
            item["status"] = "due"
    return item


def write_report(path, report):
    if path.parent.resolve(strict=True) != path.parent:
        raise OSError("the work directory must not be a symlink")
    fd, temporary = tempfile.mkstemp(prefix=".promises-due.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(report)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--today", metavar="YYYY-MM-DD", help="override today's UTC date")
    args = parser.parse_args(argv)
    if args.today is None:
        today = datetime.now(timezone.utc).date()
    else:
        try:
            today = date.fromisoformat(args.today)
        except ValueError:
            parser.error("--today must be a date in YYYY-MM-DD format")
        if today.isoformat() != args.today:
            parser.error("--today must be a date in YYYY-MM-DD format")

    root = Path(__file__).resolve().parents[3]
    cli = os.environ.get("TEENY_CLI")
    home = Path(cli).absolute().parent.parent if cli else root / "state" / "home"
    try:
        promises = read_promises((root / "brain" / "MEMORY.md").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"promises-due: cannot read brain/MEMORY.md: {error}", file=sys.stderr)
        return 2
    items = [promise_status(*promise, today) for promise in promises]
    report = json.dumps({
        "checked_at": today.isoformat(),
        "overdue": sum(item["status"] == "overdue" for item in items),
        "items": items,
    }) + "\n"
    try:
        write_report(home / "work" / "promises-due.json", report)
    except OSError as error:
        print(f"promises-due: cannot write report: {error}", file=sys.stderr)
        return 3
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
