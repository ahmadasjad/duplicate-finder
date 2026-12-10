"""Tests for switching/disconnecting Google Drive accounts."""

import contextlib
import importlib
import json
import os
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

cache_mod = importlib.import_module("app.storage_providers.google_drive.cache_manager")
google_utils_mod = importlib.import_module("app.storage_providers.google_drive.google_utils")
auth_mod = importlib.import_module("app.storage_providers.google_drive.authenticator")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")
mount_mod = importlib.import_module("app.storage_providers.google_drive.mount_manager")


class TestGoogleDriveAccountSwitch(unittest.TestCase):
    """Verify full account teardown, cache clearing, account picker prompt, and UI triggers."""

    def test_generate_auth_url_requests_select_account_and_consent(self):
        captured_prompts = []

        class _FakeFlow:
            def __init__(self):
                self.redirect_uri = None
                self.code_verifier = "ver-1"

            @classmethod
            def from_client_secrets_file(cls, *args, **kwargs):
                return cls()

            def authorization_url(self, **kwargs):
                captured_prompts.append(kwargs.get("prompt"))
                return "https://accounts.google.com/o/oauth2/auth?prompt=select_account+consent", "state"

        fake_st = types.SimpleNamespace(session_state=types.SimpleNamespace())
        with tempfile.TemporaryDirectory() as tmpdir:
            creds_path = os.path.join(tmpdir, "credentials.json")
            with open(creds_path, "w", encoding="utf-8") as f:
                json.dump({"installed": {"client_id": "cid", "client_secret": "csec"}}, f)

            with (
                patch.object(google_utils_mod, "st", fake_st),
                patch.object(google_utils_mod, "CREDENTIALS_FILE", creds_path),
                patch.object(google_utils_mod, "InstalledAppFlow", _FakeFlow),
            ):
                svc = google_utils_mod.GoogleService.__new__(google_utils_mod.GoogleService)
                svc._oauth_code_verifier = None
                url, err = svc.generate_auth_url()

        self.assertIsNone(err)
        self.assertIn("https://accounts.google.com", url)
        self.assertEqual(captured_prompts, ["select_account consent"])

    def test_disconnect_clears_token_cache_session_mount_and_blocks_auto_reauth(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            with open(token_path, "w", encoding="utf-8") as f:
                f.write('{"token": "old-account"}')

            drive_cache = cache_mod.DriveCache(cache_dir=tmpdir)
            drive_cache.cache_files("root", False, [{"id": "file-old", "name": "old.png"}])
            drive_cache.cache_subfolders(
                "root",
                [{"id": "sub-1", "name": "OldFolder", "mimeType": "application/vnd.google-apps.folder"}],
            )
            self.assertIsNotNone(drive_cache.get_cached_files("root", False))

            session_state = types.SimpleNamespace(
                gdrive_credentials=object(),
                is_authenticated=True,
                gdrive_mounted=True,
                gdrive_auth_url="https://old-auth",
                gdrive_code_verifier="old-ver",
                gdrive_auth_code="old-code",
                gdrive_auth_flow=False,
                duplicates={"grp": [{"id": "file-old"}]},
                page=2,
            )
            fake_st = types.SimpleNamespace(session_state=session_state)

            svc = google_utils_mod.GoogleService.__new__(google_utils_mod.GoogleService)
            svc.authenticated = True
            svc.credentials = object()
            svc.service = MagicMock()
            svc._built_with_credentials = True
            svc._service_creator_tid = 123
            svc._oauth_code_verifier = "old-ver"
            svc.folder_id_to_path = {"sub-1": "OldFolder"}
            svc.folder_path_to_id = {"OldFolder": "sub-1"}
            svc.root_folder_id = "root"
            svc.drive_cache = drive_cache

            try:
                with (
                    patch.object(google_utils_mod, "st", fake_st),
                    patch.object(google_utils_mod, "TOKEN_FILE", token_path),
                    patch.object(
                        mount_mod,
                        "get_mount_status",
                        return_value={"mounted": True, "mount_path": "/mnt/gdrive"},
                    ),
                    patch.object(mount_mod, "unmount_google_drive", return_value=True) as mock_unmount,
                ):
                    journal_path = f"{drive_cache.db_path}-journal"
                    with open(journal_path, "wb") as jf:
                        jf.write(b"stale-journal")

                    svc.disconnect(start_auth_flow=True)

                    self.assertFalse(os.path.exists(token_path))
                    self.assertFalse(os.path.exists(journal_path))
                    self.assertIsNone(drive_cache.get_cached_files("root", False))
                    self.assertIsNone(drive_cache.get_cached_subfolders("root"))
                    mock_unmount.assert_called_once()

                    self.assertFalse(svc.authenticated)
                    self.assertIsNone(svc.credentials)
                    self.assertIsNone(svc.service)
                    self.assertEqual(svc.folder_id_to_path, {})
                    self.assertEqual(svc.folder_path_to_id, {})

                    self.assertIsNone(session_state.gdrive_credentials)
                    self.assertFalse(session_state.is_authenticated)
                    self.assertFalse(session_state.gdrive_mounted)
                    self.assertTrue(session_state.gdrive_auth_flow)
                    self.assertIsNone(session_state.duplicates)
                    self.assertEqual(session_state.page, 0)

                    # A fresh GoogleService constructed on rerun must not inherit old credentials
                    svc_next = google_utils_mod.GoogleService.__new__(google_utils_mod.GoogleService)
                    svc_next.authenticated = False
                    svc_next.credentials = None
                    svc_next._build_service = lambda: True
                    svc_next._setup_credentials()
                    self.assertFalse(svc_next.authenticated)
                    self.assertIsNone(svc_next.credentials)
            finally:
                drive_cache.close()

    def test_directory_widget_change_account_button_switches_and_reruns(self):
        provider = gd_mod.GoogleDriveProvider.__new__(gd_mod.GoogleDriveProvider)
        provider.google_service = MagicMock()
        provider.google_service.is_user_authenticated.return_value = True
        provider.authenticator = MagicMock()
        provider.authenticator.get_user_info.return_value = {
            "name": "Alice",
            "email": "alice@example.com",
        }
        provider.switch_account = MagicMock()

        fake_st = MagicMock()
        fake_st.columns.return_value = [contextlib.nullcontext(), contextlib.nullcontext()]
        fake_st.button.return_value = True

        with (
            patch.object(gd_mod, "st", fake_st),
            patch.object(provider, "_check_dependencies", return_value=True),
        ):
            provider.get_directory_input_widget()

        fake_st.success.assert_called_once()
        self.assertIn("alice@example.com", fake_st.success.call_args[0][0])
        provider.switch_account.assert_called_once()
        fake_st.rerun.assert_called_once()

    def test_auth_flow_with_existing_token_offers_change_account(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            with open(token_path, "w", encoding="utf-8") as f:
                f.write("{}")

            fake_st = MagicMock()
            fake_st.columns.return_value = [contextlib.nullcontext(), contextlib.nullcontext()]
            # Refresh button = False, Change Account button = True
            fake_st.button.side_effect = [False, True]

            authenticator = auth_mod.GoogleAuthenticator.__new__(auth_mod.GoogleAuthenticator)
            authenticator.google_service = MagicMock()

            with (
                patch.object(auth_mod, "st", fake_st),
                patch.object(auth_mod, "TOKEN_FILE", token_path),
            ):
                handled = authenticator.handle_authentication_flow()

            self.assertTrue(handled)
            authenticator.google_service.disconnect.assert_called_once_with(start_auth_flow=True)
            fake_st.rerun.assert_called_once()
