# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .build_sandbox import default_from_environment

DEFAULT_PUBLIC_BASE_URL = "https://thoughts.example.org"
# Push to the phones (protocol/push.md): the Firebase service account, read when
# THOUGHTS_FCM_CREDENTIALS_FILE is unset and this file exists, and the FCM HTTP v1 origin
# (THOUGHTS_FCM_ENDPOINT, for tests).
DEFAULT_FCM_CREDENTIALS_FILE = Path("/etc/thoughts/fcm-service-account.json")
DEFAULT_FCM_ENDPOINT = "https://fcm.googleapis.com"
# Bearer tokens are the only credential on a publicly reachable server.
MINIMUM_TOKEN_LENGTH = 32


# One plain address: no display name, no spaces, no characters a mailto: link or a header would read
# as structure.
_ACCESS_CONTACT = re.compile(r"^[^\s@<>()\[\]\\,;:\"?&#%/]+@[^\s@<>()\[\]\\,;:\"?&#%/]+\.[^\s@<>()\[\]\\,;:\"?&#%/.]+$")


def normalize_access_contact(value: str | None) -> str | None:
    """The email address people ask for a login at, or None when unset or not a plain address."""
    address = (value or "").strip()
    if not address or len(address) > 254 or not address.isascii() or not _ACCESS_CONTACT.fullmatch(address):
        return None
    return address


def _path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default)).expanduser().resolve()


