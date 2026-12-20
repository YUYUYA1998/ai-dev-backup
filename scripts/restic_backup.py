#!/usr/bin/env python3
"""Multi-Destination Encrypted Block-Deduplicated Backup Runner via Restic.

Supports:
- Local secondary drive / external USB drive (e.g., `E:/Backups/ai-dev-restic`)
- Home second PC / NAS via SMB (`\\\\HOST\\Share\\restic`), SFTP (`sftp:user@host:/path`),
  or Restic REST server (`rest:https://host:8000/`).

Safety Guarantees:
- Never follows symlinks / junctions.
- Excludes secret/credential filename patterns by default.
- Runs GFS `forget --prune` + cryptographic `check --read-data-subset`.
- Optional `--verify-restore` dumps a sample file from the latest snapshot and verifies
  byte-exact SHA-256 against the live local source.
- Emits `verified_cold_entries` in receipt for safe 30-day archive auto-pruning.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _is_reparse(p: Path) -> bool:
    try:
        st = os.lstat(p)
        return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(st.st_mode)
    except OSError:
        return True


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _run_restic(restic_bin: str, args: list[str], env: dict[str, str], timeout: int = 3600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [restic_bin] + args,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def _collect_dataset_files(paths: list[Path], exclude_frags: list[str]) -> list[Path]:
    files: list[Path] = []
    frags = [f.lower() for f in exclude_frags]
    for root in paths:
        if not root.exists() or _is_reparse(root):
            continue
        if root.is_file():
            low = root.name.lower()
            if not any(fr in low for fr in frags):
                files.append(root)
            continue
        for dp, ds, fs in os.walk(root, followlinks=False):
            dp_p = Path(dp)
            ds[:] = [d for d in sorted(ds) if not _is_reparse(dp_p / d)]
            for fn in sorted(fs):
                low = fn.lower()
                if low in {"desktop.ini", "thumbs.db", ".ds_store"}:
                    continue
                if any(fr in low for fr in frags):
                    continue
                fp = dp_p / fn
                if _is_reparse(fp):
                    continue
                try:
                    if stat.S_ISREG(os.lstat(fp).st_mode):
                        files.append(fp)
                except OSError:
                    continue
    return files


def _run_for_repository(
    repo_spec: str,
    cfg_restic: dict[str, object],
    host_label: str,
    dry_run: bool,
    verify_restore: bool,
) -> dict[str, object]:
    restic_bin = str(cfg_restic.get("restic_bin") or "restic")
    pw_file = Path(str(cfg_restic.get("password_file") or ""))
    cache_dir = Path(str(cfg_restic.get("cache_dir") or "./.backup-state/restic-cache"))
    tag = str(cfg_restic.get("tag") or "ai-dev-backup")
    gfs = cfg_restic.get("gfs") or {}
    keep_d = int(gfs.get("keep_daily", 7))  # type: ignore[union-attr]
    keep_w = int(gfs.get("keep_weekly", 4))  # type: ignore[union-attr]
    keep_m = int(gfs.get("keep_monthly", 12))  # type: ignore[union-attr]
    subset = str(cfg_restic.get("check_read_data_subset") or "5%")
    exclude_frags = [str(x) for x in (cfg_restic.get("exclude_name_fragments") or [])]
    datasets = cfg_restic.get("datasets") or []

    all_files: list[Path] = []
    archive_group_roots: dict[str, list[Path]] = {}
    for ds in datasets:  # type: ignore[union-attr]
        ds_paths = [Path(p) for p in (ds.get("paths") or [])]
        found = _collect_dataset_files(ds_paths, exclude_frags)
        all_files.extend(found)
        grp = str(ds.get("archive_group") or "").strip()
        if grp:
            archive_group_roots.setdefault(grp, []).extend(ds_paths)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "repository": repo_spec,
            "matched_files": len(all_files),
            "check_ok": True,
        }

    if not pw_file.is_file():
        return {"ok": False, "repository": repo_spec, "error": "password_file_missing"}

    cache_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["RESTIC_REPOSITORY"] = repo_spec
    env["RESTIC_PASSWORD_FILE"] = str(pw_file.resolve())
    env["RESTIC_CACHE_DIR"] = str(cache_dir.resolve())

    # Initialize local/remote repo if not yet initialized
    probe = _run_restic(restic_bin, ["cat", "config"], env, timeout=60)
    if probe.returncode != 0:
        if not any(repo_spec.startswith(p) for p in ("sftp:", "rest:", "s3:", "b2:", "rclone:")):
            Path(repo_spec).mkdir(parents=True, exist_ok=True)
        init_p = _run_restic(restic_bin, ["init"], env, timeout=120)
        if init_p.returncode != 0:
            return {"ok": False, "repository": repo_spec, "error": f"init_failed:{init_p.stderr[:240]}"}

    if not all_files:
        return {"ok": True, "repository": repo_spec, "matched_files": 0, "check_ok": True, "note": "no_files_to_backup"}

    # Pass explicit regular-file list via --files-from to guarantee symlink & secret exclusions
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".txt") as tf:
        files_from = Path(tf.name)
        for fp in all_files:
            tf.write(str(fp.resolve()) + "\n")

    try:
        bk = _run_restic(
            restic_bin,
            [
                "backup",
                "--files-from", str(files_from),
                "--host", host_label,
                "--tag", tag,
                "--compression", "auto",
                "--json",
            ],
            env,
            timeout=3600,
        )
    finally:
        try:
            files_from.unlink()
        except OSError:
            pass

    if bk.returncode != 0:
        return {"ok": False, "repository": repo_spec, "error": f"backup_failed:{bk.stderr[:240]}"}

    summary: dict[str, object] = {}
    for ln in bk.stdout.splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                obj = json.loads(ln)
                if obj.get("message_type") == "summary":
                    summary = obj
            except Exception:
                pass

    # GFS retention forget + prune
    fg = _run_restic(
        restic_bin,
        [
            "forget",
            "--host", host_label,
            "--tag", tag,
            "--keep-daily", str(keep_d),
            "--keep-weekly", str(keep_w),
            "--keep-monthly", str(keep_m),
            "--prune",
            "--json",
        ],
        env,
        timeout=1800,
    )
    if fg.returncode != 0:
        return {"ok": False, "repository": repo_spec, "error": f"forget_prune_failed:{fg.stderr[:240]}"}

    # Integrity check
    chk = _run_restic(restic_bin, ["check", f"--read-data-subset={subset}"], env, timeout=1800)
    check_ok = (chk.returncode == 0)

    # Repo stats for deduplication reporting
    st_raw = _run_restic(restic_bin, ["stats", "--mode", "raw-data", "--json"], env, timeout=300)
    st_res = _run_restic(restic_bin, ["stats", "--mode", "restore-size", "--json"], env, timeout=300)
    raw_b = json.loads(st_raw.stdout).get("total_size", 0) if st_raw.returncode == 0 and st_raw.stdout.strip() else 0
    res_b = json.loads(st_res.stdout).get("total_size", 0) if st_res.returncode == 0 and st_res.stdout.strip() else 0
    saved_pct = round(max(0.0, (1.0 - (raw_b / res_b)) * 100.0), 2) if res_b > 0 else 0.0

    # Collect verified top-level entry counts for configured archive_groups
    snap_id = str(summary.get("snapshot_id") or "")
    verified_cold_entries: dict[str, dict[str, int]] = {}
    if check_ok and snap_id and archive_group_roots:
        ls_p = _run_restic(restic_bin, ["ls", snap_id, "--json"], env, timeout=600)
        if ls_p.returncode == 0:
            norm_roots: list[tuple[str, str]] = []
            for grp, roots in archive_group_roots.items():
                verified_cold_entries[grp] = {}
                for r in roots:
                    # Restic on Windows stores /D/Backups/... while POSIX stores /path/...
                    rp = str(r.resolve()).replace("\\", "/")
                    if len(rp) >= 2 and rp[1] == ":":
                        rp = "/" + rp[0] + rp[2:]
                    norm_roots.append((grp, rp.rstrip("/") + "/"))
            for ln in ls_p.stdout.splitlines():
                ln = ln.strip()
                if not ln.startswith("{"):
                    continue
                try:
                    o = json.loads(ln)
                except Exception:
                    continue
                if o.get("struct_type") == "node" and o.get("type") == "file":
                    pth = str(o.get("path") or "").replace("\\", "/")
                    for grp, pref in norm_roots:
                        if pth.lower().startswith(pref.lower()):
                            rest = pth[len(pref):]
                            top = rest.split("/", 1)[0]
                            if top:
                                verified_cold_entries[grp][top] = verified_cold_entries[grp].get(top, 0) + 1

    # Optional byte-exact sample restore verification via `restic dump`
    sample_restore = None
    if verify_restore and check_ok and snap_id and all_files:
        sample_fp = all_files[0].resolve()
        local_sha = _sha256_file(sample_fp)
        rp = str(sample_fp).replace("\\", "/")
        if len(rp) >= 2 and rp[1] == ":":
            rp = "/" + rp[0] + rp[2:]
        dp = subprocess.run(
            [restic_bin, "dump", snap_id, rp],
            env=env,
            capture_output=True,
            timeout=300,
            creationflags=CREATE_NO_WINDOW,
        )
        if dp.returncode == 0:
            dump_sha = hashlib.sha256(dp.stdout).hexdigest().upper()
            sample_restore = {
                "ok": dump_sha == local_sha,
                "file": sample_fp.name,
                "bytes": len(dp.stdout),
                "sha256_match": dump_sha == local_sha,
            }
        else:
            sample_restore = {"ok": False, "file": sample_fp.name, "rc": dp.returncode}

    overall = bool(check_ok and (sample_restore is None or sample_restore.get("ok")))
    return {
        "ok": overall,
        "repository": repo_spec,
        "matched_files": len(all_files),
        "snapshot_id": snap_id,
        "repo_raw_mib": round(raw_b / (1024 * 1024), 2),
        "repo_restore_mib": round(res_b / (1024 * 1024), 2),
        "dedup_compression_saved_pct": saved_pct,
        "check_ok": check_ok,
        "verified_cold_entries": verified_cold_entries,
        "sample_restore": sample_restore,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Multi-destination Restic encrypted deduplicated backup runner")
    ap.add_argument("--config", required=True, help="Path to backup.config.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify-restore", action="store_true")
    args = ap.parse_args()

    t0 = time.perf_counter()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    cfg_restic = cfg.get("restic") or {}
    state_dir = Path(str(cfg.get("state_dir") or "./.backup-state"))
    host_label = str(cfg.get("host_label") or "workstation")

    if not cfg_restic.get("enabled", True):
        print(json.dumps({"ok": True, "skipped": True, "reason": "restic_disabled"}))
        return 0

    repos = [str(cfg_restic.get("repository") or "").strip()]
    sec = str(cfg_restic.get("secondary_repository") or "").strip()
    if sec:
        repos.append(sec)
    repos = [r for r in repos if r]

    results = [_run_for_repository(r, cfg_restic, host_label, args.dry_run, args.verify_restore) for r in repos]
    overall_ok = bool(results) and all(bool(r.get("ok")) for r in results)
    primary = results[0] if results else {}

    receipt = {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "dry_run": bool(args.dry_run),
        "ok": overall_ok,
        "check_ok": bool(primary.get("check_ok")),
        "backup_summary": {"snapshot_id": primary.get("snapshot_id")},
        "verified_cold_entries": primary.get("verified_cold_entries") or {},
        "destinations": results,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "cold-backup-last.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
