"""Tests for empty exact-duplicate handling and UI progress cleanup."""

import contextlib
import importlib
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

base_mod = importlib.import_module("app.storage_providers.base")
exc_mod = importlib.import_module("app.storage_providers.exceptions")
ui_mod = importlib.import_module("app.ui")


class _SessionState(dict):
    """Dict subclass supporting attribute access like Streamlit's session_state."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name, value):
        self[name] = value


class _DummyProvider(base_mod.BaseStorageProvider):
    """Minimal concrete provider returning preset exact groups."""

    def __init__(self, exact_result):
        self.exact_result = exact_result

    def authenticate(self) -> bool:
        return True

    def get_directory_input_widget(self):
        return None

    def scan_directory(self, directory, filters, update_progress=None):
        return {}

    def delete_files(self, files) -> bool:
        return True

    def get_file_info(self, file):
        return {}

    def get_file_path(self, file) -> str:
        return ""

    def preview_file(self, file) -> None:
        return None

    def make_shortcut(self, source_file, target_file) -> bool:
        return True

    def find_duplicates_exact(self, all_files, filters, update_progress=None):
        return self.exact_result


class TestExactEmptyAndProgressCleanup(unittest.TestCase):
    """Verify exact-mode empty feedback and Streamlit progress cleanup in finally."""

    def test_exact_mode_raises_when_no_duplicates_found(self):
        provider = _DummyProvider(exact_result={})
        for filters in (
            base_mod.ScanFilterOptions(enable_similarity_detection=False, similarity_threshold=0.8),
            base_mod.ScanFilterOptions(enable_similarity_detection=True, similarity_threshold=1.0),
        ):
            with self.assertRaises(exc_mod.NoDuplicateException):
                provider.find_duplicates([], filters)

    def test_exact_mode_returns_groups_when_non_empty(self):
        expected = {"hash1": [{"id": "a"}, {"id": "b"}]}
        provider = _DummyProvider(exact_result=expected)
        filters = base_mod.ScanFilterOptions(enable_similarity_detection=False)
        self.assertEqual(provider.find_duplicates([], filters), expected)

    def test_ui_run_empties_progress_widgets_on_exception(self):
        for raised_exc in (exc_mod.NoDuplicateException("No duplicates"), RuntimeError("boom")):
            emptied = []
            info_msgs = []
            error_msgs = []

            class _TrackedWidget:
                def __init__(self, name):
                    self.name = name

                def progress(self, *_args):
                    pass

                def text(self, *_args):
                    pass

                def empty(self):
                    emptied.append(self.name)

            class _ScanProvider:
                name = "Local"

                def authenticate(self):
                    return True

                def get_directory_input_widget(self):
                    return {"path": "/tmp"}

                def scan_directory(self, _dir, _opts, update_progress=None):
                    raise raised_exc

            fake_st = unittest.mock.MagicMock()
            fake_st.session_state = _SessionState()
            fake_st.button.return_value = True
            fake_st.progress.side_effect = lambda *_a, **_kw: _TrackedWidget("progress_bar")
            fake_st.empty.side_effect = lambda *_a, **_kw: _TrackedWidget("status_text")
            fake_st.spinner.return_value = contextlib.nullcontext()
            fake_st.info.side_effect = lambda msg: info_msgs.append(msg)
            fake_st.error.side_effect = lambda msg: error_msgs.append(msg)

            ui = ui_mod.DuplicateFinderUI.__new__(ui_mod.DuplicateFinderUI)
            ui.render_sidebar = lambda _p, _i: "Local Filesystem"
            ui.render_scan_options = lambda: base_mod.ScanFilterOptions(enable_similarity_detection=False)

            with (
                patch.object(ui_mod, "st", fake_st),
                patch.object(ui_mod, "get_storage_providers", return_value={"Local Filesystem": _ScanProvider()}),
                patch.object(ui_mod, "get_provider_info", return_value={}),
                patch.object(ui_mod.logger, "error"),
            ):
                ui.run()

            self.assertEqual(emptied, ["progress_bar", "status_text"])
            self.assertIsNone(fake_st.session_state.duplicates)
            if isinstance(raised_exc, exc_mod.NoDuplicateException):
                self.assertEqual(info_msgs, ["No duplicates"])
            else:
                self.assertTrue(error_msgs)


if __name__ == "__main__":
    unittest.main()