@dataclass(frozen=True)
class Settings:
    database_url: str
    object_root: Path
    state_root: Path
    worktree_root: Path
    docs_root: Path | None
    comment_sync_bin: Path | None
    toolchain_key: str
    api_host: str
    api_port: int
    worker_poll_seconds: float
    build_timeout_seconds: int
    max_object_bytes: int
    allow_development_builds: bool
    auto_create_schema: bool
    bootstrap_tokens: dict[str, str]
    source_bundle_root: Path | None = None
    anchor_max_attempts: int = 5
    build_parallel_jobs: int = 5
    review_reanchor_max_attempts: int = 3
    renderer_backend: str = "development"
    logical_comment_promotion_enabled: bool = False
    strict_review_correspondence_enabled: bool = False
    # protocol/agent-proposals.md 10.7.1: off at the first deploy (compatible mode).
    proposal_decisions_strict: bool = False
    public_base_url: str = DEFAULT_PUBLIC_BASE_URL
    # Whether THOUGHTS_PUBLIC_BASE_URL was set. Invite links (protocol/app-sign-in.md) use the
    # request's own scheme and host when it was not, rather than the built-in default.
    public_base_url_configured: bool = False
    auth_failure_limit: int = 10
    auth_failure_window_seconds: int = 300
    auth_lockout_seconds: int = 900
    auth_tracked_clients: int = 10_000
    # Which Library these settings belong to. One server can host several
    # Libraries (thoughts_server.libraries); "default" is the one configured
    # directly by the environment.
    library_id: str = "default"
    # Compile documents in a sandbox (build_sandbox). From the environment this is on wherever
    # the sandbox exists (Linux); only the default Library can turn it off, and every other
    # Library always has it on (libraries.derive_settings).
    sandbox_builds: bool = False
    # HTML editions (html_edition): built in the background after each PDF publication.
    html_editions_enabled: bool = True
    html_edition_timeout_seconds: int = 120
    # /docs, /redoc and /openapi.json: public pages that describe the whole API.
    api_docs_enabled: bool = True
    # Bytes one Library may keep in its object store; an upload that would exceed it is
    # refused with 507. 0 (the default) means no limit.
    library_storage_quota_bytes: int = 0
    # Proposal previews compiled at once by one Library's API (each is a renderer process).
    preview_parallel_jobs: int = 2
    # Builds one Library may have waiting to run. A client's build request beyond it is
    # refused with 429 until the queue drains. Builds of one target that the newest of
    # them will cover count as one; builds the server queues itself are never refused.
    max_queued_builds: int = 32
    # Heavy jobs (builds; proposal previews have their own, equal count) running at once
    # on this host across all Libraries. 0: as many as fit the processors when each uses
    # build_parallel_jobs of them (10 cores and 5 jobs: 2).
    host_build_slots: int = 0
    # The directory all Libraries' workers share for that limit (host_slots); by default
    # "build-slots" in the default Library's state folder.
    host_build_slot_dir: Path | None = None
    # Database connections one Library's API keeps open while idle, and how many more it
    # may open under load (closed again when returned). The most it uses is their sum.
    database_pool_size: int = 1
    database_max_overflow: int = 14
    # The same for each worker process of a Library.
    worker_database_pool_size: int = 1
    worker_database_max_overflow: int = 4
    # How long an idle build worker waits for a queue notification before it looks at the
    # database on its own (PostgreSQL; a notification still wakes it at once). Without
    # notifications (sqlite) it keeps polling every worker_poll_seconds.
    worker_idle_poll_seconds: float = 5.0
    # Start the export, anchor and review workers of a Library only while they have work
    # (on_demand_workers), from its build worker, instead of keeping three more processes
    # per Library. Their own services then only wait.
    workers_on_demand: bool = False
    # An on-demand worker ends after this long without work.
    worker_idle_exit_seconds: float = 60.0
    # Compute the Library listing and what a Sync plan reads from the stored artifacts in
    # the background when the API starts, so the first Sync after a restart does not wait
    # for it. From the environment this is on (THOUGHTS_WARM_SYNC_PLAN=false turns it off).
    warm_sync_plan_at_startup: bool = False
    # Push to the phones (protocol/push.md): the Firebase service-account JSON, or None for no push. Read
    # once when the API starts; a missing or invalid file turns push off and the server still starts.
    fcm_credentials_file: Path | None = None
    # The origin FCM messages are sent to (the OAuth token URL comes from the credentials file).
    fcm_endpoint: str = DEFAULT_FCM_ENDPOINT
    # Where a person without a login asks for one (protocol/app-sign-in.md 5): an email address
    # that GET /v1/ready names, so sign-in screens offer "Request access". None: they say to ask
    # the person who runs the server. THOUGHTS_ACCESS_CONTACT; an invalid value is ignored.
    access_contact: str | None = None
    # Problem reports (protocol/problem-reports.md): one folder for the whole server, whichever Library
    # sends; read by the devices of problem_reports_library (the default Library unless set).
    # THOUGHTS_PROBLEM_REPORTS_ROOT, THOUGHTS_PROBLEM_REPORTS_LIBRARY, THOUGHTS_PROBLEM_REPORTS_QUOTA_BYTES.
    problem_reports_root: Path | None = None
    problem_reports_library: str | None = None
    problem_reports_quota_bytes: int = 2 * 1024 * 1024 * 1024
    # Android app updates (protocol/app-updates.md): each Library's own channel of APKs that its devices
    # upload and download. None: <state_root>/app-updates. A Library from the registry always keeps its
    # channel in its own state folder (libraries.derive_settings). THOUGHTS_APP_UPDATES_ROOT (the default
    # Library's), THOUGHTS_APP_UPDATES_MAX_BYTES (the largest APK, for every Library).
    app_updates_root: Path | None = None
    app_updates_max_bytes: int = 300 * 1024 * 1024
    # Server agents (protocol/server-agents.md): agent sessions on this server with each person's own
    # Anthropic API key. THOUGHTS_SERVER_AGENTS=false turns them off (no capability, no sessions).
    server_agents_enabled: bool = True
    # The secret that seals the stored API keys (32 random bytes). None: each Library's own file
    # <state_root>/server-agents/secret.key, made 0600 on first use. THOUGHTS_SERVER_AGENTS_SECRET_FILE
    # names one file for every Library instead (the Library's ID is bound into each sealed key).
    server_agents_secret_file: Path | None = None
    # Live pages through the server (protocol/html-live-pages.md 6): for each Library ID, the hosts whose
    # live pages its devices may view through the server: (library_id, (host, "*.domain", ...)) pairs, from
    # THOUGHTS_LIVE_PAGE_PROXY such as default=box.example.ts.net,*.lab.example (or JSON). Empty: none may.
    live_page_proxy_hosts: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # The server's admin page (protocol/server-admin.md): the SHA-256 (hex) of the admin token that opens
    # it; only the hash is kept here. THOUGHTS_ADMIN_TOKEN_SHA256, set by `thoughts-admin admin-token`.
    # None: no admin page. Only the default Library serves it (libraries.derive_settings clears it).
    admin_token_sha256: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        """The environment's settings, for the Library named by ``THOUGHTS_LIBRARY``.

        Without ``THOUGHTS_LIBRARY`` (or with the default Library's ID) these are the
        settings of the default Library, exactly as before Libraries existed.
        """
        base = cls.base_from_env()
        selected = os.environ.get("THOUGHTS_LIBRARY", "").strip()
        if not selected or selected == base.library_id:
            return base
        from .libraries import library_settings

        return library_settings(base, selected)

    @classmethod
    def base_from_env(cls) -> Settings:
        state_root = _path("THOUGHTS_STATE_ROOT", "./state")
        docs_value = os.environ.get("THOUGHTS_DOCS_ROOT", "").strip()
        helper_value = os.environ.get("THOUGHTS_COMMENT_SYNC_BIN", "").strip()
        source_bundle_value = os.environ.get("THOUGHTS_SOURCE_BUNDLE_OUTPUT", "").strip()
        raw_tokens = os.environ.get("THOUGHTS_BOOTSTRAP_TOKENS", "{}")
        try:
            bootstrap_tokens = json.loads(raw_tokens)
        except json.JSONDecodeError as error:
            raise ValueError("THOUGHTS_BOOTSTRAP_TOKENS must be a JSON object") from error
        if not isinstance(bootstrap_tokens, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in bootstrap_tokens.items()
        ):
            raise ValueError("THOUGHTS_BOOTSTRAP_TOKENS must map device IDs to tokens")
        validate_bootstrap_tokens(bootstrap_tokens)
        return cls(
            database_url=os.environ.get(
                "THOUGHTS_DATABASE_URL",
                f"sqlite:///{state_root / 'thoughts.db'}",
            ),
            object_root=_path("THOUGHTS_OBJECT_ROOT", "./objects"),
            state_root=state_root,
            worktree_root=_path("THOUGHTS_WORKTREE_ROOT", "./worktree"),
            docs_root=Path(docs_value).expanduser().resolve() if docs_value else None,
            comment_sync_bin=Path(helper_value).expanduser().resolve() if helper_value else None,
            toolchain_key=os.environ.get("THOUGHTS_TOOLCHAIN_KEY", "development"),
            api_host=os.environ.get("THOUGHTS_API_HOST", "127.0.0.1"),
            api_port=int(os.environ.get("THOUGHTS_API_PORT", "8080")),
            worker_poll_seconds=float(os.environ.get("THOUGHTS_WORKER_POLL_SECONDS", "1")),
            build_timeout_seconds=int(os.environ.get("THOUGHTS_BUILD_TIMEOUT_SECONDS", "14400")),
            max_object_bytes=int(os.environ.get("THOUGHTS_MAX_OBJECT_BYTES", str(512 * 1024 * 1024))),
            allow_development_builds=os.environ.get("THOUGHTS_ALLOW_DEVELOPMENT_BUILDS", "true").lower()
            in {"1", "true", "yes"},
            auto_create_schema=os.environ.get("THOUGHTS_AUTO_CREATE_SCHEMA", "true").lower()
            in {"1", "true", "yes"},
            bootstrap_tokens=bootstrap_tokens,
            source_bundle_root=(
                Path(source_bundle_value).expanduser().resolve()
                if source_bundle_value
                else None
            ),
            anchor_max_attempts=int(os.environ.get("THOUGHTS_ANCHOR_MAX_ATTEMPTS", "5")),
            build_parallel_jobs=max(
                1,
                int(os.environ.get("THOUGHTS_BUILD_PARALLEL_JOBS", "5")),
            ),
            renderer_backend=os.environ.get("THOUGHTS_RENDERER_BACKEND", "native").strip().lower(),
            review_reanchor_max_attempts=int(
                os.environ.get("THOUGHTS_REVIEW_REANCHOR_MAX_ATTEMPTS", "3")
            ),
            logical_comment_promotion_enabled=os.environ.get(
                "THOUGHTS_LOGICAL_COMMENT_PROMOTION_ENABLED", "false"
            ).lower()
            in {"1", "true", "yes"},
            strict_review_correspondence_enabled=os.environ.get(
                "THOUGHTS_STRICT_REVIEW_CORRESPONDENCE", "false"
            ).lower()
            in {"1", "true", "yes"},
            proposal_decisions_strict=proposal_decisions_strict_from_env(),
            public_base_url=normalize_public_base_url(
                os.environ.get("THOUGHTS_PUBLIC_BASE_URL", DEFAULT_PUBLIC_BASE_URL)
            ),
            public_base_url_configured=bool(os.environ.get("THOUGHTS_PUBLIC_BASE_URL", "").strip()),
            access_contact=normalize_access_contact(os.environ.get("THOUGHTS_ACCESS_CONTACT")),
            problem_reports_root=_path("THOUGHTS_PROBLEM_REPORTS_ROOT", str(state_root / "problem-reports")),
            # The default Library reads them unless another is named (Libraries derived from these
            # settings keep the value, so only that one Library's devices read).
            problem_reports_library=os.environ.get("THOUGHTS_PROBLEM_REPORTS_LIBRARY", "").strip()
            or os.environ.get("THOUGHTS_DEFAULT_LIBRARY_ID", "default").strip() or "default",
            problem_reports_quota_bytes=_non_negative_int("THOUGHTS_PROBLEM_REPORTS_QUOTA_BYTES", 2 * 1024 * 1024 * 1024),
            app_updates_root=_path("THOUGHTS_APP_UPDATES_ROOT", str(state_root / "app-updates")),
            app_updates_max_bytes=_positive_int("THOUGHTS_APP_UPDATES_MAX_BYTES", 300 * 1024 * 1024),
            auth_failure_limit=int(os.environ.get("THOUGHTS_AUTH_FAILURE_LIMIT", "10")),
            auth_failure_window_seconds=_positive_int("THOUGHTS_AUTH_FAILURE_WINDOW_SECONDS", 300),
            auth_lockout_seconds=_positive_int("THOUGHTS_AUTH_LOCKOUT_SECONDS", 900),
            auth_tracked_clients=_positive_int("THOUGHTS_AUTH_TRACKED_CLIENTS", 10_000),
            library_id=os.environ.get("THOUGHTS_DEFAULT_LIBRARY_ID", "default").strip() or "default",
            sandbox_builds=default_from_environment(os.environ.get("THOUGHTS_SANDBOX_BUILDS")),
            html_editions_enabled=os.environ.get("THOUGHTS_HTML_EDITIONS", "true").strip().lower()
            not in {"0", "false", "no"},
            html_edition_timeout_seconds=_positive_int("THOUGHTS_HTML_EDITION_TIMEOUT_SECONDS", 120),
            api_docs_enabled=os.environ.get("THOUGHTS_API_DOCS", "true").strip().lower()
            not in {"0", "false", "no"},
            library_storage_quota_bytes=_non_negative_int("THOUGHTS_LIBRARY_STORAGE_QUOTA_BYTES", 0),
            preview_parallel_jobs=_positive_int("THOUGHTS_PREVIEW_PARALLEL_JOBS", 2),
            max_queued_builds=_positive_int("THOUGHTS_MAX_QUEUED_BUILDS", 32),
            warm_sync_plan_at_startup=os.environ.get("THOUGHTS_WARM_SYNC_PLAN", "true").strip().lower()
            not in {"0", "false", "no"},
            host_build_slots=_non_negative_int("THOUGHTS_HOST_BUILD_SLOTS", 0),
            host_build_slot_dir=_path("THOUGHTS_HOST_BUILD_SLOT_DIR", str(state_root / "build-slots")),
            database_pool_size=_positive_int("THOUGHTS_DATABASE_POOL_SIZE", 1),
            database_max_overflow=_non_negative_int("THOUGHTS_DATABASE_MAX_OVERFLOW", 14),
            worker_database_pool_size=_positive_int("THOUGHTS_WORKER_DATABASE_POOL_SIZE", 1),
            worker_database_max_overflow=_non_negative_int("THOUGHTS_WORKER_DATABASE_MAX_OVERFLOW", 4),
            worker_idle_poll_seconds=max(
                float(os.environ.get("THOUGHTS_WORKER_POLL_SECONDS", "1")),
                float(os.environ.get("THOUGHTS_WORKER_IDLE_POLL_SECONDS", "5")),
            ),
            workers_on_demand=os.environ.get("THOUGHTS_WORKERS_ON_DEMAND", "").strip().lower() in {"1", "true", "yes"},
            worker_idle_exit_seconds=float(os.environ.get("THOUGHTS_WORKER_IDLE_EXIT_SECONDS", "60")),
            fcm_credentials_file=fcm_credentials_file_from_env(),
            fcm_endpoint=(
                os.environ.get("THOUGHTS_FCM_ENDPOINT", "").strip().rstrip("/") or DEFAULT_FCM_ENDPOINT
            ),
            live_page_proxy_hosts=_live_page_proxy_hosts_from_env(),
            admin_token_sha256=admin_token_sha256_from_env(),
            server_agents_enabled=os.environ.get("THOUGHTS_SERVER_AGENTS", "true").strip().lower()
            not in {"0", "false", "no"},
            server_agents_secret_file=(
                Path(secret_value).expanduser().resolve()
                if (secret_value := os.environ.get("THOUGHTS_SERVER_AGENTS_SECRET_FILE", "").strip())
                else None
            ),
        )

    def worker_database(self):
        """This Library's database for one of its worker processes (a small pool)."""
        from .database import Database

        return Database(
            self.database_url,
            pool_size=self.worker_database_pool_size,
            max_overflow=self.worker_database_max_overflow,
        )

    def host_slots(self, kind: str = "builds"):
        """The host-wide limit for one kind of heavy job, shared by every Library's processes."""
        from .host_slots import HostSlots, default_slot_count

        directory = self.host_build_slot_dir or self.state_root / "build-slots"
        return HostSlots(directory / kind, self.host_build_slots or default_slot_count(self.build_parallel_jobs))

    def ensure_directories(self) -> None:
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.object_root.mkdir(parents=True, exist_ok=True)
        self.worktree_root.mkdir(parents=True, exist_ok=True)


