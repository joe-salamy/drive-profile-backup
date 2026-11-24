"""Encryption helpers for secret files (AES-256-GCM)."""

from __future__ import annotations

import base64
import binascii
import os
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32
NONCE_BYTES = 12
FILE_VERSION = b"\x01"


def generate_key() -> bytes:
    """Generate a fresh 256-bit key."""
    return AESGCM.generate_key(bit_length=256)


def _decode_stored_key(data: bytes) -> bytes | None:
    """Interpret stored key bytes as raw, hex, or base64; None if none fits."""
    # A 32-byte file is the raw key we write; no hex (64 chars) or base64
    # (43-44 chars) encoding of a 32-byte key has that length.
    if len(data) == KEY_BYTES:
        return data
    try:
        text = "".join(data.decode("utf-8").split())
    except UnicodeDecodeError:
        return None
    if len(text) == 2 * KEY_BYTES:
        try:
            return bytes.fromhex(text)
        except ValueError:
            pass
    try:
        decoded = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
    except binascii.Error:
        return None
    return decoded if len(decoded) == KEY_BYTES else None


def load_key(key_path: str) -> bytes:
    """Load an existing key from disk (raw 32 bytes, hex, or base64).

    Raises FileNotFoundError if missing, ValueError if invalid.
    """
    expanded = os.path.expanduser(key_path)
    key = _decode_stored_key(Path(expanded).read_bytes())
    if key is None:
        raise ValueError(
            f"Invalid secrets key at {expanded}: expected 32-byte key "
            "(raw, hex, or base64)"
        )
    return key


def _atomic_write_private(path: str | Path, data: bytes) -> None:
    """Write data atomically; mkstemp creates the file 0o600 on POSIX."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def load_or_generate_key(key_path: str) -> tuple[bytes, bool]:
    """Load the key if present, else generate and persist one.

    Returns (key, was_generated). A new key file is written owner-only.
    """
    expanded = os.path.expanduser(key_path)
    if os.path.exists(expanded):
        try:
            return load_key(expanded), False
        except OSError as e:
            raise OSError(f"Could not read secrets key at {expanded}: {e}") from e
    key = generate_key()
    _atomic_write_private(expanded, key)
    return key, True


def format_key_display(key: bytes, key_path: str | None = None) -> dict[str, str]:
    """Return display helpers for a key."""
    expanded = os.path.expanduser(key_path) if key_path else ""
    return {
        "hex": key.hex(),
        "base64": base64.b64encode(key).decode("ascii"),
        "path": expanded,
    }


def encrypt_file(plaintext_path: str, ciphertext_path: str, key: bytes) -> None:
    """Encrypt a file with AES-GCM, writing FILE_VERSION + nonce + ciphertext."""
    if len(key) != KEY_BYTES:
        raise ValueError("Invalid key length for encryption")
    plaintext = Path(plaintext_path).read_bytes()
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, None)
    _atomic_write_private(ciphertext_path, FILE_VERSION + nonce + ciphertext)


def decrypt_file(ciphertext_path: str, plaintext_path: str, key: bytes) -> None:
    """Decrypt a file written by encrypt_file; the plaintext is written owner-only."""
    if len(key) != KEY_BYTES:
        raise ValueError("Invalid key length for decryption")
    data = Path(ciphertext_path).read_bytes()
    if len(data) < 1 + NONCE_BYTES + 16:  # version + nonce + tag
        raise ValueError("Decryption failed — file too short or corrupted")
    if data[0:1] != FILE_VERSION:
        raise ValueError("Decryption failed — wrong key or corrupted file")
    nonce = data[1 : 1 + NONCE_BYTES]
    try:
        plaintext = AESGCM(key).decrypt(nonce, data[1 + NONCE_BYTES :], None)
    except InvalidTag as e:
        raise ValueError("Decryption failed — wrong key or corrupted file") from e
    _atomic_write_private(plaintext_path, plaintext)
