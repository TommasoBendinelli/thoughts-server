# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""What the server process holds in memory, and handing memory it freed back to the system.

The API serves every Library from one Python process. It reached about 1.1 GB within two hours of starting
and 1.4 to 1.5 GB after a day (8 Dec 2026), without saying what the memory was. GET /v1/server/memory (the
server's own Library only) reports it:

* ``process``: resident and swapped memory, threads, uptime (from /proc/self/status);
* ``allocator``: glibc's view (mallinfo2): memory in use by allocations, and memory freed but kept by the
  allocator. A large ``free_kept`` is memory Python already gave up that the process still holds;
* ``python``: allocated blocks and the most numerous object types the garbage collector tracks;
* ``caches``: each Library's caches and the process-wide ones, with their entries and an estimate of the
  memory they reach (objects counted once across the whole report);
* ``trim``: the periodic hand-back (start_trimming), with what the last one freed.

start_trimming calls glibc's malloc_trim every few minutes: memory freed after a large answer (a full Library
listing, a render check of every PDF) goes back to the system instead of staying with the process. Fewer
allocator arenas (MALLOC_ARENA_MAX in the API's service) keep that freed memory in fewer places.
"""
from __future__ import annotations

import collections
import ctypes
import ctypes.util
import functools
import gc
import logging
import sys
import threading
import time
import types
from typing import Any

log = logging.getLogger("thoughts.memory")

TRIM_SECONDS = 300
# The most objects one report visits while it estimates the caches' sizes.
MAX_VISITED = 3_000_000

_registered: dict[str, dict[str, Any]] = {}
_registered_lock = threading.Lock()
_started = time.time()
_trim: dict[str, Any] = {"runs": 0, "last_at": None, "last_freed_bytes": None, "seconds": None}
_trim_thread: threading.Thread | None = None


class _Mallinfo2(ctypes.Structure):
    _fields_ = [(name, ctypes.c_size_t) for name in (
        "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost",
    )]


def _libc():
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
    except OSError:
        return None


_LIBC = _libc()


def register(library_id: str, caches: dict[str, Any]) -> None:
    """A Library's caches, for the report (the latest app of a Library replaces an earlier one's)."""
    with _registered_lock:
        _registered[library_id] = dict(caches)


def allocator() -> dict | None:
    """glibc's view of the heap (all arenas), or None where there is no glibc."""
    if _LIBC is None or not hasattr(_LIBC, "mallinfo2"):
        return None
    _LIBC.mallinfo2.restype = _Mallinfo2
    info = _LIBC.mallinfo2()
    return {
        "heap_bytes": int(info.arena),
        "mapped_bytes": int(info.hblkhd),
        "in_use_bytes": int(info.uordblks) + int(info.hblkhd),
        "free_kept_bytes": int(info.fordblks),
        "releasable_bytes": int(info.keepcost),
    }


def process() -> dict:
    status: dict[str, int] = {}
    try:
        with open("/proc/self/status", encoding="ascii") as handle:
            for line in handle:
                key, _, value = line.partition(":")
                if key in ("VmRSS", "RssAnon", "RssFile", "VmSwap", "VmHWM") and value.strip().endswith("kB"):
                    status[key] = int(value.split()[0]) * 1024
    except OSError:
        pass
    return {
        "resident_bytes": status.get("VmRSS"),
        "anonymous_bytes": status.get("RssAnon"),
        "swapped_bytes": status.get("VmSwap"),
        "peak_resident_bytes": status.get("VmHWM"),
        "threads": threading.active_count(),
        "uptime_seconds": round(time.time() - _started),
    }


def trim() -> int | None:
    """Hands freed heap memory back to the system now; the resident bytes it freed (None without glibc)."""
    if _LIBC is None or not hasattr(_LIBC, "malloc_trim"):
        return None
    before = process().get("resident_bytes") or 0
    _LIBC.malloc_trim(0)
    after = process().get("resident_bytes") or 0
    return max(0, before - after)


