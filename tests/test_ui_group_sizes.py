"""Tests for heterogeneous group size and savings formatting in DuplicateFinderUI."""

import contextlib
import importlib
import types
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

base_mod = importlib.import_module("app.storage_providers.base")
ui_mod = importlib.import_module("app.ui")


class _FakeProvider:
    def __init__(self, sizes_by_id):
        self._sizes_by_id = sizes_by_id

    def get_file_info(self, file_obj):
        return {"size": self._sizes_by_id[file_obj["id"]]}


class _FakeDF:
    def __init__(self, rows):
        self._rows = rows

    def iterrows(self):
        yield from enumerate(self._rows)


class TestUIGroupSizes(unittest.TestCase):
    """Verify uniform vs mixed-size group headers and Drive string/None size safety."""

    def _render_and_capture_header(self, group_idx, files, provider, scan_options):
        captured_headers = []
        fake_st = unittest.mock.MagicMock()
        fake_st.session_state = types.SimpleNamespace(scan_options=scan_options)

        @contextlib.contextmanager
        def _expander(label, expanded=True):
            captured_headers.append(label)
            yield

        fake_st.expander.side_effect = _expander
        fake_st.columns.side_effect = lambda spec: [
            contextlib.nullcontext() for _ in range(spec if isinstance(spec, int) else len(spec))
        ]

        ui = ui_mod.DuplicateFinderUI.__new__(ui_mod.DuplicateFinderUI)
        ui.render_file_item = lambda _idx, _file, _sp, _total: False

        with (
            patch.object(ui_mod, "st", fake_st),
            patch.object(ui_mod.pd, "DataFrame", _FakeDF),
        ):
            ui.render_file_group(group_idx, files, provider)

        return captured_headers[-1]

    def test_uniform_group_sizes_preserve_each_and_wasted_space(self):
        opts = base_mod.ScanFilterOptions(enable_similarity_detection=False, similarity_threshold=1.0)
        provider = _FakeProvider({"1": 1024, "2": 1024, "3": 1024})
        header = self._render_and_capture_header(0, [{"id": "1"}, {"id": "2"}, {"id": "3"}], provider, opts)
        self.assertEqual(header, "🗂️ Duplicate Group 1 - 3 files (1.00 KB each) | 💾 Total wasted space: 2.00 KB")

    def test_mixed_size_similarity_group_is_order_independent(self):
        opts = base_mod.ScanFilterOptions(enable_similarity_detection=True, similarity_threshold=0.85)
        provider = _FakeProvider({"a": 500 * 1024, "b": 10 * 1024 * 1024})
        expected = "🗂️ Similar Group 1 - 2 files (500.00 KB–10.00 MB, total 10.49 MB) | 💾 Potential savings: 500.00 KB"

        header_small_first = self._render_and_capture_header(0, [{"id": "a"}, {"id": "b"}], provider, opts)
        header_large_first = self._render_and_capture_header(0, [{"id": "b"}, {"id": "a"}], provider, opts)
        self.assertEqual(header_small_first, expected)
        self.assertEqual(header_large_first, expected)

    def test_string_and_none_sizes_handled_safely(self):
        opts = base_mod.ScanFilterOptions(enable_similarity_detection=True, similarity_threshold=0.85)
        provider = _FakeProvider({"s1": "2048", "s2": None})
        header = self._render_and_capture_header(1, [{"id": "s1"}, {"id": "s2"}], provider, opts)
        self.assertEqual(header, "🗂️ Similar Group 2 - 2 files (0.00 B–2.00 KB, total 2.00 KB) | 💾 Potential savings: 0.00 B")

    def test_empty_file_sizes_guard(self):
        self.assertEqual(
            ui_mod.DuplicateFinderUI._format_group_size_summary([]),
            ("0.00 B each", "Total wasted space: 0.00 B"),
        )


if __name__ == "__main__":
    unittest.main()
