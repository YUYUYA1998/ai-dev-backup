#!/usr/bin/env python3
"""GFS (Grandfather-Father-Son) Retention Pruner — Keep 7 Daily / 4 Weekly / 12 Monthly.

Default mode is strictly READ-ONLY dry-run. Pass `--apply` to actually delete expired files.
Never follows symlinks or directory junctions.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import re
import stat
import sys

DATE_RE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")


def _is_reparse(p: Path) -> bool:
    try:
        st = os.lstat(p)
        return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(st.st_mode)
    except OSError:
        return True


def _extract_date(p: Path) -> datetime:
    m = DATE_RE.search(p.name)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        except ValueError:
            pass
    st = os.lstat(p)
    return datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)


def plan_gfs(
    files: list[Path],
    keep_daily: int = 7,
    keep_weekly: int = 4,
    keep_monthly: int = 12,
) -> tuple[list[Path], list[Path]]:
    """Return (keep_list, delete_list) using newest-per-bucket GFS retention."""
    items = sorted(
        [(f, _extract_date(f)) for f in files],
        key=lambda x: (x[1], x[0].name),
        reverse=True,
    )
    kept: set[Path] = set()
    daily_buckets: set[str] = set()
    weekly_buckets: set[str] = set()
    monthly_buckets: set[str] = set()

    # Always keep the newest snapshot per day up to keep_daily
    for f, dt in items:
        dk = dt.strftime("%Y-%m-%d")
        if dk not in daily_buckets and len(daily_buckets) < keep_daily:
            daily_buckets.add(dk)
            kept.add(f)

    # Keep newest snapshot per ISO week not already covered by daily?
    # Standard GFS: keep newest per unique ISO week up to keep_weekly (excluding already-kept daily? Or distinct weeks!)
    # Keeping distinct non-overlapping weekly buckets after daily ensures deterministic 7 + 4 + 12 = 23 or ~22 total copies.
    for f, dt in items:
        if f in kept:
            continue
        iso = dt.isocalendar()
        wk = f"{iso.year}-W{iso.week:02d}"
        if wk not in weekly_buckets and len(weekly_buckets) < keep_weekly:
            weekly_buckets.add(wk)
            kept.add(f)

    for f, dt in items:
        if f in kept:
            continue
        mk = dt.strftime("%Y-%m")
        if mk not in monthly_buckets and len(monthly_buckets) < keep_monthly:
            monthly_buckets.add(mk)
            kept.add(f)

    keep_list = [f for f, _ in items if f in kept]
    delete_list = [f for f, _ in items if f not in kept]
    return keep_list, delete_list


def main() -> int:
    ap = argparse.ArgumentParser(description="GFS 7d/4w/12m retention pruner (dry-run by default)")
    ap.add_argument("--dir", required=True, help="Directory containing dated backup files")
    ap.add_argument("--pattern", default="*", help="Filename glob pattern (e.g., 'backup-*.sql.gz')")
    ap.add_argument("--keep-daily", type=int, default=7)
    ap.add_argument("--keep-weekly", type=int, default=4)
    ap.add_argument("--keep-monthly", type=int, default=12)
    ap.add_argument("--apply", action="store_true", help="Actually delete files outside GFS retention buckets")
    args = ap.parse_args()

    root = Path(args.dir)
    if not root.is_dir() or _is_reparse(root):
        print(json.dumps({"ok": False, "error": "invalid_or_reparse_dir", "dir": str(root)}))
        return 1

    candidates: list[Path] = []
    for child in sorted(root.iterdir()):
        if _is_reparse(child) or not child.is_file():
            continue
        if fnmatch.fnmatch(child.name, args.pattern):
            candidates.append(child)

    keep_list, delete_list = plan_gfs(
        candidates,
        keep_daily=max(1, args.keep_daily),
        keep_weekly=max(0, args.keep_weekly),
        keep_monthly=max(0, args.keep_monthly),
    )

    deleted_count = 0
    freed_bytes = 0
    errors: list[str] = []
    if args.apply:
        for fp in delete_list:
            try:
                sz = os.lstat(fp).st_size
                fp.unlink()
                deleted_count += 1
                freed_bytes += int(sz)
            except OSError as e:
                errors.append(f"{fp.name}: {e}")

    payload = {
        "ok": len(errors) == 0,
        "applied": bool(args.apply),
        "dir": str(root),
        "pattern": args.pattern,
        "policy": f"{args.keep_daily}d/{args.keep_weekly}w/{args.keep_monthly}m",
        "total_matched": len(candidates),
        "kept_count": len(keep_list),
        "prune_candidate_count": len(delete_list),
        "deleted_count": deleted_count,
        "freed_bytes": freed_bytes,
        "errors": errors,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
