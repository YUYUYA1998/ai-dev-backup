#!/usr/bin/env python3
"""Safe Committed-Only Git Private Repository Backup Syncer.

Safety Guarantees:
1. NEVER runs `git add`, `git commit`, or `git push --force`.
2. Scans outgoing unpushed commit diffs for obvious leaked secrets/tokens before pushing.
3. Enforces URL allowlist prefixes so backups never accidentally push to unintended public repos.
4. Supports BOTH standard mainline fast-forward (`main -> main`) AND strict reviewed desensitized
   export branches (`desensitized_manifest` -> checks single-parent == remote base, exact commit &
   tree SHA, full per-file SHA-256 manifest match, and alerts if source `main` moved ahead!).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

SECRET_PAT = re.compile(
    r"(?:gh[opsu]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{24,})"
)


def _git(repo: Path, args: list[str], timeout: int = 45) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo)] + args,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=CREATE_NO_WINDOW,
    )


def _git_bytes(repo: Path, args: list[str], timeout: int = 45) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo)] + args,
        capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW,
    )


def _find_remote(repo: Path, expected_url: str) -> str | None:
    p = _git(repo, ["remote", "-v"])
    if p.returncode != 0:
        return None
    norm = expected_url.rstrip("/").lower()
    for ln in p.stdout.splitlines():
        parts = ln.split()
        if len(parts) >= 2 and parts[1].rstrip("/").lower() == norm:
            return parts[0]
    return None


def _verify_desensitized_manifest(repo: Path, manifest_path: Path, rem: str, remote_branch: str) -> tuple[bool, str]:
    if not manifest_path.is_file():
        return False, "desensitized_manifest_missing"
    try:
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return False, "desensitized_manifest_invalid_json"

    rev = m.get("review_record") or {}
    if rev.get("verdict") != "PASS":
        return False, "desensitized_review_not_pass"

    d_branch = str(m.get("desensitized_branch") or "")
    target_commit = str(m.get("target_commit_sha") or "")
    target_tree = str(m.get("target_tree_sha") or "")
    base_sha = str(m.get("desensitized_base_sha") or "")
    src_branch = str(m.get("source_branch") or "main")
    src_sha = str(m.get("source_main_sha") or "")

    head_sha = _git(repo, ["rev-parse", f"refs/heads/{d_branch}"]).stdout.strip()
    if not head_sha or head_sha != target_commit:
        return False, "desensitized_commit_sha_mismatch"

    tree_sha = _git(repo, ["rev-parse", f"{target_commit}^{{tree}}"]).stdout.strip()
    if tree_sha != target_tree:
        return False, "desensitized_tree_sha_mismatch"

    # Strict single-parent check: parents == [desensitized_base_sha]
    parents_line = _git(repo, ["rev-list", "--parents", "-n", "1", target_commit]).stdout.strip().split()
    parents = parents_line[1:]
    if len(parents) != 1 or parents[0] != base_sha:
        return False, "desensitized_single_parent_mismatch"

    # Remote baseline check (anti-rollback / post-squash detection)
    rem_ref = f"refs/remotes/{rem}/{remote_branch}"
    if _git(repo, ["show-ref", "--verify", "--quiet", rem_ref]).returncode == 0:
        rem_sha = _git(repo, ["rev-parse", rem_ref]).stdout.strip()
        if rem_sha != base_sha:
            return False, f"remote_baseline_moved:{rem_sha[:8]}"

    # Full per-file SHA-256 verification against manifest files[]
    manifest_files = {str(x["path"]): (str(x["sha256"]).upper(), int(x["bytes"])) for x in (m.get("files") or [])}
    ls_out = _git(repo, ["ls-tree", "-r", "-z", target_commit]).stdout
    tree_paths: dict[str, str] = {}
    for entry in ls_out.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, fpath = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            tree_paths[fpath] = parts[2]
    if set(tree_paths.keys()) != set(manifest_files.keys()):
        return False, "desensitized_file_set_mismatch"
    for fpath, blob_sha in tree_paths.items():
        cat = _git_bytes(repo, ["cat-file", "blob", blob_sha])
        if cat.returncode != 0:
            return False, f"blob_read_error:{fpath}"
        exp_sha, exp_bytes = manifest_files[fpath]
        got_sha = hashlib.sha256(cat.stdout).hexdigest().upper()
        if len(cat.stdout) != exp_bytes or got_sha != exp_sha:
            return False, f"desensitized_file_hash_mismatch:{fpath}"

    # Check if source main moved ahead of reviewed source_main_sha
    cur_src = _git(repo, ["rev-parse", f"refs/heads/{src_branch}"]).stdout.strip()
    if cur_src and src_sha and cur_src != src_sha:
        return False, "source_main_ahead_needs_review"

    return True, "ok"


def sync_repos(cfg: dict[str, object], dry_run: bool = False) -> dict[str, object]:
    gs = cfg.get("git_sync") or {}
    if not gs.get("enabled", True):  # type: ignore[union-attr]
        return {"ok": True, "skipped": True, "anomalies": [], "repos": []}

    prefixes = [str(p).lower() for p in (gs.get("allowlist_url_prefixes") or [])]  # type: ignore[union-attr]
    repos_cfg = gs.get("repos") or []  # type: ignore[union-attr]

    results = []
    anomalies = []
    for item in repos_cfg:
        name = str(item.get("name") or "unnamed")
        repo = Path(str(item.get("path") or ""))
        expected_url = str(item.get("remote_url") or "")
        local_branch = str(item.get("local_branch") or "main")
        remote_branch = str(item.get("remote_branch") or "main")
        desens_manifest = str(item.get("desensitized_manifest") or "").strip()

        rec: dict[str, object] = {"name": name, "local_branch": local_branch, "remote_branch": remote_branch}
        if prefixes and not any(expected_url.lower().startswith(p) for p in prefixes):
            rec["status"] = "blocked_url_not_allowlisted"
            anomalies.append(f"{name}:url_not_allowlisted")
            results.append(rec)
            continue

        if not (repo / ".git").exists():
            rec["status"] = "missing_git"
            results.append(rec)
            continue

        dirty_cnt = len([ln for ln in _git(repo, ["status", "--porcelain"]).stdout.splitlines() if ln.strip()])
        rec["dirty_files"] = dirty_cnt

        if _git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{local_branch}"]).returncode != 0:
            rec["status"] = f"missing_local_branch:{local_branch}"
            results.append(rec)
            continue

        rem = _find_remote(repo, expected_url)
        if not rem:
            rec["status"] = "remote_not_bound"
            results.append(rec)
            continue
        rec["remote"] = rem

        if _git(repo, ["fetch", rem, "--prune"], timeout=60).returncode != 0:
            rec["status"] = "fetch_failed"
            anomalies.append(f"{name}:fetch_failed")
            results.append(rec)
            continue

        if desens_manifest:
            ok_m, reason_m = _verify_desensitized_manifest(repo, Path(desens_manifest), rem, remote_branch)
            if not ok_m:
                rec["status"] = f"blocked_{reason_m}"
                anomalies.append(f"{name}:{reason_m}")
                results.append(rec)
                continue

        rem_ref = f"refs/remotes/{rem}/{remote_branch}"
        has_rem = _git(repo, ["show-ref", "--verify", "--quiet", rem_ref]).returncode == 0
        if has_rem:
            cnt = _git(repo, ["rev-list", "--left-right", "--count", f"refs/heads/{local_branch}...{rem}/{remote_branch}"]).stdout.strip().split()
            ahead = int(cnt[0]) if len(cnt) == 2 else 0
            behind = int(cnt[1]) if len(cnt) == 2 else 0
        else:
            ahead = int(_git(repo, ["rev-list", "--count", f"refs/heads/{local_branch}"]).stdout.strip() or "0")
            behind = 0
        rec["ahead"] = ahead
        rec["behind"] = behind

        if ahead == 0:
            rec["status"] = "up_to_date"
            results.append(rec)
            continue

        if behind > 0:
            rec["status"] = "diverged_manual_required"
            anomalies.append(f"{name}:diverged({ahead}/{behind})")
            results.append(rec)
            continue

        diff_range = f"{rem}/{remote_branch}..refs/heads/{local_branch}" if has_rem else f"refs/heads/{local_branch}"
        diff_out = _git(repo, ["log", "-p", "--no-color", diff_range], timeout=60).stdout
        if SECRET_PAT.search(diff_out):
            rec["status"] = "blocked_secret_detected"
            anomalies.append(f"{name}:secret_detected_in_commits")
            results.append(rec)
            continue

        if dry_run:
            rec["status"] = "dry_run_would_push"
            results.append(rec)
            continue

        push = _git(repo, ["push", rem, f"refs/heads/{local_branch}:refs/heads/{remote_branch}"], timeout=90)
        if push.returncode == 0:
            rec["status"] = "pushed_ok"
        else:
            rec["status"] = "push_failed"
            anomalies.append(f"{name}:push_failed")
        results.append(rec)

    return {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "dry_run": bool(dry_run),
        "ok": len(anomalies) == 0,
        "anomalies": anomalies,
        "repos": results,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Safe committed-only Git private backup syncer")
    ap.add_argument("--config", required=True, help="Path to backup.config.json")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    state_dir = Path(str(cfg.get("state_dir") or "./.backup-state"))
    payload = sync_repos(cfg, dry_run=args.dry_run)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "git-backup-last.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
