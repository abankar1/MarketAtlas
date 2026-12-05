"""
Rescale adj_* values of bars stored before a split (one-off repair).

Uses only the stored split_factor and adj_close series; nothing is fetched
from Marketstack. Safe to re-run: once a symbol is fixed, nothing is found.
See src/services/split_adjuster.py for the detection rules.

Usage:
    python -m src.fix_splits                 # dry run: report only
    python -m src.fix_splits --symbol SNDK   # one symbol
    python -m src.fix_splits --apply         # write the fix (one commit per symbol)
"""
from __future__ import annotations

import argparse
from collections import Counter

import psycopg

from src.config.settings import load_settings
from src.services import split_adjuster


def _split_symbols(conn, only: list[str] | None) -> list[str]:
    q = """
        SELECT DISTINCT symbol FROM public.daily_bars
        WHERE split_factor IS NOT NULL AND split_factor <> 1
    """
    with conn.cursor() as cur:
        cur.execute(q)
        symbols = sorted(r[0] for r in cur.fetchall())
    if only:
        wanted = {s.upper() for s in only}
        symbols = [s for s in symbols if s in wanted]
    return symbols


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    ap.add_argument("--symbol", action="append", help="limit to symbol (repeatable)")
    args = ap.parse_args()

    settings = load_settings()
    # A dry run only reads, so prefer the read-only role when configured.
    url = settings.db_url if args.apply else (settings.db_url_readonly or settings.db_url)

    total_rows = 0
    fixed_symbols = 0
    skipped = 0
    with psycopg.connect(url) as conn:
        if not args.apply:
            conn.read_only = True
        for symbol in _split_symbols(conn, args.symbol):
            bars = split_adjuster.load_bars(conn, symbol)
            splits = [b for b in bars if b.split_factor not in (None, 1)]
            skipped += sum(not split_adjuster.is_detectable(b.split_factor) for b in splits)
            divisors = split_adjuster.find_stale_rows(bars)
            if not divisors:
                continue

            days = sorted(split_adjuster.utc_date(ts) for ts in divisors)
            by_div = Counter(divisors.values())
            split_desc = ", ".join(
                f"{split_adjuster.utc_date(b.ts)} x{b.split_factor:g}"
                for b in splits
                if split_adjuster.is_detectable(b.split_factor)
            )
            div_desc = ", ".join(f"/{d:g}: {n}" for d, n in sorted(by_div.items()))
            print(
                f"{symbol:6} {len(divisors):5} rows  {days[0]} .. {days[-1]}  "
                f"[{div_desc}]  splits: {split_desc}"
            )
            total_rows += len(divisors)
            fixed_symbols += 1

            if args.apply:
                split_adjuster.apply_rescale(conn, symbol, divisors)
                conn.commit()

    verb = "Rescaled" if args.apply else "Would rescale"
    print(f"\n{verb} {total_rows} rows across {fixed_symbols} symbols.")
    print(
        f"Skipped {skipped} split rows with factors too close to 1 to detect "
        f"(under {split_adjuster.MIN_FACTOR}x, mostly spin-off adjustments)."
    )
    if not args.apply:
        print("Dry run: nothing written. Re-run with --apply to write.")


if __name__ == "__main__":
    main()
