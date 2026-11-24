"""Tests for Drive API wrapper (mocked, no real Google API calls)."""

from __future__ import annotations

import ssl
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from googleapiclient.errors import HttpError  # type: ignore[import-untyped]

from drive_backup.drive_api import (
    DriveAPI,
    RateLimiter,
    _escape_drive_query_value,
    _is_retryable_transient_error,
)


def _http_error(status: int) -> HttpError:
    response = MagicMock(status=status, reason="test error")
    return HttpError(response, b"{}")


def _html_error(status: int) -> HttpError:
    response = MagicMock(status=status, reason="Bad Request")
    return HttpError(
        response, b"<html><title>Error 400 (Bad Request)!!1</title></html>"
    )


class TestRateLimiter:
    def test_first_call_does_not_wait(self) -> None:
        limiter = RateLimiter(writes_per_second=10.0)
        start = time.monotonic()
        limiter.wait()
        elapsed = time.monotonic() - start
        assert elapsed < 0.1

    def test_respects_rate_limit(self) -> None:
        limiter = RateLimiter(writes_per_second=100.0)
        limiter.wait()
        start = time.monotonic()
        limiter.wait()
        elapsed = time.monotonic() - start
        # Should wait ~0.01s (1/100)
        assert elapsed >= 0.005

    def test_rejects_invalid_rate(self) -> None:
        with pytest.raises(ValueError, match="writes_per_second"):
            RateLimiter(writes_per_second=-1)
        with pytest.raises(ValueError, match="writes_per_second"):
            RateLimiter(writes_per_second=float("inf"))
        # 0 is valid (unlimited)
        limiter = RateLimiter(writes_per_second=0)
        assert limiter._interval == 0


