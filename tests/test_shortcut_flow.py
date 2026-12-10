"""Tests for Create Shortcut UI flow and GoogleDriveProvider.make_shortcut."""

import contextlib
import copy
import importlib
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

ui_mod = importlib.import_module("app.ui")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")


class _FakeFile(dict):
    def get_id(self) -> str:
        return str(self.get("id") or self.get("path") or "")


class TestCreateShortcutUI(unittest.TestCase):
    """Verify deterministic shortcut button keys and duplicate-group updates."""

    def _build_ui(self):
        return ui_mod.DuplicateFinderUI.__new__(ui_mod.DuplicateFinderUI)

    def test_shortcut_button_key_is_deterministic_across_reruns(self):
        ui = self._build_ui()
        provider = types.SimpleNamespace(
            get_file_path=lambda f: f"/folder/{f['name']}",
        )
        file_obj = _FakeFile(
            id="drive-1",
            group_id=0,
            name="dup.jpg",
            extension=".jpg",
            created="2026-01-01",
            modified="2026-01-02",
        )
        captured_keys = []
        opened_modals = []

        fake_st = MagicMock()
        fake_st.columns.return_value = [contextlib.nullcontext(), contextlib.nullcontext()]

        def _fake_button(label, key=None, **kwargs):
            if label == "Create Shortcut":
                captured_keys.append(key)
                # Simulate Streamlit rerun where the key recorded on render 1 is clicked on render 2
                return len(captured_keys) == 2 and key == captured_keys[0]
            return False

        fake_st.button.side_effect = _fake_button

        with patch.object(ui_mod, "st", fake_st), patch.object(
            ui, "open_shortcut_modal", side_effect=lambda p, f: opened_modals.append(f["id"])
        ):
            ui.render_file_details(file_obj, "1.00 KB", provider, file_idx=1)
            ui.render_file_details(file_obj, "1.00 KB", provider, file_idx=1)

        self.assertEqual(len(captured_keys), 2)
        self.assertEqual(captured_keys[0], captured_keys[1])
        self.assertEqual(opened_modals, ["drive-1"])

    def test_open_shortcut_modal_updates_duplicates_and_works_without_id(self):
        ui = self._build_ui()
        keep_file = _FakeFile(path="/tmp/a.txt", name="a.txt", group_id=0)
        target_file = _FakeFile(path="/tmp/b.txt", name="b.txt", group_id=0)

        provider = MagicMock()
        provider.get_file_path.side_effect = lambda f: f["path"]
        provider.make_shortcut.return_value = True

        fake_st = MagicMock()
        fake_st.session_state = types.SimpleNamespace(
            duplicates={"grp_a": [keep_file, target_file]},
            per_page=5,
            page=0,
        )
        fake_st.selectbox.side_effect = lambda *a, options=None, **kw: options[0] if options else None
        fake_st.button.return_value = True

        with patch.object(ui_mod, "st", fake_st):
            ui.open_shortcut_modal(provider, target_file)

        provider.make_shortcut.assert_called_once_with(keep_file, target_file)
        self.assertEqual(fake_st.session_state.duplicates, {})
        fake_st.rerun.assert_called_once()

    def test_open_shortcut_modal_does_not_deepcopy_unpicklable_file_objects(self):
        ui = self._build_ui()
        unpicklable_drive = types.SimpleNamespace(_thread_local=threading.local())
        keep_file = gd_mod.GoogleDriveFile(
            {"id": "keep-1", "name": "dup.pdf", "group_id": 0},
            drive=unpicklable_drive,
        )
        target_file = gd_mod.GoogleDriveFile(
            {"id": "drop-1", "name": "dup.pdf", "group_id": 0},
            drive=unpicklable_drive,
        )

        provider = MagicMock()
        provider.get_file_path.side_effect = lambda f: f"/{f['id']}/{f['name']}"
        provider.make_shortcut.return_value = True

        formatted_labels = []
        fake_st = MagicMock()
        fake_st.session_state = types.SimpleNamespace(
            duplicates={"grp_drive": [keep_file, target_file]},
            per_page=5,
            page=0,
        )

        def _fake_selectbox(*args, options=None, format_func=None, **kwargs):
            # Streamlit deepcopies widget options internally, which fails if file objects are passed.
            copied_options = copy.deepcopy(list(options))
            if format_func and copied_options:
                formatted_labels.append(format_func(copied_options[0]))
            return copied_options[0] if copied_options else None

        fake_st.selectbox.side_effect = _fake_selectbox
        fake_st.button.return_value = True

        with patch.object(ui_mod, "st", fake_st):
            ui.open_shortcut_modal(provider, target_file)

        self.assertEqual(formatted_labels, ["/keep-1/dup.pdf"])
        provider.make_shortcut.assert_called_once_with(keep_file, target_file)


