# earlyoom kill notifications for hostmon.py — (c) Autobrains LTD
#
# earlyoom (installed on the HOST by ensure_earlyoom.sh) stops the biggest
# process when RAM is nearly exhausted, so a box without swap stays reachable
# instead of thrashing into a 30-minute lockup. The host-side shipper
# (earlyoom_events.sh, systemd timer) copies earlyoom's journal lines into
# /tmp/gpumon-earlyoom/events.log; this module drains that spool, turns the
# lines into kill events, and decides when to DM the box owner:
#
#   * first kill on a box            → DM right away, with details;
#   * further kills                  → batched behind an escalating backoff
#                                      (default 15 min → 1 h → 4 h, capped),
#                                      then ONE summary DM ("N more processes
#                                      stopped since the last message: ...");
#   * 24 h with no kills             → backoff resets.
#
# The decision logic is pure (dict in → dict out, no I/O) so it is unit-tested
# in tests/test_earlyoom_alerts.py. State lives under the "earlyoom" key of the
# shared alert-state file (mon_utils.update_alert_state), i.e. on the host's
# /tmp, so it survives container restarts. Standard library only.

from __future__ import annotations

import fcntl
import os
import re
import stat
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

SPOOL_DIR = "/tmp/gpumon-earlyoom"
STATE_KEY = "earlyoom"

DEFAULT_BACKOFF_MINUTES: tuple[float, ...] = (15, 60, 240)
DEFAULT_RESET_HOURS = 24.0
MAX_EVENT_AGE_SEC = 24 * 3600   # ignore older journal history (first run dumps it all)
DEDUPE_WINDOW_SEC = 600         # SIGTERM then SIGKILL of the same pid = one kill
MEM_CONTEXT_SEC = 10            # "mem avail" line must precede the kill this closely
MAX_RECENT_PIDS = 200
SYSTEM_UID_MAX = 1000           # spool dir must be owned by a system user (gpumon)

# journalctl --output=short-unix: "<epoch.usec> <host> <ident>[<pid>]: <message>"
_LINE_RE = re.compile(r"^(?P<ts>\d+(?:\.\d+)?)\s+\S+\s+[^:\s]+:\s?(?P<msg>.*)$")
# 1.3:   "mem avail: 5259 MiB (67 %), swap free: ..."
# 1.6+:  "mem avail:   123 of 63000 MiB ( 0.20%), swap free: ..."
_MEM_RE = re.compile(r"mem avail:\s*\d+(?:\s+of\s+\d+)?\s*MiB\s*\(\s*(?P<pct>\d+(?:\.\d+)?)\s*%\)")
# 1.3:   'sending SIGTERM to process 42 "python3": badness 900, VmRSS 5000 MiB'
# 1.6/7: 'sending SIGTERM to process 42 uid 1000 "python3": badness 900, VmRSS 5000 MiB'
# 1.8+:  'sending SIGTERM to process 42 uid 1000 "python3": oom_score 900, VmRSS 5000 MiB, cmdline "..."'
_KILL_RE = re.compile(
    r'sending (?P<sig>SIG[A-Z]+) to process (?P<pid>\d+)(?: uid \d+)? "(?P<name>[^"]*)"'
    r"(?:[^,]*, (?:oom_score_adj -?\d+, )?VmRSS (?P<rss>\d+) MiB)?"
)


@dataclass(frozen=True)
class KillEvent:
    ts: float
    signal: str
    pid: int
    name: str
    rss_mib: int | None
    avail_pct: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> KillEvent:
        return KillEvent(
            ts=float(d["ts"]), signal=str(d["signal"]), pid=int(d["pid"]), name=str(d["name"]),
            rss_mib=None if d.get("rss_mib") is None else int(d["rss_mib"]),
            avail_pct=None if d.get("avail_pct") is None else float(d["avail_pct"]),
        )


# ── Parsing ───────────────────────────────────────────────────────────────────

