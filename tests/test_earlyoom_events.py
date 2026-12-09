"""earlyoom_events.sh (host shipper) with stubbed journalctl/flock.

Run from the repo root:  python3 -m pytest tests/
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

JOURNAL = """\
1765280000.000001 h earlyoom[1]: earlyoom v1.6.2
1765280000.000002 h earlyoom[1]: mem avail:  2410 of 63980 MiB ( 3.77%), swap free: 0 of 0 MiB ( 0.00%)
1765280000.000003 h earlyoom[1]: low memory! at or below SIGTERM limits: mem  4.00%, swap 10.00%
1765280000.000004 h earlyoom[1]: sending SIGTERM to process 42 uid 1000 "python3": badness 9, VmRSS 5 MiB
1765280000.000005 h earlyoom[1]: process 42 exited after 0.2 seconds
"""


def _run(tmp_path, journal_text):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (tmp_path / "journal.txt").write_text(journal_text)
    jc = bindir / "journalctl"
    jc.write_text(f'#!/bin/bash\necho "$*" >> {tmp_path}/jc.args\ncat {tmp_path}/journal.txt\n')
    fl = bindir / "flock"
    fl.write_text("#!/bin/bash\nexit 0\n")
    for p in (jc, fl):
        p.chmod(0o755)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "GPUMON_EARLYOOM_SPOOL_DIR": str(tmp_path / "spool"),
        "STATE_DIRECTORY": str(tmp_path / "state"),
    }
    return subprocess.run(["bash", str(REPO / "earlyoom_events.sh")], env=env,
                          capture_output=True, text=True, timeout=30)


def test_ships_only_kill_and_mem_lines_and_appends(tmp_path):
    assert _run(tmp_path, JOURNAL).returncode == 0
    log = tmp_path / "spool" / "events.log"
    lines = log.read_text().splitlines()
    assert len(lines) == 2
    assert "mem avail:" in lines[0] and "sending SIGTERM to process 42" in lines[1]
    assert (tmp_path / "spool" / "events.lock").exists()
    args = (tmp_path / "jc.args").read_text()
    assert "--unit=earlyoom.service" in args and f"--cursor-file={tmp_path}/state/journal.cursor" in args

    _run(tmp_path, JOURNAL)
    assert len(log.read_text().splitlines()) == 4    # appended, not overwritten


def test_nothing_to_ship_creates_no_spool_file(tmp_path):
    assert _run(tmp_path, "1765280000.0 h earlyoom[1]: earlyoom v1.6.2\n").returncode == 0
    assert not (tmp_path / "spool" / "events.log").exists()
