"""Compare the process and its cgroup through the same diagnostic request."""

from pathlib import Path

import pytest

from test.test_web import cfg, client

__all__ = ["cfg", "client"]


@pytest.fixture
def group(tmp_path, monkeypatch):
    """Stand in for procfs and a mounted memory controller, even on macOS."""
    proc = tmp_path / "proc"
    proc.mkdir()
    read = Path.read_text

    def read_text(path, *args, **kwargs):
        if path.parent == Path("/proc/self"):
            path = proc / path.name
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    mount = tmp_path / "cgroup"
    mount.mkdir()
    (proc / "cgroup").write_text("0::/\n")
    (proc / "mountinfo").write_text(f"1 2 0:3 / {mount} ro - cgroup2 cgroup rw\n")
    return mount


def test_container_totals_and_file_cache_are_separate_from_process_rss(client, group):
    (group / "memory.current").write_text("1500000000\n")
    (group / "memory.peak").write_text("1700000000\n")
    (group / "memory.max").write_text("max\n")
    (group / "memory.swap.current").write_text("0\n")
    (group / "memory.stat").write_text(
        "file 900000000\nanon 520000000\nkernel 80000000\nshmem 15000000\n"
        "inactive_file 600000000\nactive_file 285000000\nfile_mapped 20000000\n"
    )
    data = client.get("/debug/memory").json()
    assert "rss_mb" in data and "container" in data
    assert data["container"] == {
        "cgroup_version": 2,
        "current_mb": 1500.0,
        "peak_mb": 1700.0,
        "limit_mb": None,
        "swap_mb": 0.0,
        "anon_mb": 520.0,
        "kernel_mb": 80.0,
        "file_cache_mb": 900.0,
        "shmem_mb": 15.0,
        "active_file_mb": 285.0,
        "inactive_file_mb": 600.0,
        "working_set_mb": 900.0,
    }


def test_nested_group_does_not_report_the_host_even_when_counters_are_missing(client, group):
    (group.parent / "proc/cgroup").write_text("0::/docker/service\n")
    (group / "memory.current").write_text("24000000000")
    local = group / "docker/service"
    local.mkdir(parents=True)
    (local / "memory.current").write_text("123456789")
    (local / "memory.max").write_text("2147483648")
    (local / "memory.stat").write_text("anon malformed\nfile 10000000\nother\n")
    container = client.get("/debug/memory").json()["container"]
    assert container["current_mb"] == 123.5
    assert container["limit_mb"] == 2147.5
    assert container["file_cache_mb"] == 10
    assert container["anon_mb"] is container["working_set_mb"] is container["peak_mb"] is None
    (local / "memory.stat").unlink()
    container = client.get("/debug/memory").json()["container"]
    assert container["current_mb"] == 123.5
    assert container["file_cache_mb"] is None
    (local / "memory.stat").write_text("inactive_file 200000000")
    assert client.get("/debug/memory").json()["container"]["working_set_mb"] is None
    (local / "memory.current").write_text("unavailable")
    assert client.get("/debug/memory").json()["container"] is None


def test_v1_uses_the_memory_mount_and_hierarchical_counters(client, group):
    proc = group.parent / "proc"
    (proc / "cgroup").write_text("0::/other\n5:memory:/docker/id\n")
    (proc / "mountinfo").write_text(
        f"1 2 0:3 / {group} ro - cgroup2 cgroup rw\n"
        f"4 2 0:6 /docker/id {group}/memory ro - cgroup cgroup rw,memory\n"
    )
    memory = group / "memory"
    memory.mkdir()
    (memory / "memory.usage_in_bytes").write_text("1500000000")
    (memory / "memory.limit_in_bytes").write_text("9223372036854771712")
    (memory / "memory.stat").write_text(
        "cache 10\nrss 20\ntotal_cache 900000000\ntotal_rss 530000000\n"
        "total_inactive_file 400000000\ntotal_swap 1000000\n"
    )
    container = client.get("/debug/memory").json()["container"]
    assert container["cgroup_version"] == 1
    assert container["current_mb"] == 1500
    assert container["file_cache_mb"] == 900
    assert container["anon_mb"] == 530
    assert container["working_set_mb"] == 1100
    assert container["swap_mb"] == 1
    assert container["limit_mb"] is None


@pytest.mark.parametrize("membership", ["", "0::/missing", "0::/../other", "malformed"])
def test_unavailable_cgroup_does_not_break_memory_diagnostics(client, group, membership):
    (group.parent / "proc/cgroup").write_text(membership)
    (group / "memory.current").write_text("24000000000")
    data = client.get("/debug/memory").json()
    assert "rss_mb" in data
    assert data["container"] is None
