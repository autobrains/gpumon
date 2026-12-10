"""Behavioural tests for ensure_earlyoom.sh with stubbed host commands.

The script runs for real (bash), but systemctl / apt-get / earlyoom / aws /
curl are stubs that log their argv, and every host path is redirected under
GPUMON_EARLYOOM_TEST_ROOT. Run from the repo root:  python3 -m pytest tests/
"""
from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _stub(bindir: Path, name: str, body: str) -> None:
    p = bindir / name
    p.write_text("#!/bin/bash\n" + f'echo "{name} $*" >> "$STUB_LOG"\n' + textwrap.dedent(body))
    p.chmod(0o755)


@pytest.fixture
def host(tmp_path):
    """A fake host: repo copy, stub bin dir, fake root. Returns a runner."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for f in ("ensure_earlyoom.sh", "earlyoom_events.sh"):
        shutil.copy2(REPO / f, repo / f)
    root = tmp_path / "root"
    for d in ("etc/default", "etc/systemd/system", "usr/local/sbin", "var/lib"):
        (root / d).mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    log = tmp_path / "calls.log"

    # `earlyoom` is absent from PATH until apt-get "installs" it (symlink).
    _stub(bindir, "earlyoom.real", 'echo "earlyoom v1.6.2"\n')
    _stub(bindir, "apt-get", textwrap.dedent(f"""\
        case "$*" in *install*) [ -f "$STUB_STATE/apt_fails" ] && exit 100
          touch "$STUB_STATE/installed"; ln -sf {bindir}/earlyoom.real {bindir}/earlyoom;; esac
        """))
    _stub(bindir, "systemctl", """\
        case "$1" in
          list-unit-files) [ -f "$STUB_STATE/installed" ] && echo "$2 enabled enabled";;
          is-active) [ -f "$STUB_STATE/active.$3" ] || exit 3;;
          is-enabled) [ -f "$STUB_STATE/enabled.$3" ] || exit 1;;
          restart) touch "$STUB_STATE/active.$2";;
          enable) for u in "$@"; do case "$u" in *.service|*.timer) touch "$STUB_STATE/enabled.$u";
                  [ "$2" = "--now" ] && touch "$STUB_STATE/active.$u";; esac; done;;
          disable) for u in "$@"; do rm -f "$STUB_STATE/active.$u" "$STUB_STATE/enabled.$u"; done;;
        esac
        exit 0
        """)
    _stub(bindir, "curl", 'case "$*" in *region*) echo eu-west-1;; *instance-id*) echo i-0123456789abcdef0;; *) echo tok;; esac\n')
    _stub(bindir, "aws", 'if [ -f "$STUB_STATE/tag" ]; then cat "$STUB_STATE/tag"; else echo None; fi\n')

    def run(env_file: str | None = None, extra_env: dict | None = None):
        if env_file is not None:
            (repo / ".env").write_text(env_file)
        log.write_text("")
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "STUB_LOG": str(log),
            "STUB_STATE": str(state),
            "GPUMON_EARLYOOM_TEST_ROOT": str(root),
            "HOME": str(tmp_path),
            **(extra_env or {}),
        }
        res = subprocess.run(["bash", str(repo / "ensure_earlyoom.sh")], env=env,
                             capture_output=True, text=True, timeout=60)
        calls = log.read_text().splitlines()
        return res, calls

    run.root, run.state, run.repo = root, state, repo
    return run


def _earlyoom_args(root: Path) -> list[str]:
    """Split EARLYOOM_ARGS the way systemd's $VAR / sh would (quotes honoured)."""
    text = (root / "etc/default/gpumon-earlyoom").read_text()
    m = re.search(r'^EARLYOOM_ARGS="(.*)"$', text, re.M)
    assert m, text
    return shlex.split(m.group(1))


