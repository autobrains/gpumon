"""Unit tests for earlyoom_alerts (parser, backoff/summary state machine, spool).

Run from the repo root:  python3 -m pytest tests/
"""
from __future__ import annotations

import json
import os

import pytest

import earlyoom_alerts as ea
from earlyoom_alerts import KillEvent, next_message, parse_journal_lines, record_events

T0 = 1_765_280_000.0   # 2025-12-09 11:33:20 UTC
MIN = 60.0
HOUR = 3600.0
BACKOFF = (15 * MIN, 60 * MIN, 240 * MIN)
RESET = 24 * HOUR


def ev(ts: float, pid: int, name: str = "python3", rss: int | None = 50_000,
       avail: float | None = 3.9, sig: str = "SIGTERM") -> KillEvent:
    return KillEvent(ts=ts, signal=sig, pid=pid, name=name, rss_mib=rss, avail_pct=avail)


def tick(state, events, now, box="gpu-box"):
    """One hostmon iteration as process_spool does it (record, then decide)."""
    recorded = record_events(state, events, now, reset_after_sec=RESET)
    return next_message(recorded, now, box, BACKOFF, RESET)


# ── Parser ────────────────────────────────────────────────────────────────────

class TestParse:
    def test_v16_format_with_mem_context(self):
        lines = [
            f"{T0:.6f} ip-10-0-0-1 earlyoom[812]: mem avail:  2410 of 63980 MiB ( 3.77%), swap free:    0 of    0 MiB ( 0.00%)\n",
            f"{T0:.6f} ip-10-0-0-1 earlyoom[812]: low memory! at or below SIGTERM limits: mem  4.00%, swap 10.00%\n",
            f"{T0 + 0.01:.6f} ip-10-0-0-1 earlyoom[812]: sending SIGTERM to process 4242 uid 1000 \"python3\": badness 912, VmRSS 58123 MiB\n",
        ]
        assert parse_journal_lines(lines) == [
            KillEvent(ts=round(T0 + 0.01, 6), signal="SIGTERM", pid=4242, name="python3",
                      rss_mib=58123, avail_pct=3.77)
        ]

    def test_v18_format_with_cmdline_and_oom_score(self):
        line = (f"{T0} host earlyoom[1]: sending SIGKILL to process 7 uid 0 \"pt_main_thread\": "
                f"oom_score 900, VmRSS 1024 MiB, cmdline \"python3 train.py --bs 64\"")
        [e] = parse_journal_lines([line])
        assert (e.signal, e.pid, e.name, e.rss_mib, e.avail_pct) == ("SIGKILL", 7, "pt_main_thread", 1024, None)

    def test_master_format_with_oom_score_adj(self):
        line = (f"{T0} host earlyoom[1]: sending SIGTERM to process 9 uid 0 \"java\": "
                f"oom_score 900, oom_score_adj 0, VmRSS 2048 MiB, cmdline \"java -jar x\"")
        [e] = parse_journal_lines([line])
        assert (e.name, e.rss_mib) == ("java", 2048)

    def test_v13_format_without_uid(self):
        lines = [
            f"{T0} host earlyoom[1]: mem avail: 310 MiB (3 %), swap free: 0 MiB (0 %)",
            f"{T0 + 1} host earlyoom[1]: sending SIGTERM to process 55 \"jupyter-lab\": badness 800, VmRSS 7000 MiB",
        ]
        [e] = parse_journal_lines(lines)
        assert (e.pid, e.name, e.rss_mib, e.avail_pct) == (55, "jupyter-lab", 7000, 3.0)

    def test_stale_periodic_report_is_not_used_as_kill_context(self):
        lines = [
            f"{T0} host earlyoom[1]: mem avail: 40000 of 63980 MiB (62.52%), swap free: 0 of 0 MiB ( 0.00%)",
            f"{T0 + 3000} host earlyoom[1]: sending SIGTERM to process 5 uid 0 \"python3\": badness 1, VmRSS 9 MiB",
        ]
        [e] = parse_journal_lines(lines)
        assert e.avail_pct is None

    def test_ignores_noise_and_garbage(self):
        lines = [
            "-- No entries --",
            f"{T0} host earlyoom[1]: earlyoom v1.6.2",
            f"{T0} host earlyoom[1]: process 4242 exited after 0.300 seconds",
            "",
        ]
        assert parse_journal_lines(lines) == []


# ── Backoff / summary state machine ───────────────────────────────────────────