def parse_journal_lines(lines: Iterable[str]) -> list[KillEvent]:
    """Turn shipped journal lines into kill events (one per "sending SIG…" line)."""
    events: list[KillEvent] = []
    last_mem: tuple[float, float] | None = None
    for raw in lines:
        m = _LINE_RE.match(raw.strip())
        if not m:
            continue
        ts, msg = float(m.group("ts")), m.group("msg")
        mem = _MEM_RE.search(msg)
        if mem:
            last_mem = (ts, float(mem.group("pct")))
            continue
        kill = _KILL_RE.search(msg)
        if not kill:
            continue
        avail = last_mem[1] if last_mem and 0 <= ts - last_mem[0] <= MEM_CONTEXT_SEC else None
        events.append(KillEvent(
            ts=ts,
            signal=kill.group("sig"),
            pid=int(kill.group("pid")),
            name=kill.group("name") or "unknown",
            rss_mib=int(kill.group("rss")) if kill.group("rss") else None,
            avail_pct=avail,
        ))
    return events


# ── Pure backoff / summary state machine ──────────────────────────────────────

def _empty_state() -> dict[str, Any]:
    return {
        "dms_sent": 0,        # DMs sent in the current episode (0 = next kill DMs at once)
        "last_dm_ts": 0.0,
        "last_kill_ts": 0.0,
        "pending_total": 0,   # kills not yet reported
        "pending_by_name": {},
        "pending_first": None,
        "pending_last": None,
        "recent_pids": {},    # pid -> ts, for SIGTERM→SIGKILL de-duplication
    }


def _normalise(state: dict[str, Any] | None) -> dict[str, Any]:
    base = _empty_state()
    if state:
        base.update({k: v for k, v in state.items() if k in base})
    base["pending_by_name"] = dict(base["pending_by_name"] or {})
    base["recent_pids"] = dict(base["recent_pids"] or {})
    return base


def record_events(
    state: dict[str, Any] | None,
    events: Iterable[KillEvent],
    now: float,
    reset_after_sec: float = DEFAULT_RESET_HOURS * 3600,
    max_age_sec: float = MAX_EVENT_AGE_SEC,
    dedupe_sec: float = DEDUPE_WINDOW_SEC,
) -> dict[str, Any]:
    """Return a new state with ``events`` added to the pending (unreported) set."""
    st = _normalise(state)
    recent: dict[str, float] = st["recent_pids"]
    by_name: dict[str, int] = st["pending_by_name"]
    for ev in sorted(events, key=lambda e: e.ts):
        if now - ev.ts > max_age_sec:
            continue
        prev = recent.get(str(ev.pid))
        if prev is not None and 0 <= ev.ts - prev <= dedupe_sec:
            continue   # same process escalated SIGTERM → SIGKILL
        recent[str(ev.pid)] = ev.ts
        if (st["last_kill_ts"] and ev.ts - st["last_kill_ts"] >= reset_after_sec
                and st["pending_total"] == 0):
            st["dms_sent"] = 0
        st["last_kill_ts"] = max(st["last_kill_ts"], ev.ts)
        st["pending_total"] += 1
        by_name[ev.name] = by_name.get(ev.name, 0) + 1
        if st["pending_first"] is None:
            st["pending_first"] = ev.to_dict()
        st["pending_last"] = ev.to_dict()
    st["recent_pids"] = dict(
        sorted(((p, t) for p, t in recent.items() if now - t <= max(dedupe_sec, 3600)),
               key=lambda kv: kv[1])[-MAX_RECENT_PIDS:]
    )
    return st


def _fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _fmt_rss(rss_mib: int | None) -> str:
    if rss_mib is None:
        return ""
    return f", {rss_mib / 1024:.1f} GiB RSS" if rss_mib >= 1024 else f", {rss_mib} MiB RSS"


def _safe(name: str) -> str:
    """A process name is user-controlled (any user can rename a process): escape
    Slack's control characters and drop formatting marks, so it can't mention
    @channel, inject a link, or break the message's own formatting."""
    out = name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return "".join(c for c in out if c not in "*_~`") or "?"


