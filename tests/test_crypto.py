"""Tests for secrets key handling and file encryption."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from drive_backup import crypto


class TestLoadKey:
    def test_raw_key_ending_in_whitespace_byte_loads(self, tmp_path: Path) -> None:
        raw = b"A" * 31 + b"\n"
        key_path = tmp_path / "secrets.key"
        key_path.write_bytes(raw)

        assert crypto.load_key(str(key_path)) == raw

    @pytest.mark.parametrize(
        "encode",
        [
            lambda key: key.hex().encode() + b"\n",
            lambda key: base64.b64encode(key) + b"\r\n",
            lambda key: base64.b64encode(key).rstrip(b"="),
        ],
        ids=["hex", "base64", "base64-unpadded"],
    )
    def test_text_encodings_load(self, tmp_path: Path, encode: object) -> None:
        key = crypto.generate_key()
        key_path = tmp_path / "secrets.key"
        assert callable(encode)
        key_path.write_bytes(encode(key))

        assert crypto.load_key(str(key_path)) == key


class TestEncryptFile:
    def test_round_trip_and_wrong_key(self, tmp_path: Path) -> None:
        key, generated = crypto.load_or_generate_key(str(tmp_path / "secrets.key"))
        assert generated
        plaintext = tmp_path / "token.json"
        plaintext.write_bytes(b'{"token": "abc"}')
        ciphertext = tmp_path / "token.json.enc"

        crypto.encrypt_file(str(plaintext), str(ciphertext), key)
        crypto.decrypt_file(str(ciphertext), str(tmp_path / "out.json"), key)

        assert (tmp_path / "out.json").read_bytes() == b'{"token": "abc"}'
        with pytest.raises(ValueError, match="Decryption failed"):
            crypto.decrypt_file(
                str(ciphertext), str(tmp_path / "bad.json"), crypto.generate_key()
            )
        assert not (tmp_path / "bad.json").exists()