def _live_page_proxy_hosts_from_env() -> tuple[tuple[str, tuple[str, ...]], ...]:
    from .live_page_views import hosts_from_env
    return tuple(sorted(hosts_from_env().items()))


def proposal_decisions_strict_from_env() -> bool:
    """``THOUGHTS_PROPOSAL_DECISIONS_STRICT``: only claims and server resolutions decide proposals.

    Off by default (compatible mode): a vanished wrapper without a claim whose text is
    exactly an accept or reject is still retired as accepted or rejected.
    """
    value = os.environ.get("THOUGHTS_PROPOSAL_DECISIONS_STRICT", "false")
    return value.strip().lower() in {"1", "true", "yes"}


def fcm_credentials_file_from_env() -> Path | None:
    """``THOUGHTS_FCM_CREDENTIALS_FILE``, or DEFAULT_FCM_CREDENTIALS_FILE when unset and it exists.

    A path that is set is returned even when it does not exist: the API then says at startup that push
    is off because the file cannot be read.
    """
    value = os.environ.get("THOUGHTS_FCM_CREDENTIALS_FILE", "").strip()
    if value:
        return Path(value).expanduser()
    try:
        DEFAULT_FCM_CREDENTIALS_FILE.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        pass  # there but not readable by this user: the API says so at startup
    return DEFAULT_FCM_CREDENTIALS_FILE


