"""Helpers to stub optional third-party dependencies in minimal Python environments."""

import contextlib
import importlib.util
import sys
import types


def _is_module_available(name: str) -> bool:
    """Return True if a module can be resolved without triggering import errors."""
    if name in sys.modules:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _ensure_module(name: str, attrs: dict | None = None) -> types.ModuleType:
    """Register a stub module if it is not installed in the active environment."""
    if _is_module_available(name):
        return __import__(name, fromlist=["*"])

    module = types.ModuleType(name)
    sys.modules[name] = module

    if attrs:
        for key, value in attrs.items():
            setattr(module, key, value)
    return module


class _StubByteArray(bytes):
    """Minimal sequence wrapper mimicking numpy 1D uint8 array equality for frombuffer."""

    def __eq__(self, other):  # type: ignore[override]
        return [a == b for a, b in zip(self, other)]


def _stub_frombuffer(buf, dtype=None, count=-1):
    raw = memoryview(buf).tobytes()
    if count is not None and count >= 0:
        raw = raw[:count]
    return _StubByteArray(raw)


def _stub_count_nonzero(values):
    return sum(1 for v in values if v)


def install_missing_dependency_stubs() -> None:
    """Install minimal stubs for third-party packages absent from the active Python env."""
    _ensure_module(
        "streamlit",
        {
            "session_state": types.SimpleNamespace(scan_options=None, duplicates=None),
            "dialog": lambda *a, **kw: (lambda fn: fn),
            "fragment": lambda *a, **kw: (lambda fn: fn),
            "progress": lambda *a, **kw: types.SimpleNamespace(progress=lambda *_: None, empty=lambda: None),
            "empty": lambda *a, **kw: types.SimpleNamespace(text=lambda *_: None, empty=lambda: None),
            "spinner": lambda *a, **kw: contextlib.nullcontext(),
            "expander": lambda *a, **kw: contextlib.nullcontext(),
            "info": lambda *a, **kw: None,
            "success": lambda *a, **kw: None,
            "error": lambda *a, **kw: None,
            "warning": lambda *a, **kw: None,
            "markdown": lambda *a, **kw: None,
            "write": lambda *a, **kw: None,
            "columns": lambda spec: [
                contextlib.nullcontext()
                for _ in range(spec if isinstance(spec, int) else len(spec))
            ],
        },
    )
    _ensure_module("pandas", {"DataFrame": lambda rows=None: types.SimpleNamespace(iterrows=lambda: iter(()))})
    _ensure_module("fitz")
    _ensure_module("PIL")
    _ensure_module("PIL.Image")
    _ensure_module("magic")
    _ensure_module("dotenv", {"load_dotenv": lambda *a, **kw: None})
    _ensure_module("cv2", {"INTER_AREA": 3, "resize": lambda img, dsize, **kw: img})
    _ensure_module(
        "numpy",
        {
            "ndarray": object,
            "float64": float,
            "uint8": int,
            "frombuffer": _stub_frombuffer,
            "count_nonzero": _stub_count_nonzero,
        },
    )
    _ensure_module(
        "requests",
        {
            "Timeout": type("Timeout", (Exception,), {}),
            "RequestException": type("RequestException", (Exception,), {}),
            "Session": object,
        },
    )

    _ensure_module("google_auth_oauthlib")
    _ensure_module("google_auth_oauthlib.flow", {"InstalledAppFlow": object})
    _ensure_module("google")
    _ensure_module("google.auth")
    _ensure_module("google.auth.transport")
    _ensure_module("google.auth.transport.requests", {"Request": object})
    _ensure_module("google.oauth2")
    _ensure_module("google.oauth2.credentials", {"Credentials": object})
    _ensure_module("google.oauth2.service_account")
    _ensure_module("googleapiclient")
    _ensure_module("googleapiclient.discovery", {"build": lambda *a, **kw: None})
    _ensure_module("googleapiclient.errors", {"HttpError": type("HttpError", (Exception,), {})})
