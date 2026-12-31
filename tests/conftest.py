"""Local test conftest: loads fakes under router_fakes module alias."""

import importlib.util
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    """Never read the developer's real ~/.onechat or config env vars during tests."""
    home = tmp_path / ".test-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("ONECHAT_CONFIG", raising=False)
    monkeypatch.delenv("ASF_CONFIG", raising=False)
    monkeypatch.delenv("ONECHAT_WEB_BRIDGE_STATE", raising=False)
    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    yield


def _load_module(name: str, path: Path) -> None:
    if name in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)


_load_module("router_fakes", _TESTS / "fakes.py")
