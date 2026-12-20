---
name: ai-dev-backup
description: Set up, run, verify, and audit space-saving, instant-rollback backups (Restic deduplicated encrypted cold backup to local/USB/second-PC/NAS, GFS 7d/4w/12m retention pruning, secret-scanned fast-forward Git private-repo sync, and cold-verified 30-day archive cleanup).
---

# ai-dev-backup Skill

Use this skill whenever the user wants to configure, run, verify, or audit low-space, rollback-safe backups for source code, databases, project archives, documents, or personal media.

## Core Principles

1. **Separate code from large data**:
   - Source code uses Git incremental fast-forward pushes to private remotes (NEVER copy whole repo folders with `node_modules` / build caches).
   - Database dumps and periodic exports use **GFS retention** (`7 daily / 4 weekly / 12 monthly`, capped at ~22 copies forever).
   - Irreplaceable documents, archives, and photos use **Restic** encrypted block-level deduplication (`--compression auto`) + `forget --prune` + cryptographic `check`.
2. **Multi-destination support**:
   - Local secondary disk or external USB drive (`local_or_usb`, e.g., `E:/Backups/restic-repo` or `/Volumes/Backup/restic-repo`).
   - Home second PC or NAS (`lan_or_nas`, via SMB share, `sftp:user@host:/path`, or `rest:https://host:8000/`).
   - GitHub private repositories (committed-only fast-forward sync).
3. **Hard safety guardrails (NEVER violate)**:
   - NEVER embed passwords or tokens in `backup.config.json`, scripts, logs, or chat replies. Always use a restricted-permission `password_file` or environment variable.
   - NEVER run `git add`, `git commit`, or `git push --force` automatically. If a repo is dirty or diverged, report it and stop.
   - NEVER push raw history of a repo marked `desensitized_branch` — only fast-forward the reviewed export branch after verifying its external JSON manifest SHA and tree SHA.
   - NEVER delete any local archive/backup before a fresh (`<= 48h`), integrity-checked (`check_ok: true`) cold backup receipt proves the exact entry is present in the Restic repository.
   - NEVER follow symlinks or directory junctions during backup scanning or archive pruning.

## Workflow

### 1. First-Time Setup
1. Check if `backup.config.json` already exists. If not, guide the user or run:
   ```bash
   python scripts/wizard.py
   ```
   (Or use `--non-interactive` with explicit flags when the user already gave their paths.)
2. Verify the Restic password file exists outside any Git repository with owner-only permissions.
3. Always run a dry-run preview first:
   ```bash
   python scripts/run_backup.py --config backup.config.json --dry-run
   ```

### 2. Routine Backup & Verification
Run the unified pipeline (or individual scripts):
```bash
python scripts/run_backup.py --config backup.config.json --verify-restore
```
- Use `--precheck-exit` when wiring into a zero-token scheduled task (exits `1` when completely healthy so no alert/LLM wake fires; exits `0` only on real anomalies).

### 3. Monthly Restore Drill (Mandatory Best Practice)
Once a month (e.g., on the 1st), pass `--verify-restore` to `scripts/restic_backup.py` so a sample file is dumped/restored from the latest snapshot and its SHA-256 is verified byte-for-byte against the source.

### 4. Reporting to the User
Always report in plain language:
- Destination status & deduplication savings (`raw` vs `restore` size).
- Git repos synced / skipped (dirty or diverged) / blocked (secret hit).
- Archive expiry audit result (what was auto-pruned with cold proof vs what remains read-only reminder).
- Any unverified items or required user actions.
