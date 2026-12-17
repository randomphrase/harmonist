"""Read the server's Linux memory cgroup on demand for /debug/memory."""

import re
from pathlib import Path


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        # procfs, the controller and individual counters are all optional.
        # An empty read gives a null measurement, distinct from a measured 0.
        return ""


def _mount_path(field: str) -> Path:
    """mountinfo escapes whitespace and backslashes with octal codes."""
    return Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field))


def _location() -> tuple[int, Path] | None:
    """Match the process's membership to the hierarchy visible in this mount
    namespace. Docker may mount the whole tree or only this container's group.
    On hybrid systems the v1 memory controller takes precedence over v2."""
    group: Path | None = None
    version = 2
    for line in _read(Path("/proc/self/cgroup")).splitlines():
        match line.split(":", 2):
            case ["0", "", path]:
                group = Path(path)
            case [_, controllers, path] if "memory" in controllers.split(","):
                version, group = 1, Path(path)
                break
    if group is None or not group.is_absolute() or ".." in group.parts:
        return None

    for line in _read(Path("/proc/self/mountinfo")).splitlines():
        mount, _, fs = line.partition(" - ")
        fields = fs.split()
        if len(fields) < 3:
            continue
        if version == 2 and fields[0] != "cgroup2":
            continue
        if version == 1 and (fields[0] != "cgroup" or "memory" not in fields[2].split(",")):
            continue
        parts = mount.split()
        if len(parts) < 5:
            continue
        root, target = _mount_path(parts[3]), _mount_path(parts[4])
        if target.is_absolute() and group.is_relative_to(root):
            return version, target / group.relative_to(root)
    return None


def _bytes(value: str) -> int | None:
    """A kernel byte counter is an unsigned integer. 'max' means no limit."""
    return int(value) if value.isdecimal() and len(value) <= 20 else None


def _mb(value: int | None) -> float | None:
    return round(value / 1e6, 1) if value is not None else None


def memory() -> dict[str, int | float | None] | None:
    """The group's usage and breakdown, in the same decimal MB as process RSS."""
    location = _location()
    if location is None:
        return None
    version, folder = location

    def counter(name: str) -> int | None:
        return _bytes(_read(folder / f"memory.{name}").strip())

    current = counter("current" if version == 2 else "usage_in_bytes")
    if current is None:
        return None
    stats = {}
    for line in _read(folder / "memory.stat").splitlines():
        match line.split():
            case [name, amount]:
                stats[name] = _bytes(amount)

    def stat(name: str) -> int | None:
        # v1 reports both local and hierarchical counts. Usage includes children.
        if version == 1 and f"total_{name}" in stats:
            return stats[f"total_{name}"]
        return stats.get(name)

    limit = counter("max" if version == 2 else "limit_in_bytes")
    if version == 1 and limit is not None and limit >= 1 << 60:
        # v1 represents an unlimited group with LONG_MAX rounded to a page.
        limit = None

    # Like docker stats on Linux, subtract only inactive file pages. Samples
    # are not atomic, so don't invent a working set if the counters disagree.
    inactive = stat("inactive_file")
    working = current - inactive if inactive is not None and inactive <= current else None
    return {
        "cgroup_version": version,
        "current_mb": _mb(current),
        "peak_mb": _mb(counter("peak" if version == 2 else "max_usage_in_bytes")),
        "limit_mb": _mb(limit),
        "swap_mb": _mb(counter("swap.current") if version == 2 else stat("swap")),
        "anon_mb": _mb(stat("anon" if version == 2 else "rss")),
        "kernel_mb": _mb(stat("kernel") if version == 2 else counter("kmem.usage_in_bytes")),
        "file_cache_mb": _mb(stat("file" if version == 2 else "cache")),
        "shmem_mb": _mb(stat("shmem")),
        "active_file_mb": _mb(stat("active_file")),
        "inactive_file_mb": _mb(inactive),
        "working_set_mb": _mb(working),
    }