class TestDriveAPI:
    def test_service_raises_before_auth(self) -> None:
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        with pytest.raises(RuntimeError, match="authenticate"):
            _ = api.service

    def test_folder_cache(self) -> None:
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")

        # Mock the service
        mock_service = MagicMock()
        mock_service.files().list().execute.return_value = {
            "files": [{"id": "folder_123", "name": "test"}]
        }
        api._service = mock_service

        # First call should query API
        result1 = api.get_or_create_folder("test", "parent_id")
        assert result1 == "folder_123"

        # Second call should use cache (reset mock to verify)
        mock_service.reset_mock()
        result2 = api.get_or_create_folder("test", "parent_id")
        assert result2 == "folder_123"
        mock_service.files().list.assert_not_called()

    def test_subfolder_of_created_folder_is_created_without_lookup(self) -> None:
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        mock_service = MagicMock()
        files = mock_service.files.return_value
        files.list.return_value.execute.return_value = {"files": []}
        files.create.return_value.execute.side_effect = [{"id": "a"}, {"id": "b"}]
        api._service = mock_service

        assert api.ensure_folder_path(["new", "child"], "root") == "b"

        # Only the folder under the pre-existing root needed a lookup.
        assert files.list.call_count == 1
        assert api.created_folder("a") and api.created_folder("b")
        assert not api.created_folder("root")

    def test_folder_lookup_retries_and_caches_success(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=2,
        )
        mock_service = MagicMock()
        execute = mock_service.files.return_value.list.return_value.execute
        execute.side_effect = [
            _http_error(503),
            {"files": [{"id": "folder_123", "name": "test"}]},
        ]
        api._service = mock_service
        api._rate_limiter = MagicMock()
        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        assert api.get_or_create_folder("test", "parent_id") == "folder_123"
        assert execute.call_count == 2
        assert api._folder_cache[("test", "parent_id")] == "folder_123"
        api._rate_limiter.wait.assert_not_called()

        execute.reset_mock()
        assert api.get_or_create_folder("test", "parent_id") == "folder_123"
        execute.assert_not_called()

    def test_folder_lookup_does_not_retry_non_retryable_error(self) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=2,
        )
        mock_service = MagicMock()
        execute = mock_service.files.return_value.list.return_value.execute
        execute.side_effect = _http_error(404)
        api._service = mock_service

        with pytest.raises(HttpError):
            api.get_or_create_folder("test", "parent_id")

        execute.assert_called_once()
        assert ("test", "parent_id") not in api._folder_cache

    def test_folder_lookup_retries_html_400_then_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=2,
        )
        mock_service = MagicMock()
        execute = mock_service.files.return_value.list.return_value.execute
        execute.side_effect = [
            _html_error(400),
            {"files": [{"id": "folder_123", "name": "test"}]},
        ]
        api._service = mock_service
        api._rate_limiter = MagicMock()
        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        assert api.get_or_create_folder("test", "parent_id") == "folder_123"
        assert execute.call_count == 2

    def test_folder_lookup_does_not_retry_json_400(self) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=2,
        )
        mock_service = MagicMock()
        execute = mock_service.files.return_value.list.return_value.execute
        execute.side_effect = _http_error(400)
        api._service = mock_service

        with pytest.raises(HttpError):
            api.get_or_create_folder("test", "parent_id")

        execute.assert_called_once()

    def test_retry_loop_retries_ssl_read_timeout_then_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=3,
        )
        mock_service = MagicMock()
        execute = mock_service.files.return_value.list.return_value.execute
        execute.side_effect = [
            TimeoutError("The read operation timed out"),
            {"files": [{"id": "folder_123", "name": "test"}]},
        ]
        api._service = mock_service
        api._rate_limiter = MagicMock()
        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        assert api.get_or_create_folder("test", "parent_id") == "folder_123"
        assert execute.call_count == 2

    def test_retry_loop_does_not_retry_file_not_found(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=3,
        )
        calls = 0

        def fail_missing() -> None:
            nonlocal calls
            calls += 1
            raise FileNotFoundError("vanished mid-backup")

        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        with pytest.raises(FileNotFoundError):
            api._execute_with_retry(fail_missing)

        assert calls == 1

    def test_retry_loop_exhausts_transient_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=2,
        )
        calls = 0

        def always_timeout() -> None:
            nonlocal calls
            calls += 1
            raise TimeoutError("The read operation timed out")

        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        with pytest.raises(TimeoutError):
            api._execute_with_retry(always_timeout)

        assert calls == 2

    def test_upload_reconciles_stalled_create_as_update(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: object
    ) -> None:
        from pathlib import Path as _Path

        local = _Path(str(tmp_path)) / "data.parquet"
        local.write_bytes(b"parquet-bytes")
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        api._execute_with_retry = MagicMock(  # type: ignore[method-assign]
            side_effect=TimeoutError("The read operation timed out")
        )
        api.find_file_by_name_and_parent = MagicMock(  # type: ignore[method-assign]
            return_value={"id": "drive_1", "name": "data.parquet"}
        )
        updated = {"id": "drive_1", "name": "data.parquet"}
        api.update_file = MagicMock(return_value=updated)  # type: ignore[method-assign]
        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        assert api.upload_file(str(local), "parent_1") == updated
        api.find_file_by_name_and_parent.assert_called_once_with(
            "data.parquet", "parent_1"
        )
        api.update_file.assert_called_once()

    def test_upload_reraises_stall_when_drive_has_no_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: object
    ) -> None:
        from pathlib import Path as _Path

        local = _Path(str(tmp_path)) / "data.parquet"
        local.write_bytes(b"parquet-bytes")
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        api._execute_with_retry = MagicMock(  # type: ignore[method-assign]
            side_effect=TimeoutError("The read operation timed out")
        )
        api.find_file_by_name_and_parent = MagicMock(  # type: ignore[method-assign]
            return_value=None
        )
        api.update_file = MagicMock()  # type: ignore[method-assign]
        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        with pytest.raises(TimeoutError):
            api.upload_file(str(local), "parent_1")
        api.update_file.assert_not_called()

    def test_transient_error_classifier(self) -> None:
        assert _is_retryable_transient_error(TimeoutError("stall"))
        assert _is_retryable_transient_error(ConnectionError("reset"))
        assert _is_retryable_transient_error(
            ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
        )
        assert not _is_retryable_transient_error(
            ssl.SSLCertVerificationError(1, "certificate verify failed")
        )
        assert not _is_retryable_transient_error(FileNotFoundError("gone"))
        assert not _is_retryable_transient_error(ValueError("config"))

    def test_retry_loop_retries_ssl_eof_then_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=3,
        )
        calls = 0

        def eof_once() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
            return "ok"

        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        assert api._execute_with_retry(eof_once) == "ok"
        assert calls == 2

    def test_folder_create_throttles_every_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = DriveAPI(
            credentials_path="creds.json",
            token_path="token.json",
            max_retries=2,
        )
        mock_service = MagicMock()
        mock_service.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }
        create_execute = mock_service.files.return_value.create.return_value.execute
        create_execute.side_effect = [_http_error(503), {"id": "new_folder"}]
        api._service = mock_service
        api._rate_limiter = MagicMock()
        monkeypatch.setattr("drive_backup.drive_api.time.sleep", MagicMock())

        assert api.get_or_create_folder("test") == "new_folder"
        assert create_execute.call_count == 2
        assert api._rate_limiter.wait.call_count == 2
        assert api._folder_cache[("test", None)] == "new_folder"

    def test_ensure_folder_path(self) -> None:
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")

        call_count = 0

        def mock_get_or_create(name: str, parent_id: str | None = None) -> str:
            nonlocal call_count
            call_count += 1
            return f"folder_{call_count}"

        api.get_or_create_folder = mock_get_or_create  # type: ignore[method-assign]
        result = api.ensure_folder_path(["a", "b", "c"], "root")
        assert result == "folder_3"
        assert call_count == 3

    def test_find_file_by_name_and_parent_returns_first_match(self) -> None:
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        mock_service = MagicMock()
        expected = {
            "id": "file_123",
            "name": "file.txt",
            "md5Checksum": "abc",
            "size": "5",
        }
        mock_service.files.return_value.list.return_value.execute.return_value = {
            "files": [expected]
        }
        api._service = mock_service

        result = api.find_file_by_name_and_parent("file.txt", "parent_id")

        assert result == expected
        mock_service.files().list.assert_called_once_with(
            q=(
                "name='file.txt' and trashed=false and 'parent_id' in parents "
                "and mimeType!='application/vnd.google-apps.folder'"
            ),
            spaces="drive",
            fields="files(id, name, md5Checksum, size)",
        )

    def test_find_file_by_name_and_parent_returns_none_when_absent(self) -> None:
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        mock_service = MagicMock()
        mock_service.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }
        api._service = mock_service
        api._rate_limiter = MagicMock()

        result = api.find_file_by_name_and_parent("missing.txt", "parent_id")

        assert result is None
        mock_service.files().create.assert_not_called()
        mock_service.files().update.assert_not_called()
        api._rate_limiter.wait.assert_not_called()

    def test_find_file_by_name_and_parent_escapes_query_name(self) -> None:
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        mock_service = MagicMock()
        mock_service.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }
        api._service = mock_service
        name = "a\\b's.txt"

        result = api.find_file_by_name_and_parent(name, "parent_id")

        assert result is None
        safe_name = _escape_drive_query_value(name)
        mock_service.files().list.assert_called_once_with(
            q=(
                f"name='{safe_name}' and trashed=false and 'parent_id' in parents "
                "and mimeType!='application/vnd.google-apps.folder'"
            ),
            spaces="drive",
            fields="files(id, name, md5Checksum, size)",
        )

    def test_authenticate_missing_credentials(self) -> None:
        api = DriveAPI(
            credentials_path="/nonexistent/creds.json",
            token_path="/nonexistent/token.json",
        )
        with pytest.raises(FileNotFoundError, match="Credentials file not found"):
            api.authenticate()

    def test_trash_file_moves_file_to_trash(self) -> None:
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        mock_service = MagicMock()
        api._service = mock_service
        api._rate_limiter = MagicMock()
        expected = {"id": "file_123", "name": "stale.txt", "trashed": True}
        mock_service.files.return_value.update.return_value.execute.return_value = (
            expected
        )

        result = api.trash_file("file_123")

        assert result == expected
        mock_service.files().update.assert_called_once_with(
            fileId="file_123", body={"trashed": True}, fields="id, name, trashed"
        )
        api._rate_limiter.wait.assert_called_once()

    def test_resumable_upload_retries_stalled_chunks(self) -> None:
        api = DriveAPI(
            credentials_path="creds.json", token_path="token.json", max_retries=3
        )
        request = MagicMock()
        progress = MagicMock()
        request.next_chunk.side_effect = [(progress, None), (None, {"id": "f"})]

        assert api._resumable_execute(request) == {"id": "f"}

        # Every chunk resumes with the configured retry budget instead of
        # restarting the upload.
        assert [
            call.kwargs["num_retries"] for call in request.next_chunk.call_args_list
        ] == [3, 3]

    def test_download_file_writes_media_bytes_not_metadata(
        self, tmp_path: Path
    ) -> None:
        from googleapiclient.discovery import build  # type: ignore[import-untyped]
        from googleapiclient.http import (  # type: ignore[import-untyped]
            HttpMockSequence,
        )

        content = b"\x00real file bytes\xff"
        http = HttpMockSequence(
            [({"status": "200", "content-length": str(len(content))}, content)]
        )
        api = DriveAPI(credentials_path="creds.json", token_path="token.json")
        api._service = build("drive", "v3", http=http, static_discovery=True)
        target = tmp_path / "out.bin"

        api.download_file("file_123", str(target))

        assert target.read_bytes() == content
        assert "alt=media" in http.request_sequence[0][0]