class _ExecuteWrapper:
    def __init__(self, fn, *args, **kwargs):
        self._fn = fn
        self._args = args
        self._kwargs = kwargs

    def execute(self):
        return self._fn(*self._args, **self._kwargs)


class TestGoogleDriveMakeShortcut(unittest.TestCase):
    """Verify GoogleDriveProvider.make_shortcut ordering, caching, and error safety."""

    def _build_provider(self, file_service):
        provider = gd_mod.GoogleDriveProvider.__new__(gd_mod.GoogleDriveProvider)
        provider.google_service = types.SimpleNamespace(
            is_user_authenticated=lambda: True,
            get_file_service=lambda: file_service,
            drive_cache=MagicMock(),
        )
        return provider

    def test_make_shortcut_creates_before_trashing_and_invalidates_cache(self):
        events = []

        class _FakeFileService:
            def create(self, **kwargs):
                return _ExecuteWrapper(lambda: (events.append(("create", kwargs)), {"id": "sc-1"})[1])

            def update(self, **kwargs):
                return _ExecuteWrapper(lambda: events.append(("update", kwargs)) or {})

        provider = self._build_provider(_FakeFileService())
        source_file = {"id": "src-1", "name": "copy.pdf", "parents": ["folder-a"]}
        target_file = {"id": "tgt-1", "name": "copy.pdf", "parents": ["folder-b"]}

        ok = provider.make_shortcut(source_file, target_file)

        self.assertTrue(ok)
        self.assertEqual([e[0] for e in events], ["create", "update"])
        self.assertEqual(events[0][1]["body"]["shortcutDetails"]["targetId"], "src-1")
        self.assertEqual(events[0][1]["body"]["parents"], ["folder-b"])
        self.assertEqual(events[1][1]["fileId"], "tgt-1")
        self.assertEqual(events[1][1]["body"], {"trashed": True})
        provider.google_service.drive_cache.delete_file_cache.assert_called_once_with("tgt-1")

    def test_make_shortcut_rolls_back_created_shortcut_if_trash_fails(self):
        events = []

        class _FakeFileService:
            def get(self, **kwargs):
                return _ExecuteWrapper(lambda: {"parents": ["folder-fetched"]})

            def create(self, **kwargs):
                return _ExecuteWrapper(lambda: (events.append(("create", kwargs)), {"id": "sc-temp"})[1])

            def update(self, **kwargs):
                def _run():
                    events.append(("update", kwargs))
                    if kwargs.get("fileId") == "tgt-1":
                        raise RuntimeError("permission denied")
                    return {}

                return _ExecuteWrapper(_run)

        provider = self._build_provider(_FakeFileService())
        source_file = {"id": "src-1", "name": "copy.pdf"}
        target_file = {"id": "tgt-1", "name": "copy.pdf"}  # missing parents triggers get() fallback

        ok = provider.make_shortcut(source_file, target_file)

        self.assertFalse(ok)
        self.assertEqual(events[0][1]["body"]["parents"], ["folder-fetched"])
        self.assertEqual(events[1][1]["fileId"], "tgt-1")
        self.assertEqual(events[2][1]["fileId"], "sc-temp")
        self.assertEqual(events[2][1]["body"], {"trashed": True})
        provider.google_service.drive_cache.delete_file_cache.assert_not_called()

    def test_make_shortcut_rejects_same_source_and_target(self):
        file_service = MagicMock()
        provider = self._build_provider(file_service)
        self.assertFalse(provider.make_shortcut({"id": "same"}, {"id": "same"}))
        file_service.create.assert_not_called()
        file_service.update.assert_not_called()