def start_trimming(seconds: float = TRIM_SECONDS) -> bool:
    """Trims every ``seconds`` in a daemon thread (once per process); False where there is no malloc_trim."""
    global _trim_thread
    if _LIBC is None or not hasattr(_LIBC, "malloc_trim"):
        return False
    if _trim_thread is not None:
        return True
    _trim["seconds"] = seconds

    def loop() -> None:
        while True:
            time.sleep(seconds)
            try:
                freed = trim()
            except Exception:  # noqa: BLE001 (the server goes on; the next round tries again)
                log.exception("malloc_trim")
                continue
            _trim.update(runs=_trim["runs"] + 1, last_at=round(time.time()), last_freed_bytes=freed)

    _trim_thread = threading.Thread(target=loop, name="memory-trim", daemon=True)
    _trim_thread.start()
    return True


def deep_size(root: Any, seen: set[int], budget: list[int]) -> int:
    """An estimate of the memory reachable from ``root`` through containers and plain objects' attributes,
    leaving out what ``seen`` holds already (shared objects count once) and modules, classes and functions."""
    total = 0
    stack = [root]
    while stack and budget[0] > 0:
        item = stack.pop()
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        budget[0] -= 1
        if isinstance(item, (types.ModuleType, type, types.FunctionType, types.BuiltinFunctionType,
                             types.MethodType)):
            continue
        try:
            total += sys.getsizeof(item)
        except TypeError:
            continue
        if isinstance(item, (str, bytes, bytearray, int, float, complex, bool)) or item is None:
            continue
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset, collections.deque)):
            stack.extend(item)
        else:
            attributes = getattr(item, "__dict__", None)
            if isinstance(attributes, dict):
                stack.append(attributes)
            for slot in getattr(type(item), "__slots__", ()) or ():
                if isinstance(slot, str) and slot not in ("__dict__", "__weakref__"):
                    value = getattr(item, slot, None)
                    if value is not None:
                        stack.append(value)
    return total


def _entries(cache: Any) -> int | None:
    for name in ("_entries", "_plans", "_verified"):
        inner = getattr(cache, name, None)
        if isinstance(inner, dict):
            return len(inner)
    try:
        return len(cache)
    except TypeError:
        return None


def _process_wide() -> tuple[dict[str, Any], dict[str, dict]]:
    """The module-level caches of the server's modules: dictionaries named *CACHE / *FACTS, and functools
    caches (only their entry counts: their contents cannot be reached)."""
    measured: dict[str, Any] = {}
    counted: dict[str, dict] = {}
    for module_name, module in list(sys.modules.items()):
        if not module_name.startswith("thoughts_server") or module is None:
            continue
        for attribute, value in list(vars(module).items()):
            if isinstance(value, functools._lru_cache_wrapper):  # noqa: SLF001 (the type functools caches have)
                info = value.cache_info()
                counted[f"{module_name}.{attribute}"] = {"entries": info.currsize, "max_entries": info.maxsize}
            elif attribute.isupper() and attribute.endswith(("CACHE", "FACTS")) and isinstance(value, dict):
                measured[f"{module_name}.{attribute}"] = value
    return measured, counted


def report(top_types: int = 25) -> dict:
    """The whole report (a few seconds on a large process: it walks every tracked object once)."""
    seen: set[int] = set()
    budget = [MAX_VISITED]
    with _registered_lock:
        libraries = {library: dict(caches) for library, caches in _registered.items()}
    caches: dict[str, dict] = {}
    for library, named in sorted(libraries.items()):
        caches[library] = {
            name: {"entries": _entries(cache), "bytes": deep_size(cache, seen, budget)}
            for name, cache in named.items()
        }
    measured, counted = _process_wide()
    process_wide = {name: {"entries": len(cache), "bytes": deep_size(cache, seen, budget)}
                    for name, cache in sorted(measured.items())}
    process_wide.update(counted)
    tracked = gc.get_objects()
    types_count = collections.Counter(type(item).__name__ for item in tracked)
    return {
        "process": process(),
        "allocator": allocator(),
        "python": {
            "allocated_blocks": sys.getallocatedblocks(),
            "tracked_objects": len(tracked),
            "most_numerous": types_count.most_common(top_types),
        },
        "caches": {"libraries": caches, "process": process_wide, "estimate_complete": budget[0] > 0},
        "trim": dict(_trim, available=_LIBC is not None and hasattr(_LIBC, "malloc_trim")),
    }
