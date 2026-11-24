"""Walk the local filesystem and yield files with exclusion metadata."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from stat import S_ISREG

from drive_backup.config import Config
from drive_backup.utils import human_size

_WIN32 = sys.platform == "win32"
_MAX_PATH = 260

logger = logging.getLogger(__name__)


@dataclass
class FileEntry:
    """A single file discovered during scanning."""

    path: str
    relative_path: str
    size: int
    mtime: float
    is_skipped: bool = False
    skip_reason: str = ""
    encrypted: bool = False

    @property
    def extension(self) -> str:
        return Path(self.path).suffix.lower()

    @property
    def size_human(self) -> str:
        return human_size(self.size)


SECRETS_FILE_PATTERNS: list[str] = [
    ".env",
    "*.env",  # Named env files (courtlistener.env)
    ".env.local",
    ".env.*.local",
    "credentials.json",
    "token.json",
    "id_rsa",
    "id_rsa.pub",
    "id_ed25519",
    "id_ed25519.pub",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    ".boto",
    ".claude.json*",
    ".credentials.json",  # Claude Code OAuth tokens
    ".npmrc",  # npm registry auth tokens
    ".netrc",
    ".git-credentials",
    ".pypirc",
    "secrets.toml",  # App settings with passwords kept out of git (fella-fund)
]

SECRETS_DIR_NAMES: set[str] = {
    ".ssh",
    ".azure",
    ".gemini",
    ".android",
    ".aitk",
    ".cisco",
    "gh",  # GitHub CLI: hosts.yml holds the OAuth token
    ".gnupg",
}


def _matches_any(value: str, patterns: Iterable[str]) -> bool:
    """Check whether value matches any fnmatch pattern."""
    return any(fnmatch(value, pattern) for pattern in patterns)


def _is_in_secret_dir(rel_path: str) -> bool:
    """Check if any directory component of rel_path is a secrets dir."""
    return any(part in SECRETS_DIR_NAMES for part in rel_path.split("/")[:-1])


def _is_secrets_key_file(full_path: str, secrets_key_path: str) -> bool:
    """Check if full_path is the (already expanduser'd) encryption key file.

    Compares absolute normalized paths (handles Windows \\\\?\\ prefix and case).
    """
    normalized_full = full_path.removeprefix("\\\\?\\")
    try:
        return os.path.abspath(os.path.normcase(normalized_full)) == os.path.abspath(
            os.path.normcase(secrets_key_path)
        )
    except (OSError, ValueError):
        # If path comparison fails, fall through to normal handling
        return False


def _has_included_descendant(rel_dir: str, patterns: list[str]) -> bool:
    """Check if an included path may exist below a directory."""
    prefix = f"{rel_dir.rstrip('/')}/"
    return any(
        fnmatch(rel_dir, pattern) or pattern.startswith(prefix) for pattern in patterns
    )


def _literal_prefix(pattern: str) -> str:
    """Return the part of a wildcard pattern before its first wildcard."""
    for i, ch in enumerate(pattern):
        if ch in "*?[":
            return pattern[:i]
    return pattern


def _is_excluded_subtree(rel_dir: str, config: Config) -> bool:
    """Check if a path pattern excludes everything below a directory.

    fnmatch's "*" also matches "/", so a pattern ending in "*" that matches
    "rel_dir/" matches every path below it. The walk can then skip the whole
    tree, unless an include pattern might reach into it.
    """
    probe = f"{rel_dir}/"
    if not any(
        pattern.endswith("*") and fnmatch(probe, pattern)
        for pattern in config.exclude_path_patterns
    ):
        return False
    for pattern in config.include_path_patterns:
        literal = _literal_prefix(pattern)
        if literal.startswith(probe) or probe.startswith(literal):
            return False
    return True


def _relative_path(path: str, root: str) -> str:
    try:
        return os.path.relpath(path, root).replace("\\", "/")
    except ValueError:
        # Can happen with paths on different drives
        return path.replace("\\", "/")


def _is_excluded_dir(name: str, full_dir: str, root: str, config: Config) -> bool:
    """Check whether the walk should skip a directory entirely."""
    # Symlinks/junctions could loop; the local state directory (manifest,
    # token, reports, the encryption key) must never be backed up.
    if (
        config.exclude_symlinks and os.path.islink(full_dir)
    ) or name == ".drive-backup":
        return True
    # Secrets dirs are walked when encryption is enabled, even if an exclusion
    # covers them (e.g. .ssh in config.wsl.yaml).
    if config.encrypt_secrets and name in SECRETS_DIR_NAMES:
        return False
    rel_dir = _relative_path(full_dir, root)
    if _matches_any(name, config.exclude_dirs) and not _has_included_descendant(
        rel_dir, config.include_path_patterns
    ):
        return True
    # A path pattern covering the whole tree: skipping it keeps secrets inside
    # (test keys, CA bundles) from being encrypted and uploaded.
    return _is_excluded_subtree(rel_dir, config)


def _skip_reason(
    filename: str,
    rel_path: str,
    full_path: str,
    size: int,
    is_secret: bool,
    config: Config,
) -> str:
    """Return why a regular file is not backed up, or "" when it is."""
    # Never back up the encryption key file itself, wherever it lives.
    if _is_secrets_key_file(full_path, config.secrets_key_path):
        return "excluded_by_specific_file"
    # Secrets are encrypted instead of excluded by name or path.
    if not is_secret:
        if _matches_any(filename, config.exclude_files):
            return "excluded_by_pattern"
        if _matches_any(rel_path, config.exclude_path_patterns) and not _matches_any(
            rel_path, config.include_path_patterns
        ):
            return "excluded_by_path_pattern"
        if rel_path in config.exclude_specific_files:
            return "excluded_by_specific_file"
    if config.exclude_symlinks and os.path.islink(full_path):
        return "symlink"
    ext = Path(filename).suffix.lower()
    size_limit = config.get_size_limit_bytes(ext)
    if size_limit == 0:
        return f"type_excluded ({ext})"
    if size_limit is not None and size > size_limit:
        limit_mb = size_limit / (1024 * 1024)
        return f"exceeds_size_limit ({human_size(size)} > {limit_mb:.0f} MB)"
    return ""


def scan(config: Config) -> Iterator[FileEntry]:
    """Walk backup_root and yield every file, marking skipped ones with reasons.

    Yields FileEntry for every file encountered, including those that are
    skipped due to exclusion rules, size limits, or errors. This powers
    the detailed skip report.
    """
    root = config.backup_root
    if not os.path.isdir(root):
        logger.error("Backup root does not exist: %s", root)
        return

    excluded_dir_count = 0

    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        # Prune excluded directories in place (topdown=True).
        kept_dirs: list[str] = []
        for d in dirnames:
            full_dir = os.path.join(dirpath, d)
            if _is_excluded_dir(d, full_dir, root, config):
                excluded_dir_count += 1
                logger.debug("Skipping excluded dir: %s", full_dir)
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            rel_path = _relative_path(full_path, root)

            # On Windows, paths >= 260 chars need the \\?\ prefix for I/O.
            # Keep relative_path intact: it is the Drive path and manifest key.
            if _WIN32 and len(full_path) >= _MAX_PATH:
                full_path = "\\\\?\\" + full_path

            try:
                stat = os.stat(full_path)
            except OSError as e:
                if config.exclude_symlinks and os.path.islink(full_path):
                    # A dangling symlink (app lock files like SingletonLock)
                    # would be skipped anyway; not an error.
                    reason = "symlink"
                elif isinstance(e, FileNotFoundError):
                    # Deleted between listing and stat: gone, not a failure.
                    reason = "vanished"
                else:
                    reason = f"error: {e}"
                yield FileEntry(
                    path=full_path,
                    relative_path=rel_path,
                    size=0,
                    mtime=0,
                    is_skipped=True,
                    skip_reason=reason,
                )
                continue

            # Sockets, FIFOs and devices have no content to upload (and
            # opening a FIFO would block).
            if not S_ISREG(stat.st_mode):
                yield FileEntry(
                    path=full_path,
                    relative_path=rel_path,
                    size=0,
                    mtime=stat.st_mtime,
                    is_skipped=True,
                    skip_reason="not_regular_file",
                )
                continue

            is_secret = config.encrypt_secrets and (
                _matches_any(filename, SECRETS_FILE_PATTERNS)
                or _is_in_secret_dir(rel_path)
            )
            reason = _skip_reason(
                filename, rel_path, full_path, stat.st_size, is_secret, config
            )
            yield FileEntry(
                path=full_path,
                relative_path=rel_path,
                size=stat.st_size,
                mtime=stat.st_mtime,
                is_skipped=bool(reason),
                skip_reason=reason,
                encrypted=is_secret and not reason,
            )

    logger.info("Scan complete. Excluded %d directories.", excluded_dir_count)
