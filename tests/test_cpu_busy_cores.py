"""Idle detection must scale with vCPU count without missing migrating work.

Maor Grab's `172.31.69.37-RAM-MAOR` (i-0a6d6fa9622c93b6b, g4dn.12xlarge, 48 vCPU,
GPUMON_POLICY=SEVERE) ran 19 h 53 min with all four GPUs at 0.0% and never shut
down. gpumon's own metrics showed why: `CPU Utilization Low Tripped` was stuck at
1 while instance-wide CPU sat at 1.2% — one busy core out of 48. The old rule,
`any(u > cpu_threshold for u in avg_cores)`, treats one busy core as a busy box,
which does not scale: the more vCPUs, the smaller the share one core represents.

How the window is reduced matters as much as the threshold, and two earlier
attempts got it wrong. Averaging each core first and then counting smears a
migrating workload (test_migrating_workload_is_busy). Averaging the per-sample
COUNT of busy cores instead is brittle at the boundary, because it compares a
mean against an integer (test_small_box_with_a_momentary_dip_is_busy,
test_required_cores_missing_one_sample_is_busy). The rule here tracks the
utilisation of the Nth-busiest core in each sample and averages that.
"""
from __future__ import annotations

import importlib
import math
import sys
import types

import pytest

SAMPLES = 30          # CACHE_DURATION 300 / SLEEP_INTERVAL 10
THRESHOLD = 20        # SEVERE
ENV_VAR = "GPUMON_CPU_BUSY_CORE_FRACTION"