def _fmt_counts(by_name: dict[str, int]) -> str:
    items = sorted(by_name.items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"{_safe(name)} ×{n}" for name, n in items)


def first_kill_message(st: dict[str, Any], box: str) -> str:
    ev = KillEvent.from_dict(st["pending_first"])
    why = (f"because RAM was nearly full ({ev.avail_pct:.1f}% available)"
           if ev.avail_pct is not None else "because RAM was nearly full")
    msg = (f":warning: earlyoom stopped *{_safe(ev.name)}* (pid {ev.pid}{_fmt_rss(ev.rss_mib)}) "
           f"on *{_safe(box)}* at {_fmt_time(ev.ts)} {why}, to keep the box reachable.")
    others = dict(st["pending_by_name"])
    others[ev.name] = others.get(ev.name, 0) - 1
    others = {k: v for k, v in others.items() if v > 0}
    if others:
        n = sum(others.values())
        msg += f" Also stopped since: {n} more ({_fmt_counts(others)})."
    msg += (" If this was your job, it needs more RAM than this box has — reduce its memory "
            "use or move to a larger instance.")
    return msg


def summary_message(st: dict[str, Any], box: str) -> str:
    n = st["pending_total"]
    last = KillEvent.from_dict(st["pending_last"])
    noun = "process" if n == 1 else "processes"
    return (f":warning: earlyoom on *{_safe(box)}*: {n} more {noun} stopped since the last message: "
            f"{_fmt_counts(st['pending_by_name'])} (latest: {_safe(last.name)} at {_fmt_time(last.ts)}). "
            f"RAM keeps running out; earlyoom stops the biggest process to keep the box reachable.")


def next_message(
    state: dict[str, Any] | None,
    now: float,
    box: str,
    backoff_sec: tuple[float, ...] = tuple(m * 60 for m in DEFAULT_BACKOFF_MINUTES),
    reset_after_sec: float = DEFAULT_RESET_HOURS * 3600,
) -> tuple[str | None, dict[str, Any]]:
    """Decide whether a DM is due now.

    Returns ``(message, new_state)``; persist ``new_state`` either way (with
    no message due it may still differ, e.g. a backoff reset).
    """
    st = _normalise(state)
    if st["pending_total"] == 0:
        if st["dms_sent"] and st["last_kill_ts"] and now - st["last_kill_ts"] >= reset_after_sec:
            st["dms_sent"] = 0
        return None, st
    if st["dms_sent"] == 0:
        msg = first_kill_message(st, box)
    else:
        wait = backoff_sec[min(st["dms_sent"] - 1, len(backoff_sec) - 1)] if backoff_sec else 0
        if now - st["last_dm_ts"] < wait:
            return None, st
        msg = summary_message(st, box)
    st["dms_sent"] += 1
    st["last_dm_ts"] = now
    st["pending_total"] = 0
    st["pending_by_name"] = {}
    st["pending_first"] = None
    st["pending_last"] = None
    return msg, st


# ── Config ────────────────────────────────────────────────────────────────────

def parse_backoff_minutes(raw: str | None) -> tuple[float, ...]:
    """"15,60,240" → seconds. Falls back to the default on any bad value."""
    if not raw or not raw.strip():
        return tuple(m * 60 for m in DEFAULT_BACKOFF_MINUTES)
    try:
        vals = tuple(float(x) * 60 for x in raw.split(",") if x.strip())
    except ValueError:
        vals = ()
    if not vals or any(v < 0 for v in vals):
        print(f"earlyoom: bad GPUMON_EARLYOOM_DM_BACKOFF_MINUTES={raw!r}, using default")
        return tuple(m * 60 for m in DEFAULT_BACKOFF_MINUTES)
    return vals


# ── Spool I/O ─────────────────────────────────────────────────────────────────

