"""Restore backed-up files from a Drive manifest snapshot."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from drive_backup.config import Config
from drive_backup.dedup import Manifest

if TYPE_CHECKING:
    from drive_backup.drive_api import DriveAPI

logger = logging.getLogger(__name__)

_RESTORE_ERROR_UNSAFE_PATH = "unsafe path"
_RESTORE_ERROR_MISSING_FILE_ID = "missing Drive file ID"
_GIT_INVENTORY = "git_repos.json"


def _is_safe_relative_path(relative_path: str) -> bool:
    """Reject manifest keys that would land outside the output directory."""
    return not (
        os.path.isabs(relative_path)
        # Windows drive-relative keys ("C:evil") are not absolute but still
        # escape the output directory.
        or os.path.splitdrive(relative_path)[0]
        or ".." in Path(relative_path).parts
    )


def _run_git(args: list[str], cwd: Path | None = None) -> str | None:
    """Run git; return None on success, else its error output."""
    result = subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode == 0:
        return None
    return result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"


def _clone_or_init_git_repo(target: Path, remote_url: str) -> tuple[bool, str | None]:
    """Populate target/.git from remote_url, keeping restored files.

    Returns (ok, error).
    """
    git = shutil.which("git")
    if git is None:
        return False, "git executable not found"
    if (target / ".git").exists():
        return True, None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not (target.is_dir() and any(target.iterdir())):
            error = _run_git([git, "clone", remote_url, str(target)])
            return error is None, error and f"git clone failed: {error}"
        # Restored files but no .git: clone the history alone, move it in,
        # and reset the index to the checked-out branch. The working tree is
        # untouched, so restored edits show up as local changes.
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            clone_dir = Path(tmp) / "repo"
            error = _run_git(
                [git, "clone", "--no-checkout", remote_url, str(clone_dir)]
            )
            if error is not None:
                return False, f"git clone failed: {error}"
            shutil.move(str(clone_dir / ".git"), str(target / ".git"))
        error = _run_git([git, "reset", "--quiet"], cwd=target)
        if error is not None:
            return False, f"git reset failed: {error}"
        return True, None
    except subprocess.TimeoutExpired:
        return False, "git operation timed out"
    except OSError as e:
        return False, str(e)


def _download(drive: DriveAPI, file_id: str, target: Path, key: bytes | None) -> None:
    """Download a Drive file to target atomically, decrypting it if key is set."""
    target.parent.mkdir(parents=True, exist_ok=True)
    part_path = f"{target}.part"
    try:
        drive.download_file(file_id, part_path)
        if key is None:
            os.replace(part_path, target)
        else:
            from drive_backup import crypto

            # Writes the plaintext atomically and owner-only.
            crypto.decrypt_file(part_path, str(target), key)
    finally:
        try:
            os.unlink(part_path)
        except OSError:
            pass


def _load_git_inventory(
    drive: DriveAPI, root_id: str, config: Config
) -> tuple[list[dict[str, Any]], str] | None:
    """Return (repos, source) from _machine_state/git_repos.json, else None.

    Prefers the Drive copy; falls back to the local backup root.
    """
    envelope: Any = None
    source = ""
    try:
        folder_id = drive.find_folder("_machine_state", root_id)
        found = (
            drive.find_file_by_name_and_parent(_GIT_INVENTORY, folder_id)
            if folder_id
            else None
        )
        if found is not None:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, _GIT_INVENTORY)
                drive.download_file(found["id"], path)
                with open(path, encoding="utf-8") as f:
                    envelope = json.load(f)
            source = f"drive:_machine_state/{_GIT_INVENTORY}"
    except Exception as e:  # noqa: BLE001
        # Intentionally broad: best effort; falls back to the local inventory.
        logger.warning("Failed to load git_repos inventory from Drive: %s", e)
    if envelope is None:
        local_path = Path(config.backup_root) / "_machine_state" / _GIT_INVENTORY
        if local_path.is_file():
            try:
                envelope = json.loads(local_path.read_text(encoding="utf-8"))
                source = f"local:{local_path}"
            except (OSError, ValueError) as e:
                logger.warning(
                    "Failed to load local git_repos inventory %s: %s", local_path, e
                )
    if envelope is None:
        return None
    # Collector envelope: {schema_version, collector, collected_at, data}
    data = envelope.get("data", envelope) if isinstance(envelope, dict) else envelope
    if isinstance(data, dict):
        data = data.get("repos", [])
    repos = (
        [repo for repo in data if isinstance(repo, dict)]
        if isinstance(data, list)
        else []
    )
    return repos, source


def _restore_git_repos(
    drive: DriveAPI, root_id: str, config: Config, output_dir: str, dry_run: bool
) -> dict[str, Any]:
    """Re-create .git for restored GitHub repos (.git is never on Drive)."""
    counts = {
        "git_repos_found": 0,
        "git_cloned": 0,
        "git_skipped_existing": 0,
        "git_skipped_no_remote": 0,
        "git_failed": 0,
    }
    git_errors: list[dict[str, str]] = []
    inventory = _load_git_inventory(drive, root_id, config)
    if inventory is None:
        msg = (
            "git_repos inventory not found (no _machine_state/git_repos.json "
            "on Drive or locally)"
        )
        logger.warning(msg)
        git_errors.append({"relative_path": f"<{_GIT_INVENTORY}>", "error": msg})
        return {**counts, "git_errors": git_errors}

    repos, source = inventory
    logger.info("Git repos inventory from %s: %d repos", source, len(repos))
    counts["git_repos_found"] = len(repos)
    for repo in repos:
        rel = str(repo.get("relative_path", "")).strip()
        remote_url = str(repo.get("remote_url", "")).strip()
        if not rel or not _is_safe_relative_path(rel):
            counts["git_failed"] += 1
            git_errors.append(
                {
                    "relative_path": rel or "<unknown>",
                    "error": "unsafe path in git_repos inventory",
                }
            )
            continue
        if not repo.get("has_github") or "github.com" not in remote_url.lower():
            counts["git_skipped_no_remote"] += 1
            logger.info(
                "Skipping %s: no GitHub remote (%s)", rel, remote_url or "no remote"
            )
            continue
        target = Path(output_dir) / rel
        if (target / ".git").exists():
            counts["git_skipped_existing"] += 1
            continue
        if dry_run:
            counts["git_cloned"] += 1
            logger.info("[dry-run] Would clone %s -> %s", remote_url, target)
            continue
        ok, err = _clone_or_init_git_repo(target, remote_url)
        if ok:
            counts["git_cloned"] += 1
            logger.info("Cloned %s -> %s", remote_url, target)
        else:
            counts["git_failed"] += 1
            git_errors.append({"relative_path": rel, "error": err or "clone failed"})
            logger.warning("Clone failed for %s (%s): %s", rel, remote_url, err)
    logger.info(
        "Git clone phase: %d found, %d cloned, %d existing, %d no-remote skipped, "
        "%d failed",
        *counts.values(),
    )
    return {**counts, "git_errors": git_errors}


def restore_backup(
    config: Config,
    output_dir: str,
    dry_run: bool = False,
    force: bool = False,
    decrypt: bool = True,
    decrypt_key_path: str | None = None,
    with_github_clone: bool = False,
) -> dict[str, Any]:
    """Download non-pruned files from the Drive manifest snapshot.

    Returns a result dict with counts and per-file errors. The snapshot on
    Drive is the source of truth; the local manifest is never used. Nothing
    on Drive is created or modified.
    """
    from drive_backup.drive_api import DriveAPI

    drive = DriveAPI(
        credentials_path=config.credentials_path,
        token_path=config.token_path,
        writes_per_second=config.writes_per_second,
        max_retries=config.max_retries,
    )
    drive.authenticate()

    # Mirror the engine's layout: parent folder -> profile folder -> _meta
    parent_id = drive.find_folder(config.drive_parent_folder_name)
    root_id = parent_id and drive.find_folder(config.profile_name, parent_id)
    meta_id = root_id and drive.find_folder("_meta", root_id)
    found = (
        drive.find_file_by_name_and_parent("manifest.json", meta_id)
        if meta_id
        else None
    )
    if not root_id or found is None:
        raise RuntimeError("No manifest snapshot found on Drive; nothing to restore")

    with tempfile.TemporaryDirectory() as tmp:
        snapshot_path = os.path.join(tmp, "manifest.json")
        drive.download_file(found["id"], snapshot_path)
        manifest = Manifest.load(snapshot_path)

    files_restored = 0
    files_skipped_pruned = 0
    files_skipped_existing = 0
    files_failed = 0
    bytes_restored = 0
    pruned_files: list[str] = []
    errors: list[dict[str, str]] = []

    decrypt_key: bytes | None = None
    if decrypt and any(entry.encrypted for entry in manifest.entries.values()):
        from drive_backup import crypto

        key_path = os.path.expanduser(decrypt_key_path or config.secrets_key_path)
        try:
            decrypt_key = crypto.load_key(key_path)
        except (OSError, ValueError) as e:
            logger.warning(
                "Cannot load secrets key at %s (%s); encrypted files will be "
                "restored as .enc",
                key_path,
                e,
            )
            errors.append(
                {
                    "relative_path": "<secrets-key>",
                    "error": (
                        "missing secrets key"
                        if isinstance(e, FileNotFoundError)
                        else f"missing secrets key: {e}"
                    ),
                }
            )

    for relative_path, entry in sorted(manifest.entries.items()):
        if entry.pruned:
            files_skipped_pruned += 1
            pruned_files.append(relative_path)
            continue
        if not _is_safe_relative_path(relative_path):
            files_failed += 1
            errors.append(
                {"relative_path": relative_path, "error": _RESTORE_ERROR_UNSAFE_PATH}
            )
            continue
        if not entry.drive_file_id:
            files_failed += 1
            errors.append(
                {
                    "relative_path": relative_path,
                    "error": _RESTORE_ERROR_MISSING_FILE_ID,
                }
            )
            continue

        file_key = decrypt_key if entry.encrypted else None
        target = Path(output_dir) / relative_path
        if entry.encrypted and file_key is None and target.suffix != ".enc":
            # Not decrypting: keep the ciphertext under its Drive name.
            target = target.with_name(f"{target.name}.enc")

        if target.exists() and not force:
            files_skipped_existing += 1
            continue
        if not dry_run:
            try:
                _download(drive, entry.drive_file_id, target, file_key)
            except Exception as e:  # noqa: BLE001
                # Intentionally broad: one file's failure must not abort the restore.
                files_failed += 1
                errors.append({"relative_path": relative_path, "error": str(e)})
                continue
        files_restored += 1
        bytes_restored += entry.size

    git_result: dict[str, Any] = {
        "git_repos_found": 0,
        "git_cloned": 0,
        "git_skipped_existing": 0,
        "git_skipped_no_remote": 0,
        "git_failed": 0,
        "git_errors": [],
    }
    if with_github_clone:
        git_result = _restore_git_repos(drive, root_id, config, output_dir, dry_run)

    logger.info(
        "Restore finished: %d restored, %d pruned skipped, %d existing skipped, "
        "%d failed",
        files_restored,
        files_skipped_pruned,
        files_skipped_existing,
        files_failed,
    )

    return {
        "profile_name": config.profile_name,
        "output_dir": output_dir,
        "files_total": len(manifest.entries),
        "files_restored": files_restored,
        "files_skipped_pruned": files_skipped_pruned,
        "files_skipped_existing": files_skipped_existing,
        "files_failed": files_failed,
        "bytes_restored": bytes_restored,
        "pruned_files": pruned_files,
        "errors": errors,
        **git_result,
    }
