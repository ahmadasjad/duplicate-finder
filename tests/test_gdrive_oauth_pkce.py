"""Regression tests for Google Drive OAuth PKCE code_verifier persistence."""

import importlib
import json
import os
import tempfile
import types
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

google_utils_mod = importlib.import_module("app.storage_providers.google_drive.google_utils")
auth_mod = importlib.import_module("app.storage_providers.google_drive.authenticator")


class _FakeCreds:
    def to_json(self):
        return json.dumps({"token": "access-tok", "refresh_token": "refresh-tok"})


class _FakeFlow:
    calls = []

    def __init__(self, code_verifier=None, autogenerate_code_verifier=None):
        self.redirect_uri = None
        self.code_verifier = code_verifier
        self.autogenerate_code_verifier = autogenerate_code_verifier
        self.credentials = _FakeCreds()

    @classmethod
    def from_client_secrets_file(cls, _path, _scopes, **kwargs):
        instance = cls(
            code_verifier=kwargs.get("code_verifier"),
            autogenerate_code_verifier=kwargs.get("autogenerate_code_verifier"),
        )
        cls.calls.append(("init", kwargs))
        return instance

    def authorization_url(self, **_kwargs):
        if self.autogenerate_code_verifier:
            self.code_verifier = "pkce-verifier-123"
        return "https://accounts.google.com/o/oauth2/auth?code_challenge=abc", "state-1"

    def fetch_token(self, **kwargs):
        type(self).calls.append(("fetch_token", kwargs, self.code_verifier))
        if self.code_verifier != "pkce-verifier-123":
            raise RuntimeError("(invalid_grant) Missing code verifier.")
        return {"access_token": "access-tok"}


class TestGoogleDriveOAuthPKCE(unittest.TestCase):
    """Verify PKCE code_verifier survives Streamlit reruns and code normalization."""

    def test_pkce_code_verifier_persists_across_service_reinstantiation(self):
        _FakeFlow.calls = []
        session_state = types.SimpleNamespace()
        fake_st = types.SimpleNamespace(session_state=session_state)

        with tempfile.TemporaryDirectory() as tmpdir:
            creds_path = os.path.join(tmpdir, "credentials.json")
            token_path = os.path.join(tmpdir, "token.json")
            with open(creds_path, "w", encoding="utf-8") as f:
                json.dump({"installed": {"client_id": "cid", "client_secret": "csec"}}, f)

            with (
                patch.object(google_utils_mod, "st", fake_st),
                patch.object(google_utils_mod, "CREDENTIALS_FILE", creds_path),
                patch.object(google_utils_mod, "TOKEN_FILE", token_path),
                patch.object(google_utils_mod, "InstalledAppFlow", _FakeFlow),
            ):
                svc1 = google_utils_mod.GoogleService.__new__(google_utils_mod.GoogleService)
                svc1.authenticated = False
                svc1.credentials = None
                svc1.service = None
                svc1._oauth_code_verifier = None

                auth_url, err = svc1.generate_auth_url()
                self.assertIsNone(err)
                self.assertIn("code_challenge=", auth_url)
                self.assertEqual(session_state.gdrive_code_verifier, "pkce-verifier-123")

                # Simulate Streamlit rerun creating a brand-new GoogleService instance
                svc2 = google_utils_mod.GoogleService.__new__(google_utils_mod.GoogleService)
                svc2.authenticated = False
                svc2.credentials = None
                svc2.service = None
                svc2._oauth_code_verifier = None
                svc2._build_service = lambda: True

                ok, err = svc2.exchange_code_for_token("4%2F0AanTestCode")
                self.assertTrue(ok, msg=f"Expected success, got error: {err}")
                self.assertIsNone(err)
                self.assertTrue(os.path.exists(token_path))
                self.assertTrue(session_state.is_authenticated)
                self.assertIsNone(session_state.gdrive_code_verifier)

                fetch_calls = [c for c in _FakeFlow.calls if c[0] == "fetch_token"]
                self.assertEqual(len(fetch_calls), 1)
                self.assertEqual(fetch_calls[0][1]["code"], "4/0AanTestCode")
                self.assertEqual(fetch_calls[0][2], "pkce-verifier-123")

    def test_extract_auth_code_handles_redirect_url_and_raw_code(self):
        self.assertEqual(
            google_utils_mod.GoogleService._extract_auth_code(" 4/0AanRawCode "),
            "4/0AanRawCode",
        )
        self.assertEqual(
            google_utils_mod.GoogleService._extract_auth_code(
                "http://localhost:8080/?code=4%2F0AanFromUrl&scope=drive"
            ),
            "4/0AanFromUrl",
        )

    def test_perform_oauth_flow_reuses_cached_auth_url_across_reruns(self):
        fake_st = unittest.mock.MagicMock()
        fake_st.session_state = types.SimpleNamespace(gdrive_auth_url=None, gdrive_code_verifier=None)
        fake_st.text_input.return_value = "4/0AanCode"
        fake_st.button.side_effect = [False, False, False, True]

        fake_service = unittest.mock.MagicMock()

        def _gen_url():
            fake_st.session_state.gdrive_code_verifier = "ver-1"
            return "https://auth.example/1", None

        fake_service.generate_auth_url.side_effect = _gen_url
        fake_service.exchange_code_for_token.return_value = (True, None)

        authenticator = auth_mod.GoogleAuthenticator.__new__(auth_mod.GoogleAuthenticator)
        authenticator.google_service = fake_service

        with patch.object(auth_mod, "st", fake_st):
            # First render generates auth URL
            self.assertFalse(authenticator._perform_oauth_flow())
            # Second render (submitting code) must reuse cached auth URL without regenerating
            self.assertTrue(authenticator._perform_oauth_flow())

        fake_service.generate_auth_url.assert_called_once()
        fake_service.exchange_code_for_token.assert_called_once_with("4/0AanCode")


if __name__ == "__main__":
    unittest.main()