def _trusted_spool_dir(st: os.stat_result) -> bool:
    """The shipper runs as the `gpumon` *system* user (uid < 1000) and keeps the
    dir 0755. Anything else in world-writable /tmp may be a regular user trying
    to fake kill reports, so it is ignored."""
    return (stat.S_ISDIR(st.st_mode)
            and st.st_uid < SYSTEM_UID_MAX
            and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def drain_spool(spool_dir: str = SPOOL_DIR) -> tuple[list[str], Callable[[], None]]:
    """Take every line the host shipper has written so far.

    Returns ``(lines, commit)``. Lines move (under the shipper's flock, so none
    is lost or read twice by the shipper) from events.log into events.draining,
    which is only deleted by ``commit()`` — call it once the kills are recorded
    in the alert state. If recording fails, the next tick reads them again
    (record_events de-duplicates by pid, so a re-read never double-counts).
    The lock file is opened read-only and never created here: it must stay
    owned by the host's gpumon user (see earlyoom_events.sh).
    """
    def _noop() -> None:
        return None

    lock_path = os.path.join(spool_dir, "events.lock")
    log_path = os.path.join(spool_dir, "events.log")
    draining = os.path.join(spool_dir, "events.draining")
    try:
        st = os.lstat(spool_dir)
    except FileNotFoundError:
        return [], _noop   # shipper never ran: earlyoom disabled / not installed yet
    if not _trusted_spool_dir(st):
        print(f"earlyoom: ignoring {spool_dir} (not a system-owned, non-writable-by-others dir)")
        return [], _noop
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except FileNotFoundError:
        return [], _noop
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        lines: list[str] = []
        for path in (draining, log_path):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    lines.extend(fh.readlines())
            except FileNotFoundError:
                pass
        if os.path.exists(log_path):
            if os.path.exists(draining):
                with open(draining, "w", encoding="utf-8") as fh:
                    fh.writelines(lines)
                os.remove(log_path)
            else:
                os.rename(log_path, draining)
    finally:
        os.close(fd)

    def commit() -> None:
        try:
            os.remove(draining)
        except FileNotFoundError:
            pass

    return lines, (commit if lines else _noop)


def process_spool(
    now: float,
    box: str,
    update_state: Callable[[Callable[[dict[str, Any] | None], tuple[dict[str, Any], Any]]], Any],
    send: Callable[[str], bool] | None,
    backoff_sec: tuple[float, ...],
    reset_after_sec: float,
    spool_dir: str = SPOOL_DIR,
) -> list[KillEvent]:
    """One hostmon tick: drain the spool, record kills, DM the owner if due.

    ``update_state(fn)`` must run ``fn(old_substate) -> (new_substate, result)``
    under the shared alert-state lock and return ``result``. With ``send=None``
    (DMs off) kills are only logged. Returns the newly drained events.
    """
    lines, commit = drain_spool(spool_dir)
    events = parse_journal_lines(lines)
    for ev in events:
        print(f"earlyoom: {ev.signal} -> {ev.name} pid={ev.pid} rss_mib={ev.rss_mib} "
              f"avail_pct={ev.avail_pct} at {_fmt_time(ev.ts)}")
    if send is None:
        commit()
        return events

    def _apply(old: dict[str, Any] | None) -> tuple[dict[str, Any], tuple[bool, str | None]]:
        recorded = record_events(old, events, now, reset_after_sec=reset_after_sec)
        msg, after = next_message(recorded, now, box, backoff_sec, reset_after_sec)
        return after, (True, msg)

    # The state (kills recorded, DM slot taken) is saved BEFORE the Slack call,
    # which runs outside the shared alert-state lock so a slow Slack can't stall
    # the other alert paths. Like the disk alert, a failed send still consumes
    # the slot: retrying every tick against an unknown Employee tag or a Slack
    # outage would just hammer the API.
    saved = update_state(_apply)
    if not saved:
        print("earlyoom: alert state not saved — kills kept for the next tick")
        return events
    commit()
    _, msg = saved
    if msg is not None:
        try:
            ok = send(msg)
        except Exception as exc:  # noqa: BLE001 — network errors etc.: never lose the tick
            print(f"earlyoom: owner DM failed: {exc}")
            ok = False
        if not ok:
            print("earlyoom: owner DM could not be delivered")
    return events
