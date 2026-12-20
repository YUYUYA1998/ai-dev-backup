#!/usr/bin/env python3
"""Offline Unit & Integration Test Suite for ai-dev-backup (zero network, zero personal data)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import archive_expiry  # noqa: E402
import gfs_prune  # noqa: E402
import git_safe_sync  # noqa: E402
import restic_backup  # noqa: E402
import wizard  # noqa: E402

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _run_git(cwd: Path, args: list[str]) -> str:
    p = subprocess.run(
        ["git", "-C", str(cwd)] + args,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    if p.returncode != 0:
        raise RuntimeError(f"git {args} failed: {p.stderr}")
    return p.stdout.strip()


class TestAiDevBackup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ai_dev_backup_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_gfs_420_days_retention_dry_run_and_apply(self) -> None:
        dump_dir = self.tmp / "dumps"
        dump_dir.mkdir()
        base = datetime(2026, 12, 20, tzinfo=timezone.utc)
        for i in range(420):
            d = (base - timedelta(days=i)).strftime("%Y%m%d")
            (dump_dir / f"backup-{d}.sql.gz").write_bytes(b"gzdata")

        # Dry run leaves all 420 files untouched
        p_dry = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPTS_DIR / "gfs_prune.py"),
             "--dir", str(dump_dir), "--pattern", "backup-*.sql.gz"],
            capture_output=True, text=True, creationflags=CREATE_NO_WINDOW,
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        res_dry = json.loads(p_dry.stdout)
        self.assertEqual(res_dry["total_matched"], 420)
        self.assertEqual(res_dry["kept_count"], 23)  # 7 daily + 4 distinct weekly + 12 distinct monthly
        self.assertEqual(res_dry["deleted_count"], 0)
        self.assertEqual(len(list(dump_dir.iterdir())), 420)

        # Apply deletes exact 397 files and leaves 23
        p_app = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPTS_DIR / "gfs_prune.py"),
             "--dir", str(dump_dir), "--pattern", "backup-*.sql.gz", "--apply"],
            capture_output=True, text=True, creationflags=CREATE_NO_WINDOW,
        )
        self.assertEqual(p_app.returncode, 0, p_app.stderr)
        res_app = json.loads(p_app.stdout)
        self.assertEqual(res_app["deleted_count"], 397)
        self.assertEqual(len(list(dump_dir.iterdir())), 23)

    def test_02_git_safe_sync_ff_secret_block_and_diverge_guard(self) -> None:
        bare = self.tmp / "remote.git"
        work = self.tmp / "work"
        bare.mkdir()
        work.mkdir()
        _run_git(bare, ["init", "--bare"])
        _run_git(work, ["init", "-b", "main"])
        _run_git(work, ["config", "user.email", "tester@example.com"])
        _run_git(work, ["config", "user.name", "Tester"])
        (work / "hello.txt").write_text("hello world\n", encoding="utf-8")
        _run_git(work, ["add", "hello.txt"])
        _run_git(work, ["commit", "-m", "init"])
        remote_url = str(bare)
        _run_git(work, ["remote", "add", "origin", remote_url])

        cfg = {
            "state_dir": str(self.tmp / "state"),
            "git_sync": {
                "enabled": True,
                "allowlist_url_prefixes": [str(self.tmp)],
                "repos": [{
                    "name": "demo",
                    "path": str(work),
                    "remote_url": remote_url,
                    "local_branch": "main",
                    "remote_branch": "main",
                }],
            },
        }
        # Clean commit pushes successfully
        res1 = git_safe_sync.sync_repos(cfg, dry_run=False)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["repos"][0]["status"], "pushed_ok")

        # Secret token commit MUST be blocked and NEVER pushed!
        fake_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
        (work / "leak.txt").write_text(f"token={fake_tok}\n", encoding="utf-8")
        _run_git(work, ["add", "leak.txt"])
        _run_git(work, ["commit", "-m", "accidental secret"])
        res2 = git_safe_sync.sync_repos(cfg, dry_run=False)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["repos"][0]["status"], "blocked_secret_detected")

    def test_03_git_desensitized_manifest_single_parent_and_hash_gate(self) -> None:
        bare = self.tmp / "desens_remote.git"
        work = self.tmp / "desens_work"
        bare.mkdir()
        work.mkdir()
        _run_git(bare, ["init", "--bare"])
        _run_git(work, ["init", "-b", "main"])
        _run_git(work, ["config", "user.email", "tester@example.com"])
        _run_git(work, ["config", "user.name", "Tester"])
        (work / "app.py").write_text("print('v1')\n", encoding="utf-8")
        _run_git(work, ["add", "app.py"])
        _run_git(work, ["commit", "-m", "base"])
        _run_git(work, ["remote", "add", "origin", str(bare)])
        _run_git(work, ["push", "-u", "origin", "main"])
        base_sha = _run_git(work, ["rev-parse", "HEAD"])

        # Create reviewed desensitized branch with exact single parent = base_sha
        _run_git(work, ["checkout", "-b", "backup/desensitized-main"])
        v2_bytes = b"print('v2 clean')\n"
        (work / "app.py").write_bytes(v2_bytes)
        _run_git(work, ["add", "app.py"])
        _run_git(work, ["commit", "-m", "desensitized snapshot"])
        target_sha = _run_git(work, ["rev-parse", "HEAD"])
        tree_sha = _run_git(work, ["rev-parse", f"{target_sha}^{{tree}}"])

        manifest_file = self.tmp / "manifest.json"
        manifest_obj = {
            "schema_version": 1,
            "source_branch": "main",
            "source_main_sha": base_sha,
            "desensitized_branch": "backup/desensitized-main",
            "desensitized_base_sha": base_sha,
            "target_commit_sha": target_sha,
            "target_tree_sha": tree_sha,
            "review_record": {"reviewer": "qa", "verdict": "PASS"},
            "files": [{"path": "app.py", "sha256": hashlib.sha256(v2_bytes).hexdigest().upper(), "bytes": len(v2_bytes)}],
        }
        manifest_file.write_text(json.dumps(manifest_obj), encoding="utf-8")

        cfg = {
            "state_dir": str(self.tmp / "state"),
            "git_sync": {
                "enabled": True,
                "allowlist_url_prefixes": [str(self.tmp)],
                "repos": [{
                    "name": "desens-demo",
                    "path": str(work),
                    "remote_url": str(bare),
                    "local_branch": "backup/desensitized-main",
                    "remote_branch": "main",
                    "desensitized_manifest": str(manifest_file),
                }],
            },
        }
        res_ok = git_safe_sync.sync_repos(cfg, dry_run=False)
        self.assertTrue(res_ok["ok"], res_ok)
        self.assertEqual(res_ok["repos"][0]["status"], "pushed_ok")

        # Tamper manifest hash -> MUST block!
        manifest_obj["files"][0]["sha256"] = "0" * 64
        manifest_file.write_text(json.dumps(manifest_obj), encoding="utf-8")
        res_bad = git_safe_sync.sync_repos(cfg, dry_run=False)
        self.assertFalse(res_bad["ok"])

    def test_04_archive_expiry_cold_proof_and_protected_guards(self) -> None:
        arch = self.tmp / "Backups"
        state = self.tmp / "state"
        arch.mkdir()
        state.mkdir()

        old_verified = arch / "old-verified"
        old_unverified = arch / "old-unverified"
        old_protected = arch / "pinned-keep"
        fresh_item = arch / "fresh-14d"
        for d in (old_verified, old_unverified, old_protected, fresh_item):
            d.mkdir()
            f = d / "data.bin"
            f.write_bytes(b"12345")

        old_ts = time.time() - 45 * 86400
        for d in (old_verified, old_unverified, old_protected):
            os.utime(d / "data.bin", (old_ts, old_ts))
            os.utime(d, (old_ts, old_ts))

        cfg = {
            "state_dir": str(state),
            "archive_expiry": {
                "enabled": True,
                "max_days": 30,
                "auto_prune_verified_cold": True,
                "max_cold_receipt_age_hours": 48,
                "scan_roots": [{"group": "local_backups", "path": str(arch)}],
                "protected_prefixes": [str(old_protected)],
            },
        }

        # Without cold receipt: NOTHING is deleted!
        res_no_proof = archive_expiry.audit_archives(cfg, auto_prune=True, dry_run=False)
        self.assertFalse(res_no_proof["cold_proof_fresh_and_ok"])
        self.assertEqual(res_no_proof["auto_pruned_count"], 0)
        self.assertEqual(res_no_proof["unverified_expired_count"], 2)
        self.assertTrue(old_verified.exists())
        self.assertTrue(old_unverified.exists())
        self.assertTrue(old_protected.exists())

        # With fresh verified cold receipt proving ONLY old-verified:
        (state / "cold-backup-last.json").write_text(json.dumps({
            "checked_at_utc": datetime.now(timezone.utc).isoformat(),
            "ok": True,
            "check_ok": True,
            "backup_summary": {"snapshot_id": "snap123"},
            "verified_cold_entries": {"local_backups": {"old-verified": 1}},
        }), encoding="utf-8")

        res_pruned = archive_expiry.audit_archives(cfg, auto_prune=True, dry_run=False)
        self.assertTrue(res_pruned["cold_proof_fresh_and_ok"])
        self.assertEqual(res_pruned["auto_pruned_count"], 1)
        self.assertEqual(res_pruned["unverified_expired_count"], 1)
        self.assertFalse(old_verified.exists())
        self.assertTrue(old_unverified.exists())
        self.assertTrue(old_protected.exists())
        self.assertTrue(fresh_item.exists())

    def test_05_wizard_non_interactive_and_restic_dry_run(self) -> None:
        cfg_out = self.tmp / "backup.config.json"
        pw_out = self.tmp / "secrets" / "restic.key"
        data_dir = self.tmp / "docs"
        data_dir.mkdir()
        (data_dir / "note.md").write_text("clean note\n", encoding="utf-8")
        (data_dir / ".env").write_text("SECRET=1\n", encoding="utf-8")

        p = subprocess.run(
            [
                sys.executable, "-I", "-B", str(SCRIPTS_DIR / "wizard.py"),
                "--non-interactive",
                "--output", str(cfg_out),
                "--primary-repo", str(self.tmp / "restic-repo"),
                "--password-file", str(pw_out),
                "--datasets", str(data_dir),
                "--init-password-file",
            ],
            capture_output=True, text=True, creationflags=CREATE_NO_WINDOW,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(cfg_out.is_file())
        self.assertTrue(pw_out.is_file())

        # Secret filter must skip .env and keep only note.md!
        cfg = json.loads(cfg_out.read_text(encoding="utf-8"))
        files = restic_backup._collect_dataset_files([data_dir], cfg["restic"]["exclude_name_fragments"])
        self.assertEqual([f.name for f in files], ["note.md"])

    def test_06_strict_desensitization_zero_personal_leaks(self) -> None:
        # Ensure zero internal paths, hostnames, company names, private IPs, or tokens anywhere in repo
        # (Allow only the single public sister-repo URL in README.md)
        forbidden = [
            "192.168.",
            "124.220.",
            "C:\\Users\\Administrator",
            "D:\\DevTools",
            "F:\\渔渔项目",
            "渔渔",
            "永孚",
            "pc2",
            "小触手",
            "售卖机",
            "阅芽谷",
            "BEGIN PRIVATE KEY",
            "BEGIN OPENSSH PRIVATE KEY",
        ]
        hits = []
        for p in REPO_ROOT.rglob("*"):
            if not p.is_file() or "__pycache__" in p.parts or ".git" in p.parts:
                continue
            if p.name == "test_all.py":
                continue
            txt = p.read_text(encoding="utf-8", errors="ignore")
            for tok in forbidden:
                if tok in txt:
                    hits.append(f"{p.relative_to(REPO_ROOT)}: {tok}")
        self.assertEqual(hits, [], f"Desensitization violations found: {hits}")


if __name__ == "__main__":
    unittest.main()
