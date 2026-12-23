"""A single pegged core must not suppress idle detection on a many-core box.

Maor Grab's `172.31.69.37-RAM-MAOR` (i-0a6d6fa9622c93b6b, g4dn.12xlarge, 48 vCPU,
GPUMON_POLICY=SEVERE) ran 19 h 53 min with all four GPUs at 0.0% and never shut
down. gpumon's own metrics showed the reason: `CPU Utilization Low Tripped` was
stuck at 1 while instance-wide CPU sat at 1.2% — one busy core out of 48.

The old rule was `any(u > cpu_threshold for u in avg_cores)`, which does not
scale: the more vCPUs a box has, the smaller the share of the instance one core
represents, so on big (expensive) boxes SEVERE became unreachable.
"""
from __future__ import annotations

import importlib
import sys
import types

import pytest


@pytest.fixture
def mon_utils(monkeypatch):
    for name in ("boto3", "psutil"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules.pop("mon_utils", None)
    return importlib.import_module("mon_utils")


def cores(total: int, busy: int, busy_pct: float = 60.0, idle_pct: float = 0.5):
    """`total` cores of which `busy` sit at `busy_pct` and the rest at `idle_pct`."""
    return [busy_pct] * busy + [idle_pct] * (total - busy)


# ── the regression this fixes ────────────────────────────────────────────────

def test_one_pegged_core_on_48_vcpus_is_not_busy(mon_utils):
    """The RAM-MAOR shape: 1 of 48 cores busy is ~1.2% of the instance."""
    assert mon_utils.cpu_cores_busy(cores(48, 1), 20) is False


def test_real_work_on_48_vcpus_is_still_busy(mon_utils):
    """Five busy cores (~10% of the box) is real work — do not shut it down."""
    assert mon_utils.cpu_cores_busy(cores(48, 5), 20) is True


# ── small boxes keep the old behaviour exactly ───────────────────────────────

@pytest.mark.parametrize("total", [1, 2, 4, 8, 10])
def test_small_boxes_unchanged_one_core_still_trips(mon_utils, total):
    """At <= 1/fraction cores the threshold rounds to 1, i.e. the old any()."""
    assert mon_utils.cpu_cores_busy(cores(total, 1), 20) is True


# ── boundaries ───────────────────────────────────────────────────────────────

def test_all_cores_idle_is_not_busy(mon_utils):
    assert mon_utils.cpu_cores_busy(cores(48, 0), 20) is False


def test_all_cores_busy_is_busy(mon_utils):
    assert mon_utils.cpu_cores_busy(cores(48, 48), 20) is True


def test_no_samples_is_not_busy(mon_utils):
    """An empty cache must not read as busy, or nothing ever shuts down."""
    assert mon_utils.cpu_cores_busy([], 20) is False


def test_exactly_at_threshold_is_not_busy(mon_utils):
    """The comparison is strictly greater-than, matching the original rule."""
    assert mon_utils.cpu_cores_busy([20.0] * 48, 20) is False


def test_just_under_required_count_is_not_busy(mon_utils):
    """48 cores need ceil(4.8) = 5; four busy cores must not trip."""
    assert mon_utils.cpu_cores_busy(cores(48, 4), 20) is False


# ── tunable without a redeploy ───────────────────────────────────────────────

def test_fraction_is_overridable(mon_utils):
    """A caller can demand a larger share before calling the box busy."""
    assert mon_utils.cpu_cores_busy(cores(48, 5), 20, fraction=0.5) is False
    assert mon_utils.cpu_cores_busy(cores(48, 24), 20, fraction=0.5) is True


def test_fraction_env_override(monkeypatch):
    """GPUMON_CPU_BUSY_CORE_FRACTION tunes the default on the fleet."""
    for name in ("boto3", "psutil"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setenv("GPUMON_CPU_BUSY_CORE_FRACTION", "0.5")
    sys.modules.pop("mon_utils", None)
    mu = importlib.import_module("mon_utils")
    assert mu.CPU_BUSY_CORE_FRACTION == 0.5
    assert mu.cpu_cores_busy(cores(48, 5), 20) is False
