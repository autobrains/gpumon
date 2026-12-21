"""hostmon reads the host's "/" through a bind-mounted probe file, not the
container's own "/" (Docker's storage), and DMs about either disk when low.

Moritz's box, 2026-12-21: Docker's data-root was /data/docker, so the old
reading was /data at 89% while "/" was 34%, and Buffet grew the root volume.
"""
from __future__ import annotations

import importlib
import os
import sys
import types
from types import SimpleNamespace

import pytest


@pytest.fixture
def hostmon(monkeypatch):
    for name in ("boto3", "psutil"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules.pop("hostmon", None)
    sys.modules.pop("mon_utils", None)
    return importlib.import_module("hostmon")


GIB_BLOCKS_48 = 48 * 262144   # 4 KiB blocks
GIB_BLOCKS_400 = 400 * 262144


def _fs(monkeypatch, hostmon, *, mounted: bool, probe_blocks: int, root_blocks: int, probe_files: int = 3_200_000, root_files: int = 3_200_000):
    monkeypatch.setattr(hostmon.os.path, "ismount", lambda p: mounted and p == "/probe")
    vfs = {
        "/probe": SimpleNamespace(f_frsize=4096, f_blocks=probe_blocks, f_files=probe_files),
        "/": SimpleNamespace(f_frsize=4096, f_blocks=root_blocks, f_files=root_files),
    }
    monkeypatch.setattr(hostmon.os, "statvfs", lambda p: vfs[p])


def test_probe_on_another_disk_reads_root_there_and_docker_at_container_root(hostmon, monkeypatch):
    # Moritz's box: "/" 91 GiB, Docker on /data 400 GiB.
    _fs(monkeypatch, hostmon, mounted=True, probe_blocks=GIB_BLOCKS_48, root_blocks=GIB_BLOCKS_400, root_files=26_000_000)
    assert hostmon.disk_paths("/probe") == ("/probe", "/")


def test_docker_on_the_root_disk_is_one_disk_although_st_dev_differs(hostmon, monkeypatch):
    # Paul's box: Docker in /var/lib/docker; the overlay has its own st_dev but the same sizes.
    _fs(monkeypatch, hostmon, mounted=True, probe_blocks=GIB_BLOCKS_48, root_blocks=GIB_BLOCKS_48)
    monkeypatch.setattr(hostmon.os, "stat", lambda p: SimpleNamespace(st_dev={"/probe": 2, "/": 77}[p]))
    assert hostmon.disk_paths("/probe") == ("/probe", None)


def test_same_size_disks_with_different_inode_counts_are_two_disks(hostmon, monkeypatch):
    _fs(monkeypatch, hostmon, mounted=True, probe_blocks=GIB_BLOCKS_48, root_blocks=GIB_BLOCKS_48, root_files=1_000_000)
    assert hostmon.disk_paths("/probe") == ("/probe", "/")


def test_no_probe_mount_falls_back_to_the_container_root(hostmon, monkeypatch):
    _fs(monkeypatch, hostmon, mounted=False, probe_blocks=GIB_BLOCKS_48, root_blocks=GIB_BLOCKS_400)
    assert hostmon.disk_paths("/probe") == ("/", None)


def test_unreadable_probe_counts_as_another_disk(hostmon, monkeypatch):
    monkeypatch.setattr(hostmon.os, "statvfs", lambda p: (_ for _ in ()).throw(OSError("gone")))
    assert hostmon.same_filesystem("/probe", "/") is False


def test_read_disk_uses_the_given_path(hostmon, monkeypatch):
    seen = []
    def usage(p):
        seen.append(p)
        return SimpleNamespace(free=59 * 1024 ** 3, percent=34.0)
    monkeypatch.setattr(hostmon.psutil, "disk_usage", usage, raising=False)
    r = hostmon.read_disk("/probe")
    assert seen == ["/probe"]
    assert (r.free_pct, r.free_gb) == (66.0, 59.0)


def test_alerts_root_full(hostmon):
    root = hostmon.DiskReading(free_bytes=4 * 1024 ** 3, free_pct=4.5)
    [(key, text)] = hostmon.disk_alerts("box-1", root, None, 10.0)
    assert key == "disk_alert"
    assert "4.5% free on /" in text and "4.0 GB remaining" in text


def test_alerts_docker_disk_full_while_root_is_fine(hostmon):
    root = hostmon.DiskReading(free_bytes=59 * 1024 ** 3, free_pct=66.0)
    docker = hostmon.DiskReading(free_bytes=22 * 1024 ** 3, free_pct=5.0)
    [(key, text)] = hostmon.disk_alerts("box-1", root, docker, 10.0)
    assert key == "docker_disk_alert"
    assert "Docker's disk" in text and "22.0 GB remaining" in text


def test_alerts_both_and_none(hostmon):
    low = hostmon.DiskReading(free_bytes=1 * 1024 ** 3, free_pct=1.0)
    ok = hostmon.DiskReading(free_bytes=100 * 1024 ** 3, free_pct=50.0)
    assert [k for k, _ in hostmon.disk_alerts("b", low, low, 10.0)] == ["disk_alert", "docker_disk_alert"]
    assert hostmon.disk_alerts("b", ok, ok, 10.0) == []


def test_compose_files_mount_the_probe_read_only():
    root = os.path.join(os.path.dirname(__file__), "..")
    for f in ("docker-compose.yml", "docker-compose.cpu.yml"):
        assert "- /etc/hostname:/hostfs/root-probe:ro" in open(os.path.join(root, f)).read(), f
