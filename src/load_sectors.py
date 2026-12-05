"""
Load GICS sector classifications from a static JSON file into the assets table.

The file data/gics_sectors.json is a flat {symbol: sector} mapping that serves
as the single source of truth for sector classification.  Edit it manually
when new stocks join an index, then re-run this script to push changes to
the database.

Usage:
    python -m src.load_sectors                # apply sectors from file
    python -m src.load_sectors --check        # show unclassified symbols without writing
    python -m src.load_sectors --export       # dump current DB sectors to the file
    python -m src.load_sectors --from-wikipedia
        # fill missing sectors from the GICS Sector column of Wikipedia's
        # S&P 500 table (free; never overwrites a sector). Run weekly by
        # .github/workflows/weekly-sectors.yml.
"""
from __future__ import annotations

import argparse
import json
from io import StringIO
from pathlib import Path

import pandas as pd
import psycopg
import requests

from src.config.settings import load_settings
from src.db.connection import connect
from src.services.sector_classifier import GICS_SECTORS

SECTORS_FILE = Path(__file__).resolve().parent.parent / "data" / "gics_sectors.json"


def load_sector_map() -> dict[str, str]:
    """Read the static sector mapping from disk."""
    with open(SECTORS_FILE, "r") as f:
        return json.load(f)


def save_sector_map(mapping: dict[str, str]) -> None:
    """Write the sector mapping to disk (sorted)."""
    with open(SECTORS_FILE, "w") as f:
        json.dump(dict(sorted(mapping.items())), f, indent=2)
        f.write("\n")


def apply_sectors(conn: psycopg.Connection, mapping: dict[str, str]) -> int:
    """Update assets.gics_sector from the mapping. Returns count of rows updated."""
    count = 0
    with conn.cursor() as cur:
        for symbol, sector in mapping.items():
            if sector not in GICS_SECTORS:
                print(f"  WARNING: '{sector}' is not a valid GICS sector for {symbol} — skipping")
                continue
            cur.execute(
                "UPDATE public.assets SET gics_sector = %s "
                "WHERE symbol = %s AND (gics_sector IS NULL OR gics_sector != %s);",
                (sector, symbol, sector),
            )
            if cur.rowcount:
                count += cur.rowcount
    conn.commit()
    return count


def check_unclassified(conn: psycopg.Connection, mapping: dict[str, str]) -> list[tuple[str, str]]:
    """Find symbols in the DB that have no sector and no entry in the mapping."""
    rows = conn.execute(
        "SELECT symbol, COALESCE(name, symbol) FROM public.assets "
        "WHERE gics_sector IS NULL ORDER BY symbol;"
    ).fetchall()

    missing = []
    for sym, name in rows:
        if sym not in mapping:
            missing.append((sym, name))
    return missing


def wikipedia_sectors(timeout_s: int = 30) -> dict[str, str]:
    """
    {symbol: GICS sector} from Wikipedia's S&P 500 table. (The NASDAQ-100
    page uses ICB industries and the Dow page its own sector names, so only
    the S&P 500 table is used.) Symbols are normalised like the constituent
    sync (BRK.B → BRK-B).
    """
    from src.services.constituent_sync import WIKIPEDIA_URLS, _USER_AGENT

    resp = requests.get(
        WIKIPEDIA_URLS["sp500"], headers={"User-Agent": _USER_AGENT}, timeout=timeout_s,
    )
    resp.raise_for_status()
    table = pd.read_html(StringIO(resp.text), attrs={"id": "constituents"})[0]
    cols = {str(c).lower(): c for c in table.columns}
    sym_col = cols.get("symbol") or cols.get("ticker")
    sec_col = cols.get("gics sector")
    if sym_col is None or sec_col is None:
        raise ValueError(f"unexpected S&P 500 table columns: {list(table.columns)}")
    return {
        str(sym).strip().upper().replace(".", "-"): str(sec).strip()
        for sym, sec in zip(table[sym_col], table[sec_col])
        if str(sec).strip() in GICS_SECTORS
    }


