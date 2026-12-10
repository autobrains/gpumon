"""hostmon's legacy memory DM is OFF by default and re-enable-able via env.

hostmon imports boto3/psutil at module level; stub them so this runs without
the container's dependencies. Run from the repo root:  python3 -m pytest tests/
"""
from __future__ import annotations

import importlib
import sys
import types

import pytest


@pytest.fixture
def hostmon(monkeypatch):
    for name in ("boto3", "psutil"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules.pop("hostmon", None)
    sys.modules.pop("mon_utils", None)
    return importlib.import_module("hostmon")


@pytest.mark.parametrize("raw,expected", [
    (None, None), ("", None), ("off", None), ("0", None), ("false", None),
    ("90", 90.0), ("85.5", 85.5), ("ninety", None),
])
def test_memory_alert_threshold(hostmon, monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("MEMORY_ALERT_USED_PCT", raising=False)
    else:
        monkeypatch.setenv("MEMORY_ALERT_USED_PCT", raw)
    assert hostmon._memory_alert_threshold() == expected


@pytest.mark.parametrize("raw,default,expected", [
    (None, True, True), ("off", True, False), ("false", True, False),
    ("on", False, True), ("1", False, True),
])
def test_env_flag(hostmon, monkeypatch, raw, default, expected):
    if raw is None:
        monkeypatch.delenv("GPUMON_EARLYOOM_DM", raising=False)
    else:
        monkeypatch.setenv("GPUMON_EARLYOOM_DM", raw)
    assert hostmon._env_flag("GPUMON_EARLYOOM_DM", default) is expected
