"""Read-only access to data.ca.gov (CKAN). No API key, no account.

Every function here only READS public data, so calling it twice is harmless. That is what
makes a retried summarize_dataset step safe: re-running it cannot create duplicates anywhere.

A dataset is profiled in one of three ways, and the result is always a plain-text "facts"
block that is small enough to hand to the LLM:
  1. Queryable table (datastore_active): server-side SQL totals via datastore_search_sql.
     Never download hundreds of thousands of rows.
  2. CSV download (most ArcGIS-backed datasets): download the file, compute basic stats.
  3. Nothing usable: summarize from metadata only, and say so.
"""
from __future__ import annotations

import csv
import html
import io
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

CKAN = "https://data.ca.gov/api/3/action"
MAX_CSV_BYTES = 20 * 1024 * 1024
MAX_FACTS_CHARS = 6000
_TIMEOUT = httpx.Timeout(60.0, connect=15.0)


def _client() -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT, follow_redirects=True,
                        headers={"User-Agent": "ca-briefing-agent/0.1 (hackathon demo)"})


def ckan(action: str, **params: Any) -> Any:
    with _client() as c:
        r = c.get(f"{CKAN}/{action}", params=params)
        r.raise_for_status()
        data = r.json()
    if not data.get("success"):
        raise RuntimeError(f"CKAN {action} failed: {data.get('error')}")
    return data["result"]


def sql(query: str) -> list[dict]:
    return ckan("datastore_search_sql", sql=query)["records"]


def fetch_csv(url: str, attempts: int = 4) -> str:
    """Plain GET (no Range header), follow redirects. ArcGIS answers HTTP 202 with a JSON
    body while it regenerates a file, and sometimes drops the connection after its redirect:
    wait briefly and retry on either. Never parse a 202 body as the CSV."""
    last: str = ""
    for i in range(attempts):
        try:
            with _client() as c:
                r = c.get(url)
            if r.status_code == 200 and r.content:
                if len(r.content) > MAX_CSV_BYTES:
                    raise RuntimeError(f"CSV too large ({len(r.content)} bytes)")
                return r.content.decode("utf-8-sig", errors="replace")
            last = f"HTTP {r.status_code}"
        except (httpx.TransportError, httpx.HTTPStatusError) as e:
            last = f"{type(e).__name__}: {e}"
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"CSV download failed after {attempts} attempts ({last})")


# ── Profilers ─────────────────────────────────────────────────────────────

def _dmv_fuel_counts(pkg: dict) -> str:
    """Vehicle Fuel Type Count by Zip Code: light-duty totals by fuel, per yearly snapshot.
    Snapshots are labeled by year in the resource name, but each carries its own Date
    (the "2019" one is dated 2018-10-01), so report the actual date."""
    snaps = [r for r in pkg["resources"] if r.get("datastore_active")]

    def one(res: dict) -> tuple[str, dict]:
        date = sql(f'SELECT "Date" FROM "{res["id"]}" LIMIT 1')[0]["Date"]
        rows = sql(f'SELECT "Fuel", SUM("Vehicles"::int) AS total FROM "{res["id"]}" '
                   f"WHERE \"Duty\" = 'Light' GROUP BY \"Fuel\"")
        return date, {r["Fuel"]: int(r["total"]) for r in rows}

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = sorted(pool.map(one, snaps))
    lines = ["Light-duty vehicles registered in California, by fuel type, per DMV snapshot "
             "(server-side SQL totals over ~600K rows each). These are ACTUAL registration "
             "counts on each snapshot date, not projections:"]
    for date, by_fuel in results:
        total = sum(by_fuel.values())
        bev = by_fuel.get("Battery Electric", 0)
        phev = by_fuel.get("Plug-in Hybrid", 0)
        lines.append(f"- snapshot dated {date}: battery-electric {bev:,}; plug-in hybrid {phev:,}; "
                     f"hybrid {by_fuel.get('Hybrid Gasoline', 0):,}; gasoline {by_fuel.get('Gasoline', 0):,}; "
                     f"all light-duty {total:,}; BEV share {100 * bev / total:.1f}%")
    return "\n".join(lines)


