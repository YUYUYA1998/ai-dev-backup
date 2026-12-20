#!/usr/bin/env python3
"""Unified One-Command Backup Orchestrator (Restic Cold Backup + Git Safe Sync + 30-Day Archive Audit).

Supports `--precheck-exit` for zero-token scheduled tasks:
- Exit 1 when completely healthy (skip LLM alert)
- Exit 0 only when a real anomaly requires human or AI attention
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
SCRIPTS_DIR = Path(__file__).resolve().parent


def _run_step(script: str, args: list[str], timeout: int = 3600) -> tuple[int, dict[str, object]]:
    p = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(SCRIPTS_DIR / script)] + args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )
    data: dict[str, object] = {}
    if p.stdout.strip():
        try:
            data = json.loads(p.stdout)
        except Exception:
            data = {"raw_tail": p.stdout.strip()[-300:]}
    return p.returncode, data


def main() -> int:
    ap = argparse.ArgumentParser(description="Unified ai-dev-backup orchestrator")
    ap.add_argument("--config", required=True, help="Path to backup.config.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify-restore", action="store_true")
    ap.add_argument("--precheck-exit", action="store_true", help="Exit 1 if clean/ok, Exit 0 if anomaly")
    args = ap.parse_args()

    cfg_path = str(Path(args.config).resolve())
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    state_dir = Path(str(cfg.get("state_dir") or "./.backup-state"))
    anomalies: list[str] = []

    # 1. Restic encrypted deduplicated backup
    r_args = ["--config", cfg_path]
    if args.dry_run:
        r_args.append("--dry-run")
    if args.verify_restore:
        r_args.append("--verify-restore")
    r_rc, r_data = _run_step("restic_backup.py", r_args, timeout=3600)
    if r_rc != 0 or not r_data.get("ok"):
        anomalies.append("restic_backup_failed")

    # 2. Safe Git private repo sync
    g_args = ["--config", cfg_path] + (["--dry-run"] if args.dry_run else [])
    g_rc, g_data = _run_step("git_safe_sync.py", g_args, timeout=300)
    if g_rc != 0 or not g_data.get("ok"):
        for a in (g_data.get("anomalies") or []):  # type: ignore[union-attr]
            anomalies.append(f"git:{a}")

    # 3. 30-day archive expiry audit (and cold-verified auto-prune if enabled in config)
    a_args = ["--config", cfg_path] + (["--dry-run"] if args.dry_run else [])
    a_rc, a_data = _run_step("archive_expiry.py", a_args, timeout=300)
    if a_rc != 0 or not a_data.get("ok"):
        anomalies.append("archive_expiry_failed")

    receipt = {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "dry_run": bool(args.dry_run),
        "ok": len(anomalies) == 0,
        "anomalies": anomalies,
        "restic": r_data,
        "git_sync": g_data,
        "archive_expiry": a_data,
    }
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "nightly-backup-last.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    if args.precheck_exit:
        return 1 if not anomalies else 0
    return 0 if not anomalies else 1


if __name__ == "__main__":
    sys.exit(main())
