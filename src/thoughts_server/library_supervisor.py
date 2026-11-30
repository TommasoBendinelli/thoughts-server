# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Run a worker once per Library.

A worker (build, export, anchor or review) works on one Library's database and
files. With several Libraries, the worker service starts one child process per
Library, each with an environment in which its Library is the only one, and restarts a child
that exits. A Library added while it runs (a person who accepted an invitation, account_libraries)
gets its child within REGISTRY_CHECK_SECONDS, without a restart. A single-Library server runs the
worker directly, as before.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable

from .config import Settings
from .libraries import account_registry_path, all_library_settings, library_environment, registry_stamp

LOGGER = logging.getLogger(__name__)
RESTART_DELAY_SECONDS = (2.0, 5.0, 15.0, 60.0)
REGISTRY_CHECK_SECONDS = 5.0


def _environments() -> dict[str, dict[str, str]]:
    return {settings.library_id: library_environment(settings)
            for settings in all_library_settings(Settings.base_from_env())}


def supervise(run: Callable[[], None], argv: list[str] | None = None) -> None:
    selected = os.environ.get("THOUGHTS_LIBRARY", "").strip()
    if selected:
        from .libraries import library_settings

        # Run as that Library's single-Library worker, environment included.
        environment = library_environment(library_settings(Settings.base_from_env(), selected))
        os.environ.clear()
        os.environ.update(environment)
        run()
        return
    libraries = all_library_settings(Settings.base_from_env())
    # A server that makes Libraries for invited people supervises even while it has one.
    if len(libraries) == 1 and account_registry_path() is None:
        run()
        return
    LibrarySupervisor(_environments(), argv or sys.argv, environments_now=_environments).run()


class LibrarySupervisor:
    def __init__(self, environments: dict[str, dict[str, str]], argv: list[str], sleep=time.sleep,
                 environments_now: Callable[[], dict[str, dict[str, str]]] | None = None, stamp=registry_stamp):
        """``environments_now`` reads the registries again when ``stamp()`` changes: Libraries it
        lists that are not supervised yet get their child."""
        self.environments = environments
        self.libraries = list(environments)
        self.environments_now = environments_now
        self.stamp = stamp
        self.last_stamp = stamp() if environments_now is not None else None
        self.next_check = 0.0
        self.argv = list(argv)
        self.children: dict[str, subprocess.Popen] = {}
        self.failures: dict[str, int] = {}
        self.restart_at: dict[str, float] = {}
        self.stopping = False
        self.sleep = sleep

    def start(self, library: str) -> None:
        # Each child is a single-Library worker: its environment names only its Library.
        self.children[library] = subprocess.Popen(self.argv, env=self.environments[library])
        LOGGER.info("Started the worker for Library %s (pid %s)", library, self.children[library].pid)

    def stop(self, *_args) -> None:
        self.stopping = True

    def add_new_libraries(self, now: float) -> None:
        if self.environments_now is None or now < self.next_check:
            return
        self.next_check = now + REGISTRY_CHECK_SECONDS
        stamp = self.stamp()
        if stamp == self.last_stamp:
            return
        try:
            environments = self.environments_now()
        except Exception as error:  # noqa: BLE001 - a broken registry must not stop the running children
            LOGGER.error("The Library registry cannot be read; no Library added: %s", error)
            return
        self.last_stamp = stamp
        for library, environment in environments.items():
            if library not in self.environments:
                self.environments[library] = environment
                self.libraries.append(library)
                LOGGER.info("Supervising the Library %s, added while running", library)

    def poll_once(self, now: float) -> None:
        self.add_new_libraries(now)
        for library in self.libraries:
            child = self.children.get(library)
            if child is not None:
                code = child.poll()
                if code is None:
                    continue
                del self.children[library]
                self.failures[library] = self.failures.get(library, 0) + 1
                delay = RESTART_DELAY_SECONDS[min(self.failures[library], len(RESTART_DELAY_SECONDS)) - 1]
                self.restart_at[library] = now + delay
                LOGGER.error("The worker for Library %s exited with %s; restarting in %.0f s", library, code, delay)
                continue
            if now >= self.restart_at.get(library, 0.0):
                self.start(library)

    def terminate_all(self, timeout: float = 30.0) -> None:
        for child in self.children.values():
            if child.poll() is None:
                child.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + timeout
        for child in self.children.values():
            try:
                child.wait(max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        self.children.clear()

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        try:
            while not self.stopping:
                self.poll_once(time.monotonic())
                self.sleep(1.0)
        finally:
            self.terminate_all()