class TestBackoff:
    def test_first_kill_dms_immediately_with_details(self):
        msg, st = tick(None, [ev(T0, 4242, rss=58123, avail=3.77)], T0 + 30)
        assert msg is not None
        assert "earlyoom stopped *python3* (pid 4242, 56.8 GiB RSS)" in msg
        assert "on *gpu-box* at 2025-12-09 11:33 UTC" in msg
        assert "because RAM was nearly full (3.8% available), to keep the box reachable." in msg
        assert "Also stopped" not in msg
        assert st["dms_sent"] == 1 and st["pending_total"] == 0

    def test_first_dm_mentions_other_kills_in_same_batch(self):
        msg, _ = tick(None, [ev(T0, 1), ev(T0 + 1, 2), ev(T0 + 2, 3, name="jupyter-lab")], T0 + 30)
        assert "Also stopped since: 2 more (jupyter-lab ×1, python3 ×1)." in msg

    def test_small_rss_and_unknown_avail(self):
        msg, _ = tick(None, [ev(T0, 1, rss=512, avail=None)], T0)
        assert "(pid 1, 512 MiB RSS)" in msg
        assert "because RAM was nearly full, to keep" in msg

    def test_followups_suppressed_then_summarised_with_escalating_backoff(self):
        _, st = tick(None, [ev(T0, 1)], T0)                       # DM #1

        msg, st = tick(st, [ev(T0 + 5 * MIN, 2), ev(T0 + 6 * MIN, 3)], T0 + 6 * MIN)
        assert msg is None and st["pending_total"] == 2           # inside 15 min

        msg, st = tick(st, [ev(T0 + 10 * MIN, 4, name="jupyter-lab")], T0 + 14 * MIN)
        assert msg is None

        msg, st = tick(st, [], T0 + 15 * MIN)                     # window over → DM #2
        assert msg is not None
        assert "3 more processes stopped since the last message: python3 ×2, jupyter-lab ×1" in msg
        assert "(latest: jupyter-lab at" in msg
        assert st["dms_sent"] == 2 and st["pending_total"] == 0

        msg, st = tick(st, [ev(T0 + 20 * MIN, 5)], T0 + 20 * MIN)
        assert msg is None                                        # next wait is 1 h
        msg, st = tick(st, [], T0 + 15 * MIN + 59 * MIN)
        assert msg is None
        msg, st = tick(st, [], T0 + 15 * MIN + 60 * MIN)          # DM #3
        assert msg and "1 more process stopped since the last message: python3 ×1" in msg

        t3 = T0 + 75 * MIN
        _, st = tick(st, [ev(t3 + MIN, 6)], t3 + MIN)
        msg, st = tick(st, [], t3 + 239 * MIN)
        assert msg is None                                        # wait is now 4 h
        msg, st = tick(st, [], t3 + 240 * MIN)                    # DM #4
        assert msg is not None

        t4 = t3 + 240 * MIN
        _, st = tick(st, [ev(t4 + MIN, 7)], t4 + MIN)
        assert tick(st, [], t4 + 239 * MIN)[0] is None            # capped at 4 h
        assert tick(st, [], t4 + 240 * MIN)[0] is not None

    def test_no_dm_when_nothing_pending_even_after_window(self):
        _, st = tick(None, [ev(T0, 1)], T0)
        msg, st = tick(st, [], T0 + 5 * HOUR)
        assert msg is None and st["dms_sent"] == 1

    def test_backoff_resets_after_24h_without_kills(self):
        _, st = tick(None, [ev(T0, 1)], T0)
        _, st = tick(st, [ev(T0 + MIN, 2)], T0 + MIN)
        _, st = tick(st, [], T0 + 15 * MIN)                       # DM #2 → wait now 1 h
        assert st["dms_sent"] == 2

        _, st = tick(st, [], T0 + MIN + RESET)                    # 24 h since last kill
        assert st["dms_sent"] == 0

        msg, _ = tick(st, [ev(T0 + 25 * HOUR, 3)], T0 + 25 * HOUR)
        assert msg and msg.startswith(":warning: earlyoom stopped *python3* (pid 3")

    def test_reset_also_applies_when_new_kill_arrives_after_long_gap(self):
        _, st = tick(None, [ev(T0, 1)], T0)
        _, st = tick(st, [ev(T0 + MIN, 2)], T0 + MIN)
        _, st = tick(st, [], T0 + 15 * MIN)
        # Container was down for 30 h; the next kill is first-of-episode again.
        msg, _ = tick(st, [ev(T0 + 30 * HOUR, 3)], T0 + 30 * HOUR)
        assert msg and "earlyoom stopped *python3* (pid 3" in msg

    def test_sigterm_then_sigkill_same_pid_counts_once(self):
        events = [ev(T0, 42, sig="SIGTERM"), ev(T0 + 10, 42, sig="SIGKILL")]
        msg, st = tick(None, events, T0 + 20)
        assert "Also stopped" not in msg
        _, st2 = tick(st, [ev(T0 + 30, 42, sig="SIGKILL")], T0 + 30)   # next batch
        assert st2["pending_total"] == 0

    def test_backlog_older_than_max_age_is_ignored(self):
        msg, st = tick(None, [ev(T0 - 25 * HOUR, 1)], T0)
        assert msg is None and st["pending_total"] == 0

    def test_backlog_processed_on_start_uses_event_time(self):
        # Kill happened 3 h ago while the container was down.
        msg, _ = tick(None, [ev(T0 - 3 * HOUR, 9)], T0)
        assert msg and "at 2025-12-09 08:33 UTC" in msg

    def test_state_is_json_serialisable_and_input_not_mutated(self):
        _, st = tick(None, [ev(T0, 1)], T0)
        snapshot = json.dumps(st, sort_keys=True)
        tick(st, [ev(T0 + MIN, 2)], T0 + MIN)
        assert json.dumps(st, sort_keys=True) == snapshot
        json.loads(json.dumps(st))

    def test_tolerates_corrupt_or_foreign_state(self):
        msg, st = tick({"bogus": 1, "dms_sent": 0}, [ev(T0, 1)], T0)
        assert msg is not None and "bogus" not in st


