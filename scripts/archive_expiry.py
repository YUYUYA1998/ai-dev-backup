#!/usr/bin/env python3
"""30-Day Local Archive Expiry Auditor & Cold-Verified Auto-Pruner.

Safety Guarantees:
- Default mode is strictly READ-ONLY.
- With `--auto-prune-verified-cold` (or config `auto_prune_verified_cold: true`), deletes an entry
  older than `max_days` ONLY IF ALL four gates pass simultaneously:
  1. Not under `protected_prefixes`.
  2. Not a symlink / junction / reparse point.
  3. Fresh (`<= max_cold_receipt_age_hours`), integrity-checked (`ok=true`, `check_ok=true`)
     `cold-backup-last.json` proves the exact entry exists in Restic cold storage with
     `restic_files >= local_files > 0`.
  4. Not in `--dry-run` mode.
- Unverified expired items are NEVER auto-deleted (read-only reminder only).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
import time

SECRET_NAME_FRAGMENTS = (".env", ".key", ".pem", "id_rsa", "id_ed25519", "credentials", "secret")
DENY_NAMES = {"desktop.ini", "thumbs.db", ".ds_store"}


def _is_reparse(p: Path) -> bool:
    try:
        st = os.lstat(p)
        return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(st.st_mode)
    except OSError:
        return True


def _entry_meta(p: Path) -> tuple[float, int, int, bool]:
    st = os.lstat(p)
    if not stat.S_ISDIR(st.st_mode):
        return float(st.st_mtime), int(st.st_size), 1, False
    newest = float(st.st_mtime)
    total_b = 0
    reg_files = 0
    seen = 0
    for dp, ds, fs in os.walk(p, followlinks=False):
        dp_p = Path(dp)
        ds[:] = [d for d in ds if not _is_reparse(dp_p / d)]
        for fn in fs:
            fp = dp_p / fn
            if _is_reparse(fp):
                continue
            try:
                fst = os.lstat(fp)
            except OSError:
                continue
            if fst.st_mtime > newest:
                newest = float(fst.st_mtime)
            total_b += int(fst.st_size)
            low = fn.lower()
            if stat.S_ISREG(fst.st_mode) and low not in DENY_NAMES and not any(f in low for f in SECRET_NAME_FRAGMENTS):
                reg_files += 1
            seen += 1
            if seen >= 20000:
                return newest, total_b, reg_files, True
    return newest, total_b, reg_files, False


def _load_cold_proof(cold_receipt: Path, max_age_hours: float) -> tuple[bool, str | None, dict[str, dict[str, int]]]:
    if not cold_receipt.is_file():
        return False, None, {}
    try:
        data = json.loads(cold_receipt.read_text(encoding="utf-8"))
    except Exception:
        return False, None, {}
    if not (data.get("ok") is True and data.get("check_ok") is True):
        return False, None, {}
    ts_str = str(data.get("checked_at_utc") or "")
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        if age_h > max_age_hours or age_h < -1.0:
            return False, None, {}
    except Exception:
        return False, None, {}
    snap_id = (data.get("backup_summary") or {}).get("snapshot_id")
    verified = data.get("verified_cold_entries")
    if not isinstance(verified, dict):
        return False, str(snap_id) if snap_id else None, {}
    return True, str(snap_id) if snap_id else None, verified


def _safe_delete_no_follow(target: Path) -> tuple[int, int, list[str]]:
    if _is_reparse(target):
        return 0, 0, ["refused_reparse_root"]
    if target.is_file():
        try:
            sz = os.lstat(target).st_size
            os.chmod(target, 0o666)
            os.unlink(target)
            return 1, int(sz), []
        except OSError as e:
            return 0, 0, [f"{target}: {e}"]
    deleted_files = 0
    deleted_bytes = 0
    errors: list[str] = []
    for dp, dns, fns in os.walk(str(target), topdown=False, followlinks=False):
        dp_p = Path(dp)
        for fn in fns:
            p = dp_p / fn
            try:
                st = os.lstat(p)
                sz = int(st.st_size) if not _is_reparse(p) else 0
                os.chmod(p, 0o666)
                os.unlink(p)
                deleted_files += 1
                deleted_bytes += sz
            except OSError as e:
                errors.append(f"{p}: {e}")
        for dn in dns:
            p = dp_p / dn
            try:
                os.chmod(p, 0o777)
                os.rmdir(p)
            except OSError as e:
                errors.append(f"{p}: {e}")
    try:
        os.chmod(target, 0o777)
        os.rmdir(target)
    except OSError as e:
        errors.append(f"{target}: {e}")
    return deleted_files, deleted_bytes, errors


def audit_archives(cfg: dict[str, object], auto_prune: bool | None = None, dry_run: bool = False) -> dict[str, object]:
    ae = cfg.get("archive_expiry") or {}
    state_dir = Path(str(cfg.get("state_dir") or "./.backup-state"))
    if not ae.get("enabled", True):  # type: ignore[union-attr]
        return {"ok": True, "skipped": True, "auto_pruned_count": 0, "unverified_expired_count": 0, "prune_errors": []}

    max_days = float(ae.get("max_days", 30.0))  # type: ignore[union-attr]
    do_prune = bool(ae.get("auto_prune_verified_cold", False)) if auto_prune is None else bool(auto_prune)  # type: ignore[union-attr]
    max_receipt_h = float(ae.get("max_cold_receipt_age_hours", 48.0))  # type: ignore[union-attr]
    protected = {str(Path(p).resolve()).lower() for p in (ae.get("protected_prefixes") or [])}  # type: ignore[union-attr]

    cold_ok, snap_id, verified_map = _load_cold_proof(state_dir / "cold-backup-last.json", max_receipt_h)
    now = time.time()
    all_items = []
    auto_pruned = []
    unverified_expired = []
    prune_errors = []

    for sr in (ae.get("scan_roots") or []):  # type: ignore[union-attr]
        grp = str(sr.get("group") or "default")
        root = Path(str(sr.get("path") or ""))
        if not root.is_dir() or _is_reparse(root):
            continue
        for child in sorted(root.iterdir()):
            if child.name.lower() in DENY_NAMES or _is_reparse(child):
                continue
            norm = str(child.resolve()).lower()
            is_prot = any(norm == pref or norm.startswith(pref + os.sep) for pref in protected)
            newest_mt, size_b, reg_files, capped = _entry_meta(child)
            age_days = round((now - newest_mt) / 86400.0, 1)
            is_exp = (not is_prot) and (age_days >= max_days)

            grp_v = verified_map.get(grp, {}) if cold_ok else {}
            r_files = int(grp_v.get(child.name, 0)) if isinstance(grp_v, dict) else 0
            verified = bool(cold_ok and (not capped) and reg_files > 0 and r_files >= reg_files)

            rec = {
                "group": grp,
                "name": child.name,
                "path": str(child),
                "age_days": age_days,
                "size_mib": round(size_b / (1024 * 1024), 2),
                "local_files": reg_files,
                "protected": is_prot,
                "expired": is_exp,
                "verified_in_cold": verified,
                "action": "keep",
            }
            if is_exp:
                if do_prune and verified:
                    if dry_run:
                        rec["action"] = "dry_run_would_auto_prune"
                        auto_pruned.append(rec)
                    else:
                        df, db, errs = _safe_delete_no_follow(child)
                        rec["action"] = "auto_pruned_verified_cold" if not errs else "auto_prune_error"
                        rec["deleted_files"] = df
                        rec["deleted_bytes"] = db
                        rec["cold_snapshot_id"] = snap_id
                        auto_pruned.append(rec)
                        prune_errors.extend(errs[:10])
                else:
                    rec["action"] = "remind_only_unverified_cold"
                    unverified_expired.append(rec)
            all_items.append(rec)

    return {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "ok": len(prune_errors) == 0,
        "cold_proof_fresh_and_ok": cold_ok,
        "auto_prune_enabled": do_prune,
        "dry_run": bool(dry_run),
        "total_tracked": len(all_items),
        "auto_pruned_count": len(auto_pruned),
        "unverified_expired_count": len(unverified_expired),
        "unverified_expired_total_mib": round(sum(float(x["size_mib"]) for x in unverified_expired), 2),
        "prune_errors": prune_errors,
        "auto_pruned_items": auto_pruned,
        "unverified_expired_items": unverified_expired,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="30-day archive expiry auditor & cold-verified auto-pruner")
    ap.add_argument("--config", required=True)
    ap.add_argument("--auto-prune-verified-cold", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    state_dir = Path(str(cfg.get("state_dir") or "./.backup-state"))
    auto_p = True if args.auto_prune_verified_cold else None
    payload = audit_archives(cfg, auto_prune=auto_p, dry_run=args.dry_run)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "archive-expiry-last.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
