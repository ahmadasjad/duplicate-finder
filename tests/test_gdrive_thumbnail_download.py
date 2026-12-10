"""Tests for GoogleService._download_file_media Content-Type and Session lifecycle."""

import importlib
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

gu = importlib.import_module("app.storage_providers.google_drive.google_utils")


class _CaseInsensitiveHeaders:
    """Minimal case-insensitive header mapping mimicking requests.Response.headers."""

    def __init__(self, data):
        self._data = {k.lower(): v for k, v in data.items()}

    def get(self, key, default=None):
        return self._data.get(key.lower(), default)


class _FakeCache:
    """In-memory stub for DriveCache details."""

    def get_cached_file_details(self, _file_id):
        return {"size": 100}

    def cache_file_details(self, _meta):
        pass


class _FakeDriveService:
    """Minimal stub for googleapiclient Drive service recording get_media calls."""

    def __init__(self, media_data):
        self.calls = []
        self._media_data = media_data

    def files(self):
        outer = self

        class _Files:
            def get_media(self, fileId):
                outer.calls.append(fileId)
                return type("_Req", (), {"execute": lambda _self: outer._media_data})()

        return _Files()


class TestGoogleDriveThumbnailDownload(unittest.TestCase):
    """Ensure unauthenticated thumbnails validate image/* Content-Type and close sessions cleanly."""

    def _build_service(self, media_data):
        gs = gu.GoogleService.__new__(gu.GoogleService)
        gs.drive_cache = _FakeCache()
        gs.service = _FakeDriveService(media_data)
        return gs

    def _session_cls(self, events, status_code, headers, body):
        class _FakeResp:
            def __init__(self):
                self.status_code = status_code
                self.headers = _CaseInsensitiveHeaders(headers)

            def iter_content(self, chunk_size=8192):
                if body:
                    yield body

            def __enter__(self):
                events.append("resp_enter")
                return self

            def __exit__(self, *args):
                events.append("resp_exit")

        class _FakeSession:
            def __enter__(self):
                events.append("session_enter")
                return self

            def __exit__(self, *args):
                events.append("session_exit")

            def get(self, url, timeout=15, stream=True):
                events.append(("get", url))
                return _FakeResp()

        return _FakeSession

    def test_html_thumbnail_response_falls_back_to_authenticated_service(self):
        events = []
        gs = self._build_service(b"AUTH_BYTES")
        session_cls = self._session_cls(
            events,
            status_code=200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            body=b"<html>Sign in</html>",
        )
        with patch.object(gu.requests, "Session", session_cls):
            result = gs._download_file_media("f1", is_thumbnail=True)

        self.assertEqual(result, b"AUTH_BYTES")
        self.assertEqual(gs.service.calls, ["f1"])
        self.assertEqual(events.count("session_exit"), 1)
        self.assertEqual(events.count("resp_exit"), 1)

    def test_valid_image_thumbnail_returns_bytes_without_service_call(self):
        events = []
        gs = self._build_service(b"AUTH_BYTES")
        session_cls = self._session_cls(
            events,
            status_code=200,
            headers={"Content-Type": "image/jpeg"},
            body=b"\xff\xd8\xffJPEG",
        )
        with patch.object(gu.requests, "Session", session_cls):
            result = gs._download_file_media("f2", is_thumbnail=True)

        self.assertEqual(result, b"\xff\xd8\xffJPEG")
        self.assertEqual(gs.service.calls, [])
        self.assertEqual(events.count("session_exit"), 1)
        self.assertEqual(events.count("resp_exit"), 1)

    def test_missing_content_type_falls_back_to_authenticated_service(self):
        events = []
        gs = self._build_service(b"AUTH_FALLBACK")
        session_cls = self._session_cls(events, status_code=200, headers={}, body=b"unknown")
        with patch.object(gu.requests, "Session", session_cls):
            result = gs._download_file_media("f3", is_thumbnail=True)

        self.assertEqual(result, b"AUTH_FALLBACK")
        self.assertEqual(gs.service.calls, ["f3"])

    def test_non_thumbnail_download_skips_requests_session(self):
        events = []
        gs = self._build_service(b"FULL_MEDIA")
        session_cls = self._session_cls(events, status_code=200, headers={}, body=b"")
        with patch.object(gu.requests, "Session", session_cls):
            result = gs._download_file_media("f4", is_thumbnail=False)

        self.assertEqual(result, b"FULL_MEDIA")
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