def _import_mon_utils(monkeypatch):
    for name in ("boto3", "psutil"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules.pop("mon_utils", None)
    return importlib.import_module("mon_utils")


@pytest.fixture
def mon_utils(monkeypatch):
    # The module reads the fraction at import; a value in the developer's own
    # shell must not decide whether these tests pass.
    monkeypatch.delenv(ENV_VAR, raising=False)
    return _import_mon_utils(monkeypatch)


def steady(total: int, busy: int, samples: int = SAMPLES,
           busy_pct: float = 60.0, idle_pct: float = 0.5) -> list[list[float]]:
    """`busy` of `total` cores pegged for the whole window."""
    return [[busy_pct if i < busy else idle_pct] * samples for i in range(total)]


def migrating(total: int, pinned: int, threads: int, pool: int,
              samples: int = SAMPLES, busy_pct: float = 100.0,
              idle_pct: float = 0.5) -> list[list[float]]:
    """`pinned` saturated cores plus `threads` that rotate across `pool` cores."""
    cache: list[list[float]] = [[] for _ in range(total)]
    for s in range(samples):
        hot = set(range(pinned))
        hot |= {pinned + ((s * threads + k) % pool) for k in range(threads)}
        for i in range(total):
            cache[i].append(busy_pct if i in hot else idle_pct)
    return cache


# ── the regression this fixes ────────────────────────────────────────────────

def test_one_pegged_core_on_48_vcpus_is_not_busy(mon_utils):
    """The RAM-MAOR shape: 1 of 48 cores busy is ~1.2% of the instance."""
    assert mon_utils.cpu_cores_busy(steady(48, 1), THRESHOLD) is False


def test_real_work_on_48_vcpus_is_still_busy(mon_utils):
    """Five busy cores (~10% of the box) is real work — do not shut it down."""
    assert mon_utils.cpu_cores_busy(steady(48, 5), THRESHOLD) is True


# ── the regression the fix must NOT introduce ────────────────────────────────

def test_migrating_workload_is_busy(mon_utils):
    """Ten concurrent threads, most of them hopping between cores, is busy.

    4 pinned cores + 6 threads rotating over 36 others = 10 cores saturated at
    every instant and 21% instance-wide CPU. Averaging each core first hides
    this: the rotating cores land at 100 * 6/36 = 16.7%, under the threshold of
    20, leaving only 4 countable cores — one short of the 5 required.
    """
    cache = migrating(48, pinned=4, threads=6, pool=36)

    # the scheduler really is keeping ten cores hot at every single sample
    per_sample = [sum(1 for v in s if v > THRESHOLD) for s in zip(*cache)]
    assert min(per_sample) == 10

    # and averaging per core first would have called that idle
    avg = [sum(c) / len(c) for c in cache]
    assert sum(1 for u in avg if u > THRESHOLD) < math.ceil(48 * 0.10)

    assert mon_utils.cpu_cores_busy(cache, THRESHOLD) is True


def test_brief_spike_is_not_busy(mon_utils):
    """A box idle for all but 2 of 30 samples is idle — the window is averaged."""
    cache = [[100.0 if s < 2 else 0.5 for s in range(SAMPLES)] for _ in range(48)]
    assert mon_utils.cpu_cores_busy(cache, THRESHOLD) is False


def test_small_box_with_a_momentary_dip_is_busy(mon_utils):
    """An 8-vCPU box with one core saturated 29 of 30 samples is busy.

    Regression: comparing the AVERAGED count of busy cores against an integer
    needs uninterrupted activity at the boundary. One core busy 29/30 samples
    averages 0.97 against the 1 required and read idle, breaking the promise
    that boxes this small behave exactly as they did before.
    """
    cache = [[100.0 if s < 29 else 0.5 for s in range(SAMPLES)]]
    cache += [[0.5] * SAMPLES for _ in range(7)]
    assert mon_utils.cpu_cores_busy(cache, THRESHOLD) is True


def test_required_cores_missing_one_sample_is_busy(mon_utils):
    """Five saturated cores stay busy when one of them dips for one sample.

    Regression: the averaged count came to 4.97 against the 5 required.
    """
    cache = [[100.0] * SAMPLES for _ in range(4)]
    cache += [[0.5 if s == 7 else 100.0 for s in range(SAMPLES)]]
    cache += [[0.5] * SAMPLES for _ in range(43)]
    assert mon_utils.cpu_cores_busy(cache, THRESHOLD) is True


def test_short_burst_across_all_cores_is_not_busy(mon_utils):
    """All 48 cores at 25% for 4 of 30 samples is idle, as it is on main.

    Regression in the other direction: the averaged count reached 6.4 against
    the 5 required and called a mostly-idle box busy, so the change was not the
    one-way relaxation it was described as.
    """
    cache = [[25.0 if s < 4 else 0.0 for s in range(SAMPLES)] for _ in range(48)]
    assert mon_utils.cpu_cores_busy(cache, THRESHOLD) is False


def test_single_core_requirement_matches_the_original_rule(mon_utils):
    """Where one busy core is enough, the verdict IS the original any() rule."""
    for cache in (steady(8, 1), steady(8, 0), steady(10, 1),
                  [[100.0 if s < 29 else 0.5 for s in range(SAMPLES)]] + [[0.5] * SAMPLES for _ in range(7)]):
        expected = any(sum(c) / len(c) > THRESHOLD for c in cache)
        assert mon_utils.cpu_cores_busy(cache, THRESHOLD) is expected


# ── small boxes keep the old behaviour exactly ───────────────────────────────

@pytest.mark.parametrize("total", [1, 2, 4, 8, 10])
def test_small_boxes_unchanged_one_core_still_trips(mon_utils, total):
    """At <= 1/fraction cores the required count rounds to 1, i.e. the old any()."""
    assert mon_utils.cpu_cores_busy(steady(total, 1), THRESHOLD) is True


# ── boundaries ───────────────────────────────────────────────────────────────

def test_all_cores_idle_is_not_busy(mon_utils):
    assert mon_utils.cpu_cores_busy(steady(48, 0), THRESHOLD) is False


def test_all_cores_busy_is_busy(mon_utils):
    assert mon_utils.cpu_cores_busy(steady(48, 48), THRESHOLD) is True


def test_empty_cache_is_not_busy(mon_utils):
    """No samples must not read as busy, or nothing ever shuts down."""
    assert mon_utils.cpu_cores_busy([], THRESHOLD) is False


def test_cache_with_no_samples_yet_is_not_busy(mon_utils):
    """First loop iteration: the per-core lists exist but are still empty."""
    assert mon_utils.cpu_cores_busy([[] for _ in range(48)], THRESHOLD) is False


def test_exactly_at_threshold_is_not_busy(mon_utils):
    """The comparison is strictly greater-than, matching the original rule."""
    assert mon_utils.cpu_cores_busy(steady(48, 48, busy_pct=20.0), THRESHOLD) is False


def test_just_under_required_count_is_not_busy(mon_utils):
    """48 cores need ceil(4.8) = 5; four busy cores must not trip."""
    assert mon_utils.cpu_cores_busy(steady(48, 4), THRESHOLD) is False


def test_ragged_window_uses_the_common_depth(mon_utils):
    """A core that joined late must not crash or skew the count."""
    cache = steady(48, 5)
    cache[47] = cache[47][-3:]
    assert mon_utils.cpu_cores_busy(cache, THRESHOLD) is True


def test_ragged_cache_on_a_small_box_matches_the_original_rule(mon_utils):
    """A late-joining core must not shrink the window the others are judged on.

    Core 0 worked through 27 of 30 samples and has just gone quiet; core 7 has
    only 3 samples, so the common depth collapses to 3. Trimming first would
    judge core 0 on its last three idle samples and call the box idle, where
    the original rule averages its own full history and calls it busy.
    """
    cache = [[100.0] * 27 + [0.5] * 3]
    cache += [[0.5] * SAMPLES for _ in range(6)]
    cache += [[0.5] * 3]
    assert mon_utils.cpu_cores_busy(cache, THRESHOLD) is True


def test_required_count_is_not_skewed_by_floating_point(mon_utils):
    """100 cores at a 0.07 fraction needs 7, not 8.

    `100 * 0.07` is 7.000000000000001 in binary floating point, so an unrounded
    ceiling demands one core more than asked for.
    """
    assert mon_utils.cpu_cores_busy(steady(100, 7), THRESHOLD, fraction=0.07) is True
    assert mon_utils.cpu_cores_busy(steady(100, 6), THRESHOLD, fraction=0.07) is False


# ── configuration ────────────────────────────────────────────────────────────

def test_fraction_is_overridable(mon_utils):
    assert mon_utils.cpu_cores_busy(steady(48, 5), THRESHOLD, fraction=0.5) is False
    assert mon_utils.cpu_cores_busy(steady(48, 24), THRESHOLD, fraction=0.5) is True


def test_fraction_env_override(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "0.5")
    mu = _import_mon_utils(monkeypatch)
    assert mu.CPU_BUSY_CORE_FRACTION == 0.5
    assert mu.cpu_cores_busy(steady(48, 5), THRESHOLD) is False


@pytest.mark.parametrize("bad", ["10", "0", "-0.5", "nan", "inf", "-inf", "10%", "", "none"])
def test_invalid_env_falls_back_to_the_default(monkeypatch, bad):
    """A bad fraction must never stop the monitor or disable CPU protection.

    Unvalidated, "10%" and "" raise at import so the monitor never starts; 10
    demands 480 busy cores on a 48-vCPU box; nan/inf raise inside the monitor's
    try-block, leaving cpu_util_tripped False — a fail-open on the shutdown path.
    """
    monkeypatch.setenv(ENV_VAR, bad)
    mu = _import_mon_utils(monkeypatch)
    assert mu.CPU_BUSY_CORE_FRACTION == mu.CPU_BUSY_CORE_FRACTION_DEFAULT
    assert mu.cpu_cores_busy(steady(48, 48), THRESHOLD) is True


@pytest.mark.parametrize("bad", [0, -1, 2, float("nan"), float("inf"), "x", object()])
def test_invalid_fraction_argument_falls_back(mon_utils, bad):
    """Same guarantee for a caller-supplied fraction, not just the env var."""
    assert mon_utils.cpu_cores_busy(steady(48, 48), THRESHOLD, fraction=bad) is True
    assert mon_utils.cpu_cores_busy(steady(48, 1), THRESHOLD, fraction=bad) is False


def test_invalid_config_is_logged(monkeypatch, caplog):
    monkeypatch.setenv(ENV_VAR, "10%")
    with caplog.at_level("WARNING"):
        _import_mon_utils(monkeypatch)
    assert any("busy-core fraction" in r.message for r in caplog.records)