def fill_from_wikipedia(conn: psycopg.Connection) -> list[tuple[str, str]]:
    """Set sectors that are NULL in the DB from Wikipedia. Returns what was set."""
    remote = wikipedia_sectors()
    rows = conn.execute(
        "SELECT symbol FROM public.assets WHERE gics_sector IS NULL ORDER BY symbol;"
    ).fetchall()
    filled = [(sym, remote[sym]) for (sym,) in rows if sym in remote]
    with conn.cursor() as cur:
        for sym, sector in filled:
            cur.execute(
                "UPDATE public.assets SET gics_sector = %s "
                "WHERE symbol = %s AND gics_sector IS NULL;",
                (sector, sym),
            )
    conn.commit()
    return filled


def export_sectors(conn: psycopg.Connection) -> dict[str, str]:
    """Dump current DB sectors to the mapping file."""
    rows = conn.execute(
        "SELECT symbol, gics_sector FROM public.assets "
        "WHERE gics_sector IS NOT NULL ORDER BY symbol;"
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Load GICS sector classifications from data/gics_sectors.json",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Show unclassified symbols without writing to DB",
    )
    parser.add_argument(
        "--export",
        action="store_true",
        help="Export current DB sectors to data/gics_sectors.json",
    )
    parser.add_argument(
        "--from-wikipedia",
        action="store_true",
        help="Fill missing sectors from Wikipedia's S&P 500 table (free)",
    )
    args = parser.parse_args()

    settings = load_settings()

    with connect(settings.db_url) as conn:

        if args.from_wikipedia:
            filled = fill_from_wikipedia(conn)
            print(f"Filled {len(filled)} missing sector(s) from Wikipedia.")
            for sym, sector in filled:
                print(f"  {sym}: {sector}")
            still = conn.execute(
                "SELECT symbol FROM public.assets a WHERE gics_sector IS NULL "
                "AND (EXISTS (SELECT 1 FROM public.sp500_constituents s WHERE s.symbol = a.symbol AND s.is_active IS NOT FALSE) "
                "  OR EXISTS (SELECT 1 FROM public.nasdaq100_constituents n WHERE n.symbol = a.symbol AND n.is_active IS NOT FALSE) "
                "  OR EXISTS (SELECT 1 FROM public.dow30_constituents d WHERE d.symbol = a.symbol AND d.is_active IS NOT FALSE)) "
                "ORDER BY symbol;"
            ).fetchall()
            if still:
                print(f"Still without a sector (not in the S&P 500 table): "
                      f"{', '.join(r[0] for r in still)}")
            return 0

        if args.export:
            mapping = export_sectors(conn)
            save_sector_map(mapping)
            print(f"Exported {len(mapping)} sector mappings to {SECTORS_FILE}")
            return 0

        # Load the static file
        if not SECTORS_FILE.exists():
            print(f"ERROR: {SECTORS_FILE} not found.")
            print("Run with --export first to generate it from the database.")
            return 1

        mapping = load_sector_map()
        print(f"Loaded {len(mapping)} sector mappings from {SECTORS_FILE.name}")

        if args.check:
            missing = check_unclassified(conn, mapping)
            if missing:
                print(f"\n{len(missing)} symbol(s) have no sector in DB or file:")
                for sym, name in missing:
                    print(f"  {sym}: {name}")
                print(f"\nAdd them to {SECTORS_FILE.name} and re-run without --check.")
            else:
                in_file = check_unclassified(conn, {})
                covered = len(in_file) - len(missing)
                print(f"\nAll unclassified DB symbols have entries in the file.")
                if in_file:
                    print(f"Run without --check to apply {len(in_file)} pending sector(s).")
            return 0

        # Apply sectors
        updated = apply_sectors(conn, mapping)
        print(f"Updated {updated} symbol(s) in the database.")

        # Report any still missing
        missing = check_unclassified(conn, mapping)
        if missing:
            print(f"\n{len(missing)} symbol(s) still need sectors added to {SECTORS_FILE.name}:")
            for sym, name in missing:
                print(f"  {sym}: {name}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