def _positive_int(name: str, default: int) -> int:
    value = int(os.environ.get(name, str(default)))
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _non_negative_int(name: str, default: int) -> int:
    value = int(os.environ.get(name, str(default)))
    if value < 0:
        raise ValueError(f"{name} must not be negative")
    return value


ADMIN_TOKEN_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def admin_token_sha256_from_env() -> str | None:
    """THOUGHTS_ADMIN_TOKEN_SHA256: 64 hex digits, or None when unset (the error never shows the value)."""
    value = os.environ.get("THOUGHTS_ADMIN_TOKEN_SHA256", "").strip().lower()
    if not value:
        return None
    if not ADMIN_TOKEN_SHA256.fullmatch(value):
        raise ValueError("THOUGHTS_ADMIN_TOKEN_SHA256 must be the SHA-256 of the admin token: 64 hex digits")
    return value


def validate_bootstrap_tokens(tokens: dict[str, str]) -> None:
    """Refuse bootstrap tokens too short for a publicly reachable server.

    The error names the device but never includes the token.
    """
    for device_id, token in tokens.items():
        if len(token) < MINIMUM_TOKEN_LENGTH:
            raise ValueError(
                f"THOUGHTS_BOOTSTRAP_TOKENS: the token for device {device_id!r} must contain "
                f"at least {MINIMUM_TOKEN_LENGTH} characters"
            )


def normalize_public_base_url(value: str) -> str:
    """Return the public HTTPS origin used for links the server emits."""
    candidate = value.strip().rstrip("/")
    parts = urlsplit(candidate)
    try:
        parts.port  # noqa: B018 - validates the port
    except ValueError as error:
        raise ValueError("THOUGHTS_PUBLIC_BASE_URL has an invalid port") from error
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "THOUGHTS_PUBLIC_BASE_URL must be an https origin without credentials, path, query or fragment"
        )
    return candidate