def _carb_fuel_economy(pkg: dict) -> str:
    """Vehicle Fuel Economy: model counts and average combined MPG(e) by technology type.
    The dataset has two same-named resources; use only the first queryable one."""
    res = next(r for r in pkg["resources"] if r.get("datastore_active"))
    total = ckan("datastore_search", resource_id=res["id"], limit=1)["total"]
    span = sql(f'SELECT MIN("year") AS lo, MAX("year") AS hi FROM "{res["id"]}"')[0]
    lo, hi = int(span["lo"]), int(span["hi"])
    since = hi - 4  # the table's last five model years (it ends at 2019, not today)
    rows = sql(f'SELECT COALESCE("atvType", \'Gasoline/other\') AS tech, COUNT(*) AS models, '
               f'ROUND(AVG("comb08")::numeric, 1) AS avg_comb_mpg '
               f'FROM "{res["id"]}" WHERE "year" >= {since} GROUP BY 1 ORDER BY models DESC')
    lines = [f"{total:,} vehicle models in the table, model years {lo} to {hi} (the table stops at {hi}). "
             f"Model years {since} to {hi}, by technology (comb08 = combined MPG, or MPGe for EVs):"]
    lines += [f"- {r['tech']}: {r['models']} models, average combined {r['avg_comb_mpg']} MPG/MPGe"
              for r in rows]
    return "\n".join(lines)


def _queryable_generic(res: dict) -> str:
    out = ckan("datastore_search", resource_id=res["id"], limit=3)
    cols = [f["id"] for f in out["fields"] if f["id"] != "_id"]
    return (f"Queryable table '{res.get('name')}' with {out['total']:,} rows.\n"
            f"Columns: {', '.join(cols[:40])}\nSample rows: {out['records'][:3]}")


