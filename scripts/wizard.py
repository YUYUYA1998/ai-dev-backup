#!/usr/bin/env python3
"""Beginner-Friendly Interactive Setup Wizard for ai-dev-backup.

Generates a clean `backup.config.json` (plus optional random Restic password file outside Git)
in 5 plain-language questions, or via `--non-interactive` flags for automation & AI Agents.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import sys


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [默认: {default}]" if default else ""
    ans = input(f"{prompt}{suffix}: ").strip()
    return ans if ans else default


def build_config(
    host_label: str,
    primary_repo: str,
    secondary_repo: str,
    password_file: str,
    dataset_paths: list[str],
    github_user: str,
    git_repo_paths: list[str],
    archive_dir: str,
    auto_prune_verified: bool,
) -> dict[str, object]:
    datasets = []
    if dataset_paths:
        datasets.append({
            "name": "important-data",
            "paths": dataset_paths,
            "archive_group": "",
        })
    if archive_dir:
        datasets.append({
            "name": "local-archives",
            "paths": [archive_dir],
            "archive_group": "local_archives",
        })

    repos = []
    for rp in git_repo_paths:
        p = Path(rp)
        rname = p.name or "my-repo"
        repos.append({
            "name": rname,
            "path": rp,
            "remote_url": f"https://github.com/{github_user}/{rname}.git" if github_user else "",
            "local_branch": "main",
            "remote_branch": "main",
            "desensitized_manifest": "",
        })

    return {
        "schema_version": 1,
        "host_label": host_label,
        "state_dir": "./.backup-state",
        "restic": {
            "enabled": bool(primary_repo),
            "restic_bin": "restic",
            "repository": primary_repo,
            "secondary_repository": secondary_repo,
            "password_file": password_file,
            "cache_dir": "./.backup-state/restic-cache",
            "tag": "ai-dev-backup",
            "gfs": {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12},
            "check_read_data_subset": "5%",
            "exclude_name_fragments": [
                ".env", ".key", ".pem", "id_rsa", "id_ed25519", "credentials", "secret",
            ],
            "datasets": datasets,
        },
        "git_sync": {
            "enabled": bool(repos and github_user),
            "allowlist_url_prefixes": [f"https://github.com/{github_user}/"] if github_user else [],
            "repos": repos,
        },
        "archive_expiry": {
            "enabled": bool(archive_dir),
            "max_days": 30,
            "auto_prune_verified_cold": bool(auto_prune_verified),
            "max_cold_receipt_age_hours": 48,
            "scan_roots": [{"group": "local_archives", "path": archive_dir}] if archive_dir else [],
            "protected_prefixes": [],
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Plain-language setup wizard for ai-dev-backup")
    ap.add_argument("--output", default="backup.config.json", help="Output config JSON path")
    ap.add_argument("--non-interactive", action="store_true", help="Build config from CLI flags without prompting")
    ap.add_argument("--host-label", default=socket.gethostname() or "my-workstation")
    ap.add_argument("--primary-repo", default="E:/Backups/ai-dev-restic")
    ap.add_argument("--secondary-repo", default="")
    ap.add_argument("--password-file", default="./.secrets/restic.key")
    ap.add_argument("--datasets", default="", help="Comma-separated paths to back up")
    ap.add_argument("--github-user", default="")
    ap.add_argument("--git-repos", default="", help="Comma-separated local Git repo paths")
    ap.add_argument("--archive-dir", default="")
    ap.add_argument("--auto-prune-verified", action="store_true")
    ap.add_argument("--init-password-file", action="store_true", help="Generate random password file if missing")
    args = ap.parse_args()

    if args.non_interactive:
        ds_paths = [x.strip() for x in args.datasets.split(",") if x.strip()]
        git_paths = [x.strip() for x in args.git_repos.split(",") if x.strip()]
        cfg = build_config(
            host_label=args.host_label,
            primary_repo=args.primary_repo,
            secondary_repo=args.secondary_repo,
            password_file=args.password_file,
            dataset_paths=ds_paths,
            github_user=args.github_user,
            git_repo_paths=git_paths,
            archive_dir=args.archive_dir,
            auto_prune_verified=args.auto_prune_verified,
        )
        pw_path = Path(args.password_file)
    else:
        print("=== ai-dev-backup 5 步快速配置向导 ===\n")
        primary = _ask("1) 加密冷备主去向（本机另一块盘/移动硬盘路径，或 sftp:/rest: 地址）", args.primary_repo)
        secondary = _ask("2) 异地第二去向（如家里第二台电脑/NAS 路径，留空跳过）", "")
        ds_raw = _ask("3) 需要加密冷备的重要目录（多个目录用英文逗号隔开）", "D:/Documents/Work")
        gh_user = _ask("4) 你的 GitHub 用户名（用于代码私库快进备份，留空跳过）", "")
        git_raw = _ask("   要自动同步的本地 Git 项目目录（多个用逗号隔开，留空跳过）", "") if gh_user else ""
        arch_dir = _ask("5) 本地临时归档/旧备份目录（满 30 天自动巡检，留空跳过）", "")
        auto_p = _ask("   已确认进冷备的满 30 天本地归档是否自动清理？(y/N)", "N").lower() == "y" if arch_dir else False

        ds_paths = [x.strip() for x in ds_raw.split(",") if x.strip()]
        git_paths = [x.strip() for x in git_raw.split(",") if x.strip()]
        pw_path = Path(args.password_file)
        cfg = build_config(
            host_label=args.host_label,
            primary_repo=primary,
            secondary_repo=secondary,
            password_file=str(pw_path),
            dataset_paths=ds_paths,
            github_user=gh_user,
            git_repo_paths=git_paths,
            archive_dir=arch_dir,
            auto_prune_verified=auto_p,
        )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    pw_created = False
    if (args.init_password_file or not args.non_interactive) and not pw_path.exists():
        pw_path.parent.mkdir(parents=True, exist_ok=True)
        pw_path.write_text(secrets.token_urlsafe(36) + "\n", encoding="utf-8")
        try:
            os.chmod(pw_path, 0o600)
        except OSError:
            pass
        pw_created = True

    print(json.dumps({
        "ok": True,
        "config_written": str(out_path),
        "password_file_created": pw_created,
        "next_step": f"python scripts/run_backup.py --config {out_path} --dry-run",
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
