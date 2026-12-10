"""Regression tests for Google Drive mount integration and post-merge stability."""

import contextlib
import importlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

rclone_mod = importlib.import_module("app.storage_providers.google_drive.rclone_config")
mount_mod = importlib.import_module("app.storage_providers.google_drive.mount_manager")
ui_mod = importlib.import_module("app.ui")


class _SessionState(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name, value):
        self[name] = value


class TestGoogleDriveMountIntegration(unittest.TestCase):
    """Verify rclone config creation/update and UI mount/unmount sidebar behavior."""

    def test_ensure_rclone_remote_creates_and_updates_existing_remote(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            creds_path = os.path.join(tmpdir, "credentials.json")
            token_path = os.path.join(tmpdir, "token.json")
            conf_path = os.path.join(tmpdir, "rclone.conf")

            with open(creds_path, "w", encoding="utf-8") as f:
                json.dump(
                    {"installed": {"client_id": "cid-1", "client_secret": "csec-1"}},
                    f,
                )
            with open(token_path, "w", encoding="utf-8") as f:
                json.dump(
                    {"token": "access-1", "refresh_token": "refresh-1", "token_type": "Bearer"},
                    f,
                )

            with (
                patch.object(rclone_mod, "CREDENTIALS_FILE", creds_path),
                patch.object(rclone_mod, "TOKEN_FILE", token_path),
                patch.object(rclone_mod, "RCLONE_CONF_PATH", conf_path),
            ):
                self.assertTrue(rclone_mod.ensure_rclone_remote("gdrive"))
                with open(conf_path, "r", encoding="utf-8") as f:
                    initial_conf = f.read()
                self.assertIn("[gdrive]", initial_conf)
                self.assertIn('"access_token":"access-1"', initial_conf)

                # Update token and re-run ensure_rclone_remote for an already-configured remote
                with open(token_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {"access_token": "access-2", "refresh_token": "refresh-1"},
                        f,
                    )
                self.assertTrue(rclone_mod.ensure_rclone_remote("gdrive"))
                with open(conf_path, "r", encoding="utf-8") as f:
                    updated_conf = f.read()
                self.assertIn('"access_token":"access-2"', updated_conf)
                self.assertNotIn('"access_token":"access-1"', updated_conf)

    def test_render_sidebar_mount_and_unmount_use_st_rerun(self):
        for initial_mounted, action_fn, expected_mounted in (
            (False, "mount_google_drive", True),
            (True, "unmount_google_drive", False),
        ):
            fake_st = unittest.mock.MagicMock()
            fake_st.sidebar = contextlib.nullcontext()
            fake_st.session_state = _SessionState(previous_provider=None, per_page=5)
            fake_st.selectbox.return_value = "Google Drive"
            fake_st.button.return_value = True
            # Ensure st.experimental_rerun is absent like in modern Streamlit
            del fake_st.experimental_rerun

            fake_mount_mgr = unittest.mock.MagicMock()
            if not initial_mounted:
                fake_mount_mgr.get_mount_status.side_effect = [
                    {"mounted": False, "mount_path": "/mnt/gdrive"},
                    {"mounted": True, "mount_path": "/mnt/gdrive"},
                ]
                fake_mount_mgr.mount_google_drive.return_value = True
            else:
                fake_mount_mgr.get_mount_status.return_value = {
                    "mounted": True,
                    "mount_path": "/mnt/gdrive",
                }
                fake_mount_mgr.unmount_google_drive.return_value = True

            fake_provider = unittest.mock.MagicMock()
            fake_provider.authenticate.return_value = True

            ui = ui_mod.DuplicateFinderUI.__new__(ui_mod.DuplicateFinderUI)
            ui.render_display_settings = lambda: None

            with (
                patch.object(ui_mod, "st", fake_st),
                patch.object(ui_mod, "gdrive_mount_manager", fake_mount_mgr),
            ):
                selected = ui.render_sidebar(
                    {"Google Drive": fake_provider},
                    {"Google Drive": {"requires_auth": True}},
                )

            self.assertEqual(selected, "Google Drive")
            getattr(fake_mount_mgr, action_fn).assert_called_once()
            self.assertEqual(fake_st.session_state.gdrive_mounted, expected_mounted)
            fake_st.rerun.assert_called_once()

    def test_ensure_rclone_remote_updates_client_scope_and_bearer_type(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            creds_path = os.path.join(tmpdir, "credentials.json")
            token_path = os.path.join(tmpdir, "token.json")
            conf_path = os.path.join(tmpdir, "rclone.conf")

            # Seed an existing section lacking client_id/client_secret/scope
            with open(conf_path, "w", encoding="utf-8") as f:
                f.write("[gdrive]\ntype = drive\ntoken = {\"access_token\":\"old\"}\n")
            with open(token_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "token": "new-tok",
                        "refresh_token": "ref-tok",
                        "client_id": "cid-from-token",
                        "client_secret": "csec-from-token",
                        "scopes": ["https://www.googleapis.com/auth/drive"],
                    },
                    f,
                )

            with (
                patch.object(rclone_mod, "CREDENTIALS_FILE", creds_path),
                patch.object(rclone_mod, "TOKEN_FILE", token_path),
                patch.object(rclone_mod, "RCLONE_CONF_PATH", conf_path),
            ):
                self.assertTrue(rclone_mod.ensure_rclone_remote("gdrive"))
                with open(conf_path, "r", encoding="utf-8") as f:
                    conf = f.read()

            self.assertIn("client_id = cid-from-token", conf)
            self.assertIn("client_secret = csec-from-token", conf)
            self.assertIn("scope = drive", conf)
            self.assertIn('"token_type":"Bearer"', conf)
            self.assertIn('"access_token":"new-tok"', conf)

    def test_mount_retries_without_allow_other_when_fuse_conf_rejects_it(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            mount_path = os.path.join(tmpdir, "mnt")
            log_path = os.path.join(tmpdir, "rclone.log")
            pid_path = os.path.join(tmpdir, "rclone.pid")
            with open(token_path, "w", encoding="utf-8") as f:
                json.dump({"token": "acc", "refresh_token": "ref"}, f)

            calls = []
            mounted_state = {"mounted": False}

            class _FakeProc:
                def __init__(self, pid, returncode):
                    self.pid = pid
                    self._returncode = returncode

                def poll(self):
                    return self._returncode

            def _fake_popen(cmd, stdout=None, stderr=None, start_new_session=True):
                calls.append(list(cmd))
                if "--allow-other" in cmd:
                    if stdout is not None:
                        stdout.write("fusermount3: option allow_other only allowed if 'user_allow_other' is set in /etc/fuse.conf\n")
                        stdout.flush()
                    return _FakeProc(101, 1)
                mounted_state["mounted"] = True
                return _FakeProc(102, None)

            with (
                patch.object(mount_mod, "TOKEN_FILE", token_path),
                patch.object(mount_mod, "MOUNT_PATH", mount_path),
                patch.object(mount_mod, "RCLONE_LOG", log_path),
                patch.object(mount_mod, "PID_FILE", pid_path),
                patch.object(mount_mod, "ALLOW_OTHER", True),
                patch.object(mount_mod, "is_mounted", side_effect=lambda _p=None: mounted_state["mounted"]),
                patch.object(mount_mod.subprocess, "Popen", side_effect=_fake_popen),
                patch.object(rclone_mod, "ensure_rclone_remote", return_value=True),
            ):
                ok = mount_mod.mount_google_drive(timeout=2)

            self.assertTrue(ok)
            self.assertEqual(len(calls), 2)
            self.assertIn("--allow-other", calls[0])
            self.assertNotIn("--allow-other", calls[1])

    def test_mount_records_last_error_when_rclone_exits_early(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            mount_path = os.path.join(tmpdir, "mnt")
            log_path = os.path.join(tmpdir, "rclone.log")
            pid_path = os.path.join(tmpdir, "rclone.pid")
            with open(token_path, "w", encoding="utf-8") as f:
                json.dump({"token": "acc", "refresh_token": "ref"}, f)

            class _DeadProc:
                pid = 202
                returncode = 1

                def poll(self):
                    return 1

            def _fake_popen(cmd, stdout=None, stderr=None, start_new_session=True):
                if stdout is not None:
                    stdout.write("ERROR : couldn't fetch token: invalid_grant\n")
                    stdout.flush()
                return _DeadProc()

            with (
                patch.object(mount_mod, "TOKEN_FILE", token_path),
                patch.object(mount_mod, "MOUNT_PATH", mount_path),
                patch.object(mount_mod, "RCLONE_LOG", log_path),
                patch.object(mount_mod, "PID_FILE", pid_path),
                patch.object(mount_mod, "ALLOW_OTHER", False),
                patch.object(mount_mod, "is_mounted", return_value=False),
                patch.object(mount_mod.subprocess, "Popen", side_effect=_fake_popen),
                patch.object(rclone_mod, "ensure_rclone_remote", return_value=True),
            ):
                ok = mount_mod.mount_google_drive(timeout=10)

            self.assertFalse(ok)
            self.assertIn("invalid_grant", mount_mod.get_last_mount_error() or "")

    def test_mount_missing_rclone_records_rebuild_guidance(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            mount_path = os.path.join(tmpdir, "mnt")
            log_path = os.path.join(tmpdir, "rclone.log")
            with open(token_path, "w", encoding="utf-8") as f:
                json.dump({"token": "acc", "refresh_token": "ref"}, f)

            with (
                patch.object(mount_mod, "TOKEN_FILE", token_path),
                patch.object(mount_mod, "MOUNT_PATH", mount_path),
                patch.object(mount_mod, "RCLONE_LOG", log_path),
                patch.object(mount_mod, "RCLONE_BIN", "nonexistent-rclone-bin"),
                patch.object(mount_mod, "is_mounted", return_value=False),
                patch.object(rclone_mod, "ensure_rclone_remote", return_value=True),
            ):
                ok = mount_mod.mount_google_drive(timeout=1)

            self.assertFalse(ok)
            err = mount_mod.get_last_mount_error() or ""
            self.assertIn("nonexistent-rclone-bin", err)
            self.assertIn("docker compose up -d --build", err)


if __name__ == "__main__":
    unittest.main()