def _csv_profile(text: str) -> str:
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return "CSV downloaded but it has no data rows."
    cols = list(rows[0].keys())
    lines = [f"CSV with {len(rows):,} rows and {len(cols)} columns.", f"Columns: {', '.join(cols[:40])}"]
    # Categorical breakdowns: columns with a modest number of distinct values.
    shown: list[str] = []
    for col in cols:
        values = [(r.get(col) or "").strip() for r in rows]
        distinct = Counter(v for v in values if v)
        if 2 <= len(distinct) <= 60 and len(shown) < 6:
            top = ", ".join(f"{k} ({v} rows)" for k, v in distinct.most_common(8))
            lines.append(f"Top values of '{col}': {top}")
            shown.append(col)
    # Money broken down by the main "type" category, so a category's count is never paired
    # with the grand total of every category (the LLM did exactly that without this).
    money = [c for c in cols if any(w in c.lower() for w in ("amount", "funding", "cost", "award"))
             and "id" not in c.lower()]
    type_cols = [c for c in shown if "type" in c.lower()][:1]
    for m in money[:1]:
        for tc in type_cols:
            sums: Counter = Counter()
            for r in rows:
                try:
                    sums[(r.get(tc) or "").strip() or "(blank)"] += float(
                        str(r.get(m, "")).replace("$", "").replace(",", ""))
                except ValueError:
                    pass
            top = "; ".join(f"{k}: {v:,.0f}" for k, v in sums.most_common(6))
            lines.append(f"Sum of '{m}' by '{tc}': {top}")
    # Numeric totals for columns that look like money, counts, or ports.
    for col in cols:
        if any(w in col.lower() for w in ("amount", "funding", "cost", "award", "port", "count", "number of")):
            nums = []
            for r in rows:
                try:
                    nums.append(float(str(r.get(col, "")).replace("$", "").replace(",", "")))
                except ValueError:
                    pass
            if len(nums) >= max(3, len(rows) // 2):
                lines.append(f"Sum of '{col}' across ALL {len(nums)} rows (every category "
                             f"combined, not any single category above): {sum(nums):,.0f}")
    lines.append(f"Sample row: {dict(list(rows[0].items())[:15])}")
    return "\n".join(lines)


def _plain_text(s: str) -> str:
    """Dataset descriptions are often HTML; send the LLM plain text only."""
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _nevi_stations(pkg: dict) -> str:
    """Awarded NEVI 1-3 Stations: exact, complete breakdowns computed here, so the LLM only
    restates counts and never adds them up itself (it once dropped the 1 Operational station)."""
    url = next(r["url"] for r in pkg["resources"]
               if (r.get("format") or "").upper() == "CSV" and r.get("url"))
    rows = list(csv.DictReader(io.StringIO(fetch_csv(url))))
    total = len(rows)

    def breakdown(col: str, top: int | None = None) -> str:
        c = Counter((r.get(col) or "").strip() or "(blank)" for r in rows)
        items = c.most_common(top)
        text = ", ".join(f"{k}: {v}" for k, v in items)
        rest = total - sum(v for _, v in items)
        return text + (f", all other values: {rest}" if rest else "")

    status = Counter((r.get("Status") or "").strip() or "(blank)" for r in rows)
    assert sum(status.values()) == total
    lines = [
        f"{total} charging stations awarded under NEVI funding rounds 1-3 (one row per station).",
        f"Status of all {total} stations (complete; these counts add up to exactly {total}): "
        + ", ".join(f"{k}: {v}" for k, v in status.most_common()) + ".",
        f"Stations by NEVI solicitation (complete): {breakdown('NEVI Solicitation')}.",
        f"Stations by Alternative Fuel Corridor (top 8): {breakdown('Alternative Fuel Corridor', 8)}.",
        f"Stations by county (top 8): {breakdown('County', 8)}.",
        f"Distinct awardees: {len({(r.get('Awardee') or '').strip() for r in rows})}.",
    ]
    return "\n".join(lines)


def _afdc_stations(pkg: dict) -> str:
    """AFDC stations near Alternative Fuel Corridors. One row per STATION; the count columns
    are PORTS. Field meanings come from the layer's ArcGIS field aliases: dc_count = "Number
    of DCFC Ports", l2_count = "Number of Level 2 Ports", total = "Total Ports"."""
    url = next(r["url"] for r in pkg["resources"]
               if (r.get("format") or "").upper() == "CSV" and r.get("url"))
    rows = list(csv.DictReader(io.StringIO(fetch_csv(url))))

    def total(col: str) -> int:
        n = 0
        for r in rows:
            try:
                n += int(float(r.get(col) or 0))
            except ValueError:
                pass
        return n

    with_dc = sum(1 for r in rows if float(r.get("dc_count") or 0) > 0)
    networks = Counter((r.get("ev_network") or "").strip() or "(blank)" for r in rows)
    cities = Counter((r.get("city") or "").strip() or "(blank)" for r in rows)
    return "\n".join([
        "Station data is as of March 2026 (from the U.S. DOE Alternative Fuels Data Center); "
        "April 10, 2026 is only the date the California Energy Commission published this list.",
        f"{len(rows):,} existing public charging STATIONS within one mile of a designated "
        "Alternative Fuel Corridor (one row per station).",
        f"Ports at these stations (units are PORTS, not stations or chargers): "
        f"{total('dc_count'):,} DC fast charging ports; {total('l2_count'):,} Level 2 ports; "
        f"{total('total'):,} ports in total.",
        f"Stations with at least one DC fast charging port: {with_dc:,} of {len(rows):,}.",
        "Stations by charging network (top 6): "
        + ", ".join(f"{k}: {v} stations" for k, v in networks.most_common(6)) + ".",
        "Stations by city (top 6): "
        + ", ".join(f"{k}: {v} stations" for k, v in cities.most_common(6)) + ".",
    ])


SPECIAL = {
    "afdc-ev-charging-stations-within-one-mile-of-an-afc-april-10-2026": _afdc_stations,
    "awarded-nevi-1-3-stations-july-14-2026": _nevi_stations,
    "vehicle-fuel-type-count-by-zip-code": _dmv_fuel_counts,
    "vehicle-fuel-economy": _carb_fuel_economy,
}

SPECIAL_KIND = {
    "awarded-nevi-1-3-stations-july-14-2026": "CSV download (counts computed in code)",
    "afdc-ev-charging-stations-within-one-mile-of-an-afc-april-10-2026": "CSV download (counts computed in code)",
}


def profile_dataset(dataset_id: str) -> dict:
    """Return {"title", "publisher", "url", "kind", "facts"} for one dataset. Read-only."""
    pkg = ckan("package_show", id=dataset_id)
    meta = {
        "title": pkg.get("title") or dataset_id,
        "publisher": (pkg.get("organization") or {}).get("title") or "unknown publisher",
        "url": f"https://data.ca.gov/dataset/{dataset_id}",
    }
    notes = _plain_text(pkg.get("notes") or "")[:800]
    header = f"Title: {meta['title']}\nPublisher: {meta['publisher']}\nDescription: {notes}\n"

    try:
        if dataset_id in SPECIAL:
            kind = SPECIAL_KIND.get(dataset_id, "queryable table (SQL totals)")
            facts = SPECIAL[dataset_id](pkg)
        else:
            queryable = [r for r in pkg["resources"] if r.get("datastore_active")]
            csvs = [r for r in pkg["resources"] if (r.get("format") or "").upper() == "CSV" and r.get("url")]
            if queryable:
                kind, facts = "queryable table", _queryable_generic(queryable[0])
            elif csvs:
                kind, facts = "CSV download", _csv_profile(fetch_csv(csvs[0]["url"]))
            else:
                kind, facts = "metadata only", "No queryable table or CSV file is available."
    except Exception as e:  # network trouble, blocked host, odd file: fall back to metadata
        kind, facts = "metadata only", f"Data could not be read ({type(e).__name__}: {e}). Metadata only."

    meta["kind"] = kind
    meta["facts"] = (header + f"Access: {kind}\n" + facts)[:MAX_FACTS_CHARS]
    return meta