def test_fresh_install_configures_and_starts(host):
    res, calls = host()
    assert res.returncode == 0, res.stderr
    assert any(c.startswith("apt-get") and "install" in c for c in calls)
    assert "systemctl restart earlyoom.service" in calls
    assert any("enable --now gpumon-earlyoom-events.timer" in c for c in calls)
    unit = (host.root / "etc/systemd/system/gpumon-earlyoom-events.service").read_text()
    assert "User=gpumon" in unit and "SupplementaryGroups=systemd-journal" in unit
    assert (host.root / "usr/local/sbin/gpumon-earlyoom-events.sh").exists()
    # Args go in our own env file + a drop-in; the package conffile is untouched.
    dropin = (host.root / "etc/systemd/system/earlyoom.service.d/gpumon.conf").read_text()
    assert "[Service]" in dropin and "EnvironmentFile=-/etc/default/gpumon-earlyoom" in dropin
    assert not (host.root / "etc/default/earlyoom").exists()
    assert "systemctl daemon-reload" in calls

    args = _earlyoom_args(host.root)
    assert args[:4] == ["-r", "3600", "-m", "4,2"]
    avoid = re.compile(args[args.index("--avoid") + 1])
    prefer = re.compile(args[args.index("--prefer") + 1])
    for comm in ("sshd", "systemd", "systemd-journal", "amazon-ssm-agen", "ssm-agent-worke",
                 "ssm-session-wor", "dockerd", "containerd", "containerd-shim", "snapd",
                 "nvidia-persiste"):
        assert avoid.search(comm), comm
    for comm in ("python3", "python", "python3.10", "pt_main_thread", "torchrun",
                 "jupyter-lab", "jupyter-noteboo"):
        assert prefer.search(comm), comm
        assert not avoid.search(comm), comm
    for comm in ("java", "mysshd-helper", "my-python3"):
        assert not prefer.search(comm) and not avoid.search(comm), comm


def test_second_run_is_a_noop(host):
    host()
    res, calls = host()
    assert res.returncode == 0
    assert "already configured and running" in res.stdout
    assert not any(c.startswith(("apt-get", "systemctl restart", "systemctl daemon-reload")) for c in calls)


def test_restarts_when_service_found_stopped(host):
    host()
    (host.state / "active.earlyoom.service").unlink()
    _, calls = host()
    assert "systemctl restart earlyoom.service" in calls


def test_env_args_override_and_change_triggers_restart(host):
    host()
    res, calls = host("GPUMON_EARLYOOM_ARGS='-r 60 -m 6,3'  # bigger margin\n")
    assert _earlyoom_args(host.root) == ["-r", "60", "-m", "6,3"]
    assert "systemctl restart earlyoom.service" in calls


@pytest.mark.parametrize("env_file,tag", [
    ("GPUMON_EARLYOOM=off\n", None),
    ("GPUMON_EARLYOOM=false   # inline comment\n", None),
    ("GPUMON_EARLYOOM=on\n", "OFF"),        # tag wins over .env
])
def test_disable_knob(host, env_file, tag):
    host()                                  # first enabled
    if tag:
        (host.state / "tag").write_text(tag + "\n")
    res, calls = host(env_file)
    assert res.returncode == 0
    assert "systemctl disable --now earlyoom.service" in calls
    assert "systemctl disable --now gpumon-earlyoom-events.timer" in calls
    assert "systemctl restart earlyoom.service" not in calls


def test_tag_can_enable_over_env_off(host):
    (host.state / "tag").write_text("on\n")
    res, calls = host("GPUMON_EARLYOOM=off\n")
    assert "systemctl restart earlyoom.service" in calls


def test_install_failure_is_non_fatal_and_throttled(host):
    (host.state / "apt_fails").touch()
    res, calls = host()
    assert res.returncode == 0
    assert "apt could not install earlyoom" in res.stdout
    assert not (host.root / "etc/default/gpumon-earlyoom").exists()
    res, calls = host()
    assert res.returncode == 0
    assert "last attempt failed" in res.stdout
    assert not any(c.startswith("apt-get") for c in calls)


def test_no_package_manager_is_non_fatal(host, tmp_path):
    bindir = tmp_path / "bin"
    (bindir / "apt-get").unlink()
    if shutil.which("dnf", path="/usr/bin:/bin") or shutil.which("yum", path="/usr/bin:/bin"):
        pytest.skip("host has dnf/yum")
    res, _ = host()
    assert res.returncode == 0
    assert "no supported package manager" in res.stdout


def test_retry_now_bypasses_install_throttle(host):
    (host.state / "apt_fails").touch()
    host()
    (host.state / "apt_fails").unlink()
    _, calls = host()
    assert not any(c.startswith("apt-get") for c in calls)      # throttled
    res, calls = host(extra_env={"GPUMON_EARLYOOM_RETRY_NOW": "1"})
    assert any(c.startswith("apt-get") for c in calls)
    assert "systemctl restart earlyoom.service" in calls


def test_override_with_quote_or_backslash_is_refused(host):
    res, _ = host('GPUMON_EARLYOOM_ARGS=-m 5,3 --avoid "^x$"\n')
    assert res.returncode == 0
    assert "contains a double quote or backslash" in res.stdout
    assert _earlyoom_args(host.root)[:4] == ["-r", "3600", "-m", "4,2"]
    res, _ = host("GPUMON_EARLYOOM_ARGS=-m 5,3 --avoid ^a\\b$\n")
    assert "contains a double quote or backslash" in res.stdout
    res, _ = host("GPUMON_EARLYOOM_ARGS=-m 5,3\n")
    assert _earlyoom_args(host.root) == ["-m", "5,3"]