class TestConfig:
    def test_default_backoff(self):
        assert ea.parse_backoff_minutes(None) == (900.0, 3600.0, 14400.0)
        assert ea.parse_backoff_minutes("") == (900.0, 3600.0, 14400.0)

    def test_custom_backoff(self):
        assert ea.parse_backoff_minutes("5, 30") == (300.0, 1800.0)

    @pytest.mark.parametrize("raw", ["abc", "5,-1", ",,"])
    def test_bad_backoff_falls_back(self, raw):
        assert ea.parse_backoff_minutes(raw) == (900.0, 3600.0, 14400.0)


# ── Spool + process_spool integration (real files, fake state store / Slack) ──

class _MemStore:
    def __init__(self):
        self.value = None

    def update(self, fn):
        new, result = fn(self.value)
        if new is not None:
            self.value = json.loads(json.dumps(new))   # round-trip like the JSON file
        return result


def _write_spool(d, lines):
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, "events.lock"), "a").close()
    with open(os.path.join(d, "events.log"), "a") as fh:
        fh.writelines(line + "\n" for line in lines)


class TestSpool:
    @pytest.fixture(autouse=True)
    def _any_uid(self, monkeypatch):
        # On the host the spool belongs to the gpumon system user; here it is
        # ours, whatever our uid is.
        monkeypatch.setattr(ea, "SYSTEM_UID_MAX", os.getuid() + 1)

    def test_untrusted_spool_dir_is_ignored(self, tmp_path, monkeypatch):
        d = str(tmp_path / "s")
        _write_spool(d, ["x"])
        os.chmod(d, 0o777)                                         # world-writable
        assert ea.drain_spool(d)[0] == []
        os.chmod(d, 0o755)
        monkeypatch.setattr(ea, "SYSTEM_UID_MAX", os.getuid())     # owned by a "regular" user
        assert ea.drain_spool(d)[0] == []
        monkeypatch.setattr(ea, "SYSTEM_UID_MAX", os.getuid() + 1)
        assert ea.drain_spool(d)[0] == ["x\n"]

    def test_missing_dir_or_lock_is_empty(self, tmp_path):
        assert ea.drain_spool(str(tmp_path / "nope"))[0] == []
        os.makedirs(tmp_path / "d")
        (tmp_path / "d" / "events.log").write_text("x\n")
        assert ea.drain_spool(str(tmp_path / "d"))[0] == []          # no lock → shipper never ran

    def test_drain_consumes_once_committed_and_never_creates_lock(self, tmp_path):
        d = str(tmp_path / "s")
        _write_spool(d, ["a", "b"])
        lines, commit = ea.drain_spool(d)
        assert lines == ["a\n", "b\n"]
        assert not os.path.exists(os.path.join(d, "events.log"))
        # Not committed (state save failed): the same lines come back, plus new ones.
        with open(os.path.join(d, "events.log"), "a") as fh:
            fh.write("c\n")
        lines, commit = ea.drain_spool(d)
        assert lines == ["a\n", "b\n", "c\n"]
        commit()
        assert ea.drain_spool(d)[0] == []

    def test_state_save_failure_keeps_kills_for_next_tick(self, tmp_path):
        d, store, sent = str(tmp_path / "s"), _MemStore(), []
        _write_spool(d, [f"{T0} h earlyoom[1]: sending SIGTERM to process 7 uid 0 \"python3\": badness 1, VmRSS 1 MiB"])
        ea.process_spool(T0, "b", lambda fn: None, sent.append, BACKOFF, RESET, spool_dir=d)   # save failed
        assert sent == []
        ea.process_spool(T0 + MIN, "b", store.update, lambda m: sent.append(m) or True, BACKOFF, RESET, spool_dir=d)
        assert len(sent) == 1 and store.value["dms_sent"] == 1
        assert ea.drain_spool(d)[0] == []

    def test_send_exception_still_saves_state(self, tmp_path):
        d, store = str(tmp_path / "s"), _MemStore()
        _write_spool(d, [f"{T0} h earlyoom[1]: sending SIGTERM to process 7 uid 0 \"python3\": badness 1, VmRSS 1 MiB"])

        def boom(_msg):
            raise ConnectionError("slack timeout")
        ea.process_spool(T0, "b", store.update, boom, BACKOFF, RESET, spool_dir=d)
        assert store.value["dms_sent"] == 1 and store.value["pending_total"] == 0
        assert ea.drain_spool(d)[0] == []

    def test_process_spool_end_to_end(self, tmp_path):
        d, store, sent = str(tmp_path / "s"), _MemStore(), []
        kill = f"{T0} host earlyoom[1]: sending SIGTERM to process 11 uid 1000 \"python3\": badness 9, VmRSS 4096 MiB"

        def send(msg):
            sent.append(msg)
            return True

        _write_spool(d, [kill])
        ea.process_spool(T0 + 30, "box-a", store.update, send, BACKOFF, RESET, spool_dir=d)
        assert len(sent) == 1 and "pid 11, 4.0 GiB RSS" in sent[0]

        _write_spool(d, [kill.replace("process 11", "process 12")])
        ea.process_spool(T0 + 60, "box-a", store.update, send, BACKOFF, RESET, spool_dir=d)
        assert len(sent) == 1                                      # suppressed
        ea.process_spool(T0 + 30 + 15 * MIN, "box-a", store.update, send, BACKOFF, RESET, spool_dir=d)
        assert len(sent) == 2 and "1 more process stopped" in sent[1]

    def test_failed_send_still_consumes_slot(self, tmp_path):
        d, store = str(tmp_path / "s"), _MemStore()
        _write_spool(d, [f"{T0} h earlyoom[1]: sending SIGTERM to process 1 uid 0 \"x\": badness 1, VmRSS 1 MiB"])
        calls = []
        ea.process_spool(T0, "b", store.update, lambda m: calls.append(m) or False, BACKOFF, RESET, spool_dir=d)
        ea.process_spool(T0 + MIN, "b", store.update, lambda m: calls.append(m) or False, BACKOFF, RESET, spool_dir=d)
        assert len(calls) == 1 and store.value["dms_sent"] == 1

    def test_dm_disabled_only_drains(self, tmp_path):
        d, store = str(tmp_path / "s"), _MemStore()
        _write_spool(d, [f"{T0} h earlyoom[1]: sending SIGTERM to process 1 uid 0 \"x\": badness 1, VmRSS 1 MiB"])
        events = ea.process_spool(T0, "b", store.update, None, BACKOFF, RESET, spool_dir=d)
        assert len(events) == 1 and store.value is None
        assert ea.drain_spool(d)[0] == []


def test_process_and_box_names_cannot_inject_slack_markup():
    st = ea.record_events(None, [ea.KillEvent(ts=T0, pid=1, name="<!channel>", signal="SIGTERM", rss_mib=1, avail_pct=2.0)], T0 + 1)
    msg, _ = ea.next_message(st, T0 + 1, "box <http://x|y> *b*")
    assert "<!channel>" not in msg and "&lt;!channel&gt;" in msg
    assert "<http" not in msg and "*b*" not in msg
