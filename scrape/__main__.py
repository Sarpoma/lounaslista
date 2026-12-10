"""Scrape every restaurant and write data/menus.json.

    python3 -m scrape                 # fetch live
    python3 -m scrape --offline DIR   # reparse saved <id>.html files
    python3 -m scrape --only bufferi  # one restaurant
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time

from dataclasses import asdict

from .core import Day, Result, dump, extract_week, fetch, week_of
from .handlers import HANDLERS
from .restaurants import LOCATIONS, RESTAURANTS

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "menus.json"


def load_previous_payload() -> dict:
    """Last run's menus.json, or {} if it is missing or unreadable."""
    try:
        with open(OUT, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def result_from_dict(d: dict) -> Result:
    days = [Day(**x) for x in d.get("days", [])]
    return Result(**{k: v for k, v in d.items() if k != "days"}, days=days)


def _blank(spec: dict) -> Result:
    return Result(
        id=spec["id"], name=spec["name"], url=spec["url"],
        location=spec.get("location", ""), area=spec.get("area", ""),
        hours=spec.get("hours", ""),
    )


def scrape_one(spec: dict, markup: str) -> Result:
    result = _blank(spec)
    result.days = extract_week(markup, **spec.get("opts", {}))
    if not any(d.items for d in result.days):
        result.status = "empty"
        result.error = "no menu items found on the page"
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="scrape")
    ap.add_argument("--offline", metavar="DIR", help="parse saved <id>.html instead of fetching")
    ap.add_argument("--only", metavar="ID", action="append", help="limit to these ids")
    ap.add_argument("--delay", type=float, default=1.5, help="seconds between requests")
    args = ap.parse_args(argv)

    specs = RESTAURANTS
    if args.only:
        specs = [r for r in specs if r["id"] in set(args.only)]
        if not specs:
            print(f"no restaurant matches {args.only}", file=sys.stderr)
            return 2

    prev_payload = load_previous_payload()
    previous = {r["id"]: r for r in prev_payload.get("restaurants", [])}
    results: list[Result] = []

    for i, spec in enumerate(specs):
        handler = HANDLERS.get(spec.get("handler", ""))
        if handler and not args.offline:
            if i and spec.get("handler") != "link_only":
                time.sleep(args.delay)
            result = _blank(spec)
            try:
                out = handler(spec)
                result.days = out.get("days", [])
                result.image = out.get("image")
                result.status = out.get("status", "ok")
                result.error = out.get("error")
                if out.get("week"):
                    result.week = out["week"]
                if result.status == "ok" and not result.days and not result.image:
                    result.status, result.error = "empty", "handler returned nothing"
            except Exception as exc:              # noqa: BLE001
                result.status, result.error = "error", str(exc)[:200]
                print(f"  ! {spec['name']}: {exc}", file=sys.stderr)
            if result.week is None:
                result.week = week_of(result.days)
            if result.status not in ("ok", "link") and spec["id"] in previous:
                stale = previous[spec["id"]]
                if any(d.get("items") for d in stale.get("days", [])):
                    result.days = [Day(**d) for d in stale["days"]]
                    result.status = "stale"
                    result.error = "could not re-read the site; showing the last menu we got"
            results.append(result)
            mark = {"ok": "✓", "link": "→", "stale": "~", "empty": "!", "error": "✗"}[result.status]
            extra = "image" if result.image else ("link only" if result.status == "link"
                                                  else f"{sum(len(d.items) for d in result.days)} items")
            print(f"  {mark} {result.name}: {extra}")
            continue

        if args.offline:
            markup = (pathlib.Path(args.offline) / f"{spec['id']}.html").read_text(
                encoding="utf-8", errors="replace")
        else:
            if i:
                time.sleep(args.delay)      # be a considerate visitor
            try:
                markup = fetch(spec["url"])
            except Exception as exc:        # noqa: BLE001 - one site must not sink the rest
                markup = None
                print(f"  ! {spec['name']}: {exc}", file=sys.stderr)

        if markup is None:
            result = _blank(spec)
            result.status, result.error = "error", "site unreachable"
        else:
            result = scrape_one(spec, markup)

        # A site that changed shape should not blank the page - keep what we
        # had and let the badge say it is stale.
        if result.status != "ok" and spec["id"] in previous:
            stale = previous[spec["id"]]
            if any(d.get("items") for d in stale.get("days", [])):
                result.days = [Day(**d) for d in stale["days"]]
                result.status = "stale"
                result.error = "could not re-read the site; showing the last menu we got"

        result.week = week_of(result.days)
        results.append(result)
        count = sum(len(d.items) for d in result.days)
        mark = {"ok": "✓", "link": "→", "stale": "~", "empty": "!", "error": "✗"}[result.status]
        print(f"  {mark} {result.name}: {len(result.days)} days, {count} items")

    ok = sum(r.status in ("ok", "link") for r in results)
    scraped = {r.id: r for r in results}

    # Keep the untouched restaurants (--only) rather than writing them away.
    merged = []
    for spec in RESTAURANTS:
        if spec["id"] in scraped:
            merged.append(scraped[spec["id"]])
        elif spec["id"] in previous:
            merged.append(result_from_dict(previous[spec["id"]]))

    # Only move the timestamp when the menus themselves moved. Otherwise the
    # file would differ on every run and produce a commit that says nothing.
    body = [asdict(r) for r in merged]
    unchanged = prev_payload.get("restaurants") == body
    keep = prev_payload.get("generatedAt") if unchanged else None

    # The page groups by location, so a restaurant carrying one we do not
    # know would simply not be drawn. That has happened; never silently again.
    known = {loc["id"] for loc in LOCATIONS}
    orphans = [r.id for r in merged if r.location not in known]
    if orphans:
        print(f"  !! no valid location, would be invisible on the page: {orphans}",
              file=sys.stderr)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    payload = dump(merged, OUT, generated_at=keep, locations=LOCATIONS)
    if unchanged:
        print("  = menus unchanged since last run")

    print(f"\n{ok}/{len(results)} ok -> {OUT.relative_to(ROOT)} "
          f"(week of {payload['weekStart']})")

    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(f"\n### Lounaslista\n\n{ok}/{len(results)} restaurants ok\n\n")
            for r in results:
                note = f" - {r.error}" if r.error else ""
                fh.write(f"- **{r.name}**: {r.status}{note}\n")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
