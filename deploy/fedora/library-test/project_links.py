#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Shared Projects between two Libraries (protocol/project-links.md) on PostgreSQL, end to end.

Run by inner.sh --project-links inside the library-test container, as root, after inner.sh has
installed the fake production server (the default Library) and created the Library "dana".
It adds the Library "sam" with create-library.sh --login, migrates both Libraries through
0039_project_links, then talks to the one API on port 8080 with each Library's own device
tokens, as the apps do, and runs the administrator's commands as the thoughts account:

- the owner (default Library, login taylor) creates a Project with a LaTeX source folder (and
  600 fragments, more than one seeding publication takes), an imported PDF and an HTML page,
  and shares it with sam (thoughts-admin share-project), after its refusals;
- edits cross both ways within about a second (the latencies are printed), once and without
  echo; proposal decisions travel; a simultaneous edit of one paragraph gives a mirrored
  conflict, closed from the owner, from sam, from both at once and by sam's discard; many edits
  of different paragraphs from both sides converge;
- moving a document out of the shared Project and deleting its configuration are refused for sam
  (project_link_owner_only), the owner's structure reaches sam, and so do later PDFs, build inputs,
  HTML pages and folders (a colliding folder waits); sam's own Project and the third Library
  (dana) are not touched; GET /v1/project-links lists the links;
- the link asks each Library for its own builds; an API restart writes nothing twice; a default
  Library without the sandbox suspends the link;
- comments cross (15): the owner's comment on the shared PDF reaches sam's /v1/changes naming its
  author (shared_author), sam's reply reaches the owner, the owner's deletion of the thread deletes
  it and the reply in both Libraries, each change written once;
- document comments made with Comment… cross (15.5): the owner's comment of kind "other" with a picture
  reaches sam naming its author, the picture served by sam's Library; sam's edit, sent back with the
  shared_author it received (as the desktop does), resolves it in the owner's Library, which keeps no
  shared_author; the owner's like stays in the owner's Library; the owner's deletion deletes it in
  sam's; each change written once;
- audit-project-link is clean, then reports a tampered copy;
- unshare-project leaves sam a frozen copy that no longer changes, and the owner removing a
  shared Project ends its link the same way;
- sam adds a document to a second shared Project, renames one, removes one, moves one into a new
  folder and renames the Project: the owner's Library shows the same; sam then removes the Project,
  which ends the link with leave and removes nothing of the owner's, and sharing it again gives sam
  the owner's Project back (26 Nov 2026, protocol/project-links.md 3 and 9.2);
- three Libraries (29 Nov 2026, protocol/project-links.md 16): the owner shares a third Project with sam
  and with dana from the apps' routes (POST /v1/project-shares), with two invitations waiting beside
  them; each person's edit reaches both others through the owner's Library, simultaneous edits of
  different paragraphs converge everywhere, an edit beats another member's deletion, a clash of the two
  members is one conflict that the owner resolves for all, sam's comment reaches dana naming sam;
  stopping the share with sam leaves dana following, and dana leaving ends only his link.

bubblewrap cannot run in a default Docker container; the scenario then says so and builds with
the development renderer (nothing is compiled), every Library staying sandboxed.

Only the Python standard library is used (root never runs the server's interpreter; the few
server helpers needed run as the thoughts account).
"""

from __future__ import annotations

import hashlib
import json
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from pathlib import Path

API = "http://127.0.0.1:8080"
SERVICES = [
    "thoughts-api",
    "thoughts-worker",
    "thoughts-export-worker",
    "thoughts-anchor-worker",
    "thoughts-review-worker",
]
ENV_FILE = "/etc/thoughts/server.env"
LATENCY_ROUNDS = 5
# More new files than one seeding publication takes (project_links.PUBLICATION_BATCH = 500).
BULK_FILES = 600
# "Within about a second" (protocol/project-links.md 4.4): every sample must stay below this.
LATENCY_LIMIT = 1.5


class Failure(Exception):
    pass


def step(text: str) -> None:
    print(f"\n### {text}", flush=True)


def passed(text: str) -> None:
    print(f"PASS: {text}", flush=True)


def check(condition, text: str) -> None:
    if not condition:
        raise Failure(text)


# ------------------------------------------------------------------ host helpers


def run(command: list[str], *, check_code: bool = True, input_bytes: bytes | None = None):
    result = subprocess.run(command, capture_output=True, input=input_bytes)
    if check_code and result.returncode != 0:
        raise Failure(
            f"{' '.join(command)} exited {result.returncode}:\n"
            f"{result.stdout.decode(errors='replace')}\n{result.stderr.decode(errors='replace')}"
        )
    return result


def as_thoughts(*args: str, check_code: bool = True):
    """A command as the thoughts account with production's environment, as the units run it."""
    script = f'set -a; . {ENV_FILE}; set +a; cd /srv/thoughts/app; exec "$@"'
    return run(["runuser", "-u", "thoughts", "--", "bash", "-c", script, "--", *args], check_code=check_code)


def admin(*args: str, expect: int = 0) -> dict:
    """thoughts-admin ARGS; its JSON answer (share/unshare/audit print one)."""
    result = as_thoughts("/srv/thoughts/venv/bin/thoughts-admin", *args, check_code=False)
    check(
        result.returncode == expect,
        f"thoughts-admin {' '.join(args)} exited {result.returncode}, expected {expect}:\n"
        f"{result.stdout.decode(errors='replace')}\n{result.stderr.decode(errors='replace')[-3000:]}",
    )
    return json.loads(result.stdout or b"{}")


def server_python(code: str, *args: str) -> str:
    """A snippet run with the server's interpreter as the thoughts account."""
    return as_thoughts("/srv/thoughts/venv/bin/python", "-I", "-c", code, *args).stdout.decode()


def psql(database: str, sql: str) -> list[list[str]]:
    output = run(
        [
            "runuser",
            "-u",
            "postgres",
            "--",
            "psql",
            "-XAt",
            "-F",
            "\t",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            database,
            "-c",
            sql,
        ]
    ).stdout.decode()
    return [line.split("\t") for line in output.splitlines() if line]


def scalar(database: str, sql: str) -> str | None:
    rows = psql(database, sql)
    return rows[0][0] if rows else None


def systemctl(*args: str) -> None:
    run(["systemctl", *args])


def wait_health(seconds: float = 90) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(API + "/v1/health", timeout=5) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.5)
    raise Failure("no API on port 8080")


def wait_for(probe, seconds: float, what: str, interval: float = 0.01):
    """Poll ``probe`` until it answers something true; (answer, seconds it took)."""
    started = time.monotonic()
    while True:
        answer = probe()
        if answer:
            return answer, time.monotonic() - started
        if time.monotonic() - started > seconds:
            raise Failure(f"{what}: not within {seconds} s")
        time.sleep(interval)


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


# ------------------------------------------------------------------ a client device of one Library


class Client:
    """One device of one Library, talking to the API as the apps do."""

    def __init__(self, name: str, token: str):
        self.name, self.token, self.sequence = name, token, 0
        self.lock = threading.Lock()

    def next(self) -> int:
        with self.lock:
            self.sequence += 1
            return self.sequence

    def call(
        self,
        method: str,
        path: str,
        body=None,
        *,
        data: bytes | None = None,
        headers: dict | None = None,
        timeout: float = 60,
    ):
        request_headers = {"Authorization": f"Bearer {self.token}", **(headers or {})}
        if body is not None:
            data = json.dumps(body).encode()
            request_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(API + path, data=data, method=method, headers=request_headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status, content = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, content = error.code, error.read()
        try:
            return status, json.loads(content)
        except ValueError:
            return status, content

    def ok(self, method: str, path: str, body=None, **options):
        status, answer = self.call(method, path, body, **options)
        check(status == 200, f"{self.name}: {method} {path} answered {status}: {answer!r:.2000}")
        return answer

    def upload(self, content: bytes, media_type: str = "text/x-tex") -> str:
        digest = sha256(content)
        self.ok(
            "POST",
            "/v1/objects",
            data=content,
            headers={"Content-Type": media_type, "X-Content-SHA256": digest},
        )
        return digest

    def source(self, path: str) -> dict | None:
        status, answer = self.call("GET", "/v1/sources/" + urllib.parse.quote(path, safe="/"))
        if status == 404:
            return None
        check(status == 200, f"{self.name}: source {path}: {status} {answer!r:.500}")
        return answer

    def object(self, digest: str) -> bytes:
        status, content = self.call("GET", "/v1/objects/" + digest)
        check(status == 200, f"{self.name}: object {digest}: {status}")
        return content if isinstance(content, bytes) else json.dumps(content).encode()

    def text(self, path: str) -> str | None:
        snapshot = self.source(path)
        if snapshot is None or snapshot["deleted"]:
            return None
        status, content = self.call("GET", "/v1/objects/" + snapshot["object_sha256"])
        check(status == 200, f"{self.name}: object of {path}: {status}")
        return content.decode() if isinstance(content, bytes) else json.dumps(content)

    def sha(self, path: str) -> str | None:
        snapshot = self.source(path)
        return None if snapshot is None or snapshot["deleted"] else snapshot["sha256"]

    def prepare(self, path: str, content: str, *, claims=None) -> dict:
        """A source write against this Library's current version, not yet sent."""
        current = self.source(path)
        base = b"" if current is None or current["deleted"] else self.text(path).encode()
        base_sha = self.upload(base)
        request = {
            "operation_id": str(uuid.uuid4()),
            "device_sequence": self.next(),
            "path": path,
            "base_revision": 0 if current is None else current["revision"],
            "base_sha256": base_sha,
            "base_object_sha256": base_sha,
            "content_sha256": self.upload(content.encode()),
            "client_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if claims is not None:
            request["proposal_decisions"] = claims
        return request

    def send(self, request: dict, *, expect: int = 200) -> dict:
        status, answer = self.call("POST", "/v1/sources/apply", request)
        check(status == expect, f"{self.name}: write {request['path']} answered {status}: {answer!r:.2000}")
        return answer

    def write(self, path: str, content: str, *, claims=None, expect: int = 200) -> dict:
        return self.send(self.prepare(path, content, claims=claims), expect=expect)

    def delete(self, path: str, *, expect: int = 200) -> dict:
        current = self.source(path)
        base_sha = self.upload(self.text(path).encode())
        status, answer = self.call(
            "POST",
            "/v1/source-publications",
            {
                "publication_id": str(uuid.uuid4()),
                "mutations": [
                    {
                        "action": "delete",
                        "operation_id": str(uuid.uuid4()),
                        "device_sequence": self.next(),
                        "path": path,
                        "base_revision": current["revision"],
                        "base_sha256": base_sha,
                        "base_object_sha256": base_sha,
                        "client_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                ],
            },
        )
        check(status == expect, f"{self.name}: delete {path} answered {status}: {answer!r:.2000}")
        return answer

    def publish(self, files: dict[str, str]) -> dict:
        """New files in one publication, as a desktop's first Sync publishes a folder."""
        empty = self.upload(b"")
        mutations = []
        for path, content in files.items():
            mutations.append(
                {
                    "action": "upsert",
                    "operation_id": str(uuid.uuid4()),
                    "device_sequence": self.next(),
                    "path": path,
                    "base_revision": 0,
                    "base_sha256": empty,
                    "base_object_sha256": empty,
                    "content_sha256": self.upload(content.encode()),
                    "client_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            )
        return self.ok(
            "POST",
            "/v1/source-publications",
            {"publication_id": str(uuid.uuid4()), "mutations": mutations},
            timeout=300,
        )

    def projects(self) -> list[dict]:
        return self.ok("GET", "/v1/library/projects")["projects"]

    def project(self, project_id: str) -> dict | None:
        return next((project for project in self.projects() if project["id"] == project_id), None)

    def change(self, project_id: str, action: str, *, expect: int = 200, **values) -> dict:
        project = self.project(project_id)
        status, answer = self.call(
            "POST",
            "/v1/library/projects",
            {
                "action": action,
                "operation_id": str(uuid.uuid4()),
                "project_id": project_id,
                "base_revision": project["revision"] if project else 0,
                **values,
            },
        )
        check(
            status == expect, f"{self.name}: {action} answered {status}, expected {expect}: {answer!r:.2000}"
        )
        return answer

    def conflicts(self) -> list[dict]:
        return self.ok("GET", "/v1/conflicts")

    def resolve(self, conflict: dict, content: str) -> dict:
        return self.ok(
            "POST",
            f"/v1/conflicts/{conflict['id']}/resolve",
            {
                "operation_id": str(uuid.uuid4()),
                "device_sequence": self.next(),
                "expected_revision": conflict["expected_revision"],
                "expected_sha256": conflict["current_sha256"],
                "content_sha256": self.upload(content.encode()),
                "client_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )

    def links(self) -> list[dict]:
        return self.ok("GET", "/v1/project-links")["links"]


def create_device(library: str | None, name: str) -> str:
    args = ["--library", library] if library else []
    answer = json.loads(
        as_thoughts("/srv/thoughts/venv/bin/thoughts-admin", *args, "create-device", name).stdout
    )
    return answer["token"]


def routed(client: Client) -> None:
    wait_for(
        lambda: client.call("GET", "/v1/library/projects")[0] == 200,
        15,
        f"{client.name} routed",
        interval=0.5,
    )


# ------------------------------------------------------------------ the shared Project

PROPOSAL_ACCEPT = (
    "\\agentProposedEdit[created=2026-11-23T10:00:00.000Z,conversation_id=0b6c5b7e-1d2a-4c3b-9f8e-112233445566]"
    "{agent-link-accept}{Clarify.\n}{Third paragraph.\n}{Third paragraph, clarified.\n}"
)
PROPOSAL_REJECT = (
    "\\agentProposedEdit[created=2026-11-23T10:00:00.000Z,conversation_id=0b6c5b7e-1d2a-4c3b-9f8e-112233445566]"
    "{agent-link-reject}{Shorten.\n}{Fifth paragraph.\n}{Fifth.\n}"
)
NOTES = (
    "\\documentclass{article}\n"
    "\\begin{document}\n"
    "First paragraph of the shared notes.\n"
    "\n"
    "Second paragraph, which both people like to edit.\n"
    "\n" + PROPOSAL_ACCEPT + "\n"
    "\n"
    "Fourth paragraph.\n"
    "\n" + PROPOSAL_REJECT + "\n"
    "\n"
    "Sixth paragraph.\n"
    "\\end{document}\n"
)


def wrapper_sha256(path: str, text: str, proposal_id: str) -> str:
    code = (
        "import json, sys\nfrom thoughts_server.proposal_decisions import wrappers\n"
        "print(json.dumps({key: value[0] for key, value in wrappers(sys.argv[1], sys.stdin.read()).items()}))"
    )
    result = run(
        [
            "runuser",
            "-u",
            "thoughts",
            "--",
            "bash",
            "-c",
            f'set -a; . {ENV_FILE}; set +a; cd /srv/thoughts/app; exec "$@"',
            "--",
            "/srv/thoughts/venv/bin/python",
            "-I",
            "-c",
            code,
            path,
        ],
        input_bytes=text.encode(),
    )
    return json.loads(result.stdout)[proposal_id]


def claim(path: str, text: str, proposal_id: str, action: str) -> dict:
    return {
        "decision_id": str(uuid.uuid4()),
        "proposal_id": proposal_id,
        "action": action,
        "wrapper_sha256": wrapper_sha256(path, text, proposal_id),
        "source_file": path,
        "decided_at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
        "origin": "desktop",
    }


def resolution(client: Client, conflict: dict, content: str) -> dict:
    return {
        "operation_id": str(uuid.uuid4()),
        "device_sequence": client.next(),
        "expected_revision": conflict["expected_revision"],
        "expected_sha256": conflict["current_sha256"],
        "content_sha256": client.upload(content.encode()),
        "client_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def at_once(*calls) -> list:
    """Send several requests at the same moment (a barrier); their (status, answer) in order."""
    barrier, answers = threading.Barrier(len(calls)), [None] * len(calls)

    def send(index, client, method, path, body):
        barrier.wait()
        answers[index] = client.call(method, path, body)

    threads = [threading.Thread(target=send, args=(index, *call)) for index, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return answers


def clash(owner: Client, member: Client, notes: str, round_number: int):
    """Both people change the second paragraph at the same moment: the mirrored conflict (5).

    Returns both conflicts, both texts and how long the conflict took to show in both Libraries.
    Should the link copy one write across before the other lands, that write meets a changed
    source (a conflict of its own Library only); that attempt is settled and made again.
    """
    for attempt in range(1, 6):
        text = owner.text(notes)
        check(member.text(notes) == text, "both sides equal before the clash")
        line = next(line for line in text.splitlines() if line.startswith("Second paragraph"))
        mine = text.replace(line, f"Second paragraph in the owner's words ({round_number}.{attempt}).")
        theirs = text.replace(line, f"Second paragraph in sam's words ({round_number}.{attempt}).")
        answers = at_once(
            (owner, "POST", "/v1/sources/apply", owner.prepare(notes, mine)),
            (member, "POST", "/v1/sources/apply", member.prepare(notes, theirs)),
        )
        check(all(status == 200 for status, _ in answers), f"simultaneous writes: {answers}")
        if all(answer["outcome"] == "applied" for _, answer in answers):
            break
        print(
            f"round {round_number}, attempt {attempt}: outcomes {[a['outcome'] for _, a in answers]}; again"
        )
        for client, wanted in ((owner, mine), (member, theirs)):
            for conflict in client.conflicts():
                client.resolve(conflict, wanted)
        wait_for(
            lambda: (
                owner.sha(notes) == member.sha(notes) and not owner.conflicts() and not member.conflicts()
            ),
            10,
            "settled",
        )
    else:
        raise Failure("five attempts at simultaneous writes all lost the race")

    def mirrored():
        in_owner, in_member = open_conflicts(owner, notes), open_conflicts(member, notes)
        return (in_owner[0], in_member[0]) if len(in_owner) == len(in_member) == 1 else None

    (in_owner, in_member), took = wait_for(
        mirrored,
        10,
        f"round {round_number}: the conflict in both Libraries",
    )
    check(
        (in_owner["current_sha256"], in_owner["incoming_sha256"])
        == (in_member["incoming_sha256"], in_member["current_sha256"]),
        "the sides are swapped",
    )
    check(in_owner["base_sha256"] == in_member["base_sha256"], "the same base")
    check(owner.text(notes) == mine and member.text(notes) == theirs, "each Library keeps its own text")
    merged = member.object(in_member["merged_object_sha256"]).decode()
    check("<<<<<<<" in merged and "sam's words" in merged and "owner's words" in merged, "conflict markers")
    time.sleep(1)
    check(len(owner.conflicts()) == 1 and len(member.conflicts()) == 1, "waiting changes nothing")
    check(
        [link["open_conflicts"] for link in owner.links() + member.links()] == [1, 1],
        "GET /v1/project-links counts the open conflict in both",
    )
    if attempt > 1:
        print(f"round {round_number}: the clash took {attempt} attempts")
    return in_owner, in_member, mine, theirs, took


def proposal_status(database: str, proposal_id: str) -> str | None:
    return scalar(
        database,
        "SELECT payload::jsonb->>'status' FROM entities "
        f"WHERE entity_type = 'proposal' AND entity_id = '{proposal_id}'",
    )


def pdf_bytes(width: int = 200) -> bytes:
    code = (
        "import sys\nfrom io import BytesIO\nfrom pypdf import PdfWriter\n"
        "w = PdfWriter(); w.add_blank_page(width=int(sys.argv[1]), height=300); b = BytesIO(); w.write(b)\n"
        "sys.stdout.buffer.write(b.getvalue())"
    )
    return as_thoughts("/srv/thoughts/venv/bin/python", "-I", "-c", code, str(width)).stdout


def latest_snapshot(database: str, target: str) -> str | None:
    return scalar(
        database,
        "SELECT sha256 FROM build_input_snapshots "
        f"WHERE target = '{target}' ORDER BY created_at DESC LIMIT 1",
    )


def fingerprint(database: str, prefix: str) -> list[list[str]]:
    return psql(
        database,
        "SELECT path, revision, sha256, deleted FROM source_files "
        f"WHERE path LIKE '{prefix}/%' ORDER BY path",
    )


def finished_builds(database: str, device: str) -> list[list[str]] | None:
    """The builds ``device`` requested, once there are some and all of them have finished."""
    rows = psql(
        database,
        "SELECT target, status, coalesce(error, '') FROM build_jobs "
        f"WHERE requested_by = '{device}' ORDER BY created_at",
    )
    finished = {"succeeded", "attention", "failed", "cancelled"}
    return rows if rows and all(row[1] in finished for row in rows) else None


def standalone(words: str) -> str:
    return "\\documentclass{article}\n\\begin{document}\n" + words + "\n\\end{document}\n"


def listed(client: Client, project_id: str) -> dict[str, dict]:
    """A Project's documents, published or not, by their source file (or PDF filename)."""
    project = client.project(project_id) or {"documents": []}
    return {
        document.get("source_file") or document.get("filename"): document
        for document in project["documents"] + project.get("unpublished_documents", [])
    }


def open_conflicts(client: Client, path: str) -> list[dict]:
    return [conflict for conflict in client.conflicts() if conflict["path"] == path]


def changes_after(client: Client, cursor: int) -> tuple[list[dict], int]:
    """The client's /v1/changes after ``cursor``, every page: (changes, the new cursor)."""
    found: list[dict] = []
    while True:
        answer = client.ok("GET", f"/v1/changes?after={cursor}&limit=1000")
        found += answer["changes"]
        cursor = answer["next_cursor"]
        if not answer["has_more"]:
            return found, cursor


def comment_payload(
    comment_id: str, contents: str, document_id: str, pdf_sha: str, *, at: str, author: str, parent=None
) -> dict:
    """A PDF-only comment of an app on the shared imported PDF (logical_comments_v1)."""
    return {
        "schema_version": 1,
        "comment_id": comment_id,
        "thread_root_id": parent or comment_id,
        "parent_id": parent,
        "revision": 1,
        "created_at": at,
        "updated_at": at,
        "origin_id": "library-test",
        "deleted": False,
        "contents": contents,
        "author": author,
        "subtype": "Text",
        "selected_text": "",
        "color": [1.0, 1.0, 0.0],
        "priority": "normal",
        "needs_action": False,
        "location": None,
        "chatgpt_url": "",
        "origin": {
            "collection": "shared-paper",
            "document_id": document_id,
            "pdf_sha256": pdf_sha,
            "page_index": 0,
            "rect": [0.1, 0.2, 0.4, 0.25],
            "fragments": [],
        },
        "scope": {"state": "pdf_only", "reason": "awaiting_unique_source_anchor"},
    }


def post_comment(client: Client, payload: dict, base_revision: int = 0) -> dict:
    answer = client.ok(
        "POST",
        "/v1/operations",
        {
            "operations": [
                {
                    "operation_id": str(uuid.uuid4()),
                    "device_sequence": client.next(),
                    "entity_type": "logical_comment",
                    "entity_id": payload["comment_id"],
                    "collection": "comments",
                    "base_revision": base_revision,
                    "client_timestamp": payload["updated_at"],
                    "payload": payload,
                }
            ]
        },
    )
    return answer["results"][0]


def feedback_payload(
    feedback_id: str, comment: str, document_id: str, pdf_sha: str, *, at: str, **fields
) -> dict:
    """A comment of the selection menu's Comment… on the shared imported PDF: document feedback of
    kind "other" (protocol/document-feedback.md 9); a like with polarity positive and kind None."""
    payload = {
        "schema_version": 1,
        "feedback_id": feedback_id,
        "polarity": "neutral",
        "kind": "other",
        "comment": comment,
        "anchor": {
            "version": 1,
            "quote": {"exact": "Logs Explorer", "prefix": "", "suffix": ""},
            "pdf": {
                "document_id": document_id,
                "pdf_sha256": pdf_sha,
                "regions": [{"page": 1, "rect": [0.1, 0.2, 0.5, 0.24]}],
            },
        },
        "revision": 1,
        "created_at": at,
        "updated_at": at,
        "created_origin_id": "library-test",
        "origin_id": "library-test",
        "deleted": False,
        **fields,
    }
    return {key: value for key, value in payload.items() if value is not None}


def post_feedback(client: Client, payload: dict) -> dict:
    answer = client.ok(
        "POST",
        "/v1/operations",
        {
            "operations": [
                {
                    "operation_id": str(uuid.uuid4()),
                    "device_sequence": client.next(),
                    "entity_type": "document_feedback",
                    "entity_id": payload["feedback_id"],
                    "collection": "document-feedback",
                    "base_revision": None,
                    "client_timestamp": payload["updated_at"],
                    "payload": payload,
                }
            ]
        },
    )
    result = answer["results"][0]
    check(result["outcome"] == "applied", f"{client.name}: feedback write {result}")
    return result


def diagnostics() -> None:
    """The links' own errors and the services' log lines that are not request logs."""
    for database in ("thoughts", "thoughts_lib_sam"):
        try:
            for row in psql(database, "SELECT id, role, status, last_error FROM project_links"):
                print(f"--- {database} project_links: {row}", file=sys.stderr)
            for row in psql(
                database,
                "SELECT path, owner_conflict_id, member_conflict_id, last_error "
                "FROM project_link_paths WHERE last_error IS NOT NULL "
                "OR owner_conflict_id IS NOT NULL OR member_conflict_id IS NOT NULL",
            ):
                print(f"--- {database} project_link_paths: {row}", file=sys.stderr)
        except Failure as error:
            print(f"--- {database}: {error}", file=sys.stderr)
    for log in sorted(Path("/run/stub-systemd").glob("*.log")):
        content = [
            line
            for line in log.read_text(errors="replace").splitlines()
            if not line.startswith("INFO:") and "Session terminated" not in line and line.strip()
        ]
        print(f"--- {log}\n" + "\n".join(content[-60:]), file=sys.stderr)


# ------------------------------------------------------------------ the scenario


def several_people(owner: Client, member: Client, third: Client) -> None:
    """One Project shared with sam and dana at once (protocol/project-links.md 16)."""
    step("Three Libraries: one Project shared with sam and dana (protocol/project-links.md 16)")
    as_thoughts("/srv/thoughts/venv/bin/thoughts-admin", "--library", "dana", "invite", "dana")
    team_id = "new:" + str(uuid.uuid4())
    owner.change(team_id, "create", name="Team notes", source_folder=None)
    team = owner.project(team_id)["source_folders"][0]["project"]
    team_notes, caption = team + "/tex/source/team.tex", team + "/tex/fragments/caption.tex"
    paragraphs = "\n\n".join(f"Paragraph {name}." for name in ("one", "two", "three", "four", "five"))
    owner.write(team_notes, standalone(paragraphs))
    owner.write(caption, "A caption.\n")
    owner.change(team_id, "include_source", source_file=team_notes, new_document_id=str(uuid.uuid4()))
    document_id = listed(owner, team_id)[team_notes]["document_id"]
    shared = {}
    for name in ("sam", "dana"):
        answer = owner.ok("POST", "/v1/project-shares", {"project_id": team_id, "username": name})
        check(answer["state"] == "shared" and answer["username"] == name, f"shared with {name}: {answer}")
        shared[name] = answer["link_id"]
    again = owner.call("POST", "/v1/project-shares", {"project_id": team_id, "username": "sam"})
    check(
        again[0] == 409 and again[1]["error_code"] == "project_link_exists" and "sam" in again[1]["detail"],
        f"the same person twice: {again}",
    )
    for address in ("ana@example.org", "ben@example.org"):
        invited = owner.ok("POST", "/v1/project-shares", {"project_id": team_id, "email": address})
        check(invited["state"] == "invited", f"invitation to {address}: {invited}")
    listing = owner.ok("GET", "/v1/project-shares?project_id=" + urllib.parse.quote(team_id))
    check(
        sorted(share["username"] for share in listing["shares"]) == ["dana", "sam"]
        and sorted(row["email"] for row in listing["invitations"]) == ["ana@example.org", "ben@example.org"],
        f"GET /v1/project-shares lists both people and both invitations: {listing}",
    )
    for row in listing["invitations"]:
        owner.ok("DELETE", "/v1/project-invitations/" + row["invitation_id"])
    seen = member.ok("GET", "/v1/project-shares?project_id=" + urllib.parse.quote(team_id))
    check(
        seen["shared_with_you_by"] == "taylor" and seen["also_shared_with"] == ["dana"],
        f"sam sees who else has it: {seen}",
    )
    everyone = (owner, member, third)

    def same(path: str, expected: str | None) -> bool:
        return all(client.text(path) == expected for client in everyone)

    wait_for(lambda: same(team_notes, standalone(paragraphs)), 15, "both copies seeded", interval=0.1)
    check(
        {link["peer_username"] for link in owner.links() if link["project_id"] == team_id}
        == {"sam", "dana"},
        "the owner lists one link per person",
    )
    check(
        [(link["role"], link["peer_username"]) for link in third.links()] == [("member", "taylor")],
        "dana lists his own link",
    )
    passed("shared with sam and with dana from the apps' route, two invitations waiting beside them")

    # Each person's edit reaches the two others; a member's goes through the owner's Library.
    text, hops = standalone(paragraphs), []
    for who in everyone * 2:
        text = text.replace("\\end{document}", f"% {who.name} was here ({len(hops)})\n\\end{{document}}")
        who.write(team_notes, text)
        _, took = wait_for(
            lambda text=text: same(team_notes, text), 10, f"{who.name}'s edit everywhere", interval=0.01
        )
        hops.append((who.name, took))
    print("edit -> every Library: " + ", ".join(f"{name} {took * 1000:.0f} ms" for name, took in hops))
    check(max(took for _, took in hops) < 2 * LATENCY_LIMIT, "an edit took too long to reach everyone")
    passed("each person's edit reached both others (a member's through the owner's Library)")

    # sam and dana change different paragraphs at the same moment: everyone ends with both.
    answers = at_once(
        (
            member,
            "POST",
            "/v1/sources/apply",
            member.prepare(team_notes, text.replace("Paragraph two.", "Paragraph two, sam.")),
        ),
        (
            third,
            "POST",
            "/v1/sources/apply",
            third.prepare(team_notes, text.replace("Paragraph four.", "Paragraph four, dana.")),
        ),
    )
    check(all(status == 200 for status, _ in answers), f"simultaneous writes: {answers}")

    def merged() -> str | None:
        found = owner.text(team_notes)
        return (
            found
            if found and "two, sam" in found and "four, dana" in found and same(team_notes, found)
            else None
        )

    text, took = wait_for(merged, 15, "both members' paragraphs everywhere", interval=0.05)
    print(f"two members' simultaneous edits converged in {took * 1000:.0f} ms")
    passed("simultaneous edits of different paragraphs by sam and dana converge in all three Libraries")

    # sam deletes the caption while dana edits it: the edit wins everywhere.
    at_once(
        (
            member,
            "POST",
            "/v1/source-publications",
            {
                "publication_id": str(uuid.uuid4()),
                "mutations": [
                    {
                        "action": "delete",
                        "operation_id": str(uuid.uuid4()),
                        "device_sequence": member.next(),
                        "path": caption,
                        "base_revision": member.source(caption)["revision"],
                        "base_sha256": sha256(b"A caption.\n"),
                        "base_object_sha256": member.upload(b"A caption.\n"),
                        "client_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                ],
            },
        ),
        (third, "POST", "/v1/sources/apply", third.prepare(caption, "A caption, dana's words.\n")),
    )
    wait_for(
        lambda: same(caption, "A caption, dana's words.\n"),
        15,
        "the edit beats the deletion",
        interval=0.05,
    )
    passed("dana's edit beat sam's deletion in all three Libraries")

    # Both members change the same line: one conflict in the owner's Library, which the owner resolves.
    for attempt in range(1, 6):
        current = owner.text(team_notes)
        line = next(line for line in current.splitlines() if line.startswith("Paragraph one"))
        answers = at_once(
            (
                member,
                "POST",
                "/v1/sources/apply",
                member.prepare(team_notes, current.replace(line, f"Paragraph one, sam ({attempt}).")),
            ),
            (
                third,
                "POST",
                "/v1/sources/apply",
                third.prepare(team_notes, current.replace(line, f"Paragraph one, dana ({attempt}).")),
            ),
        )
        check(all(status == 200 for status, _ in answers), f"clashing writes: {answers}")
        if all(answer["outcome"] == "applied" for _, answer in answers):
            break
        for client in everyone:
            for conflict in client.conflicts():
                client.resolve(conflict, owner.text(team_notes))
    in_owner, took = wait_for(
        lambda: open_conflicts(owner, team_notes) or None, 15, "the clash in the owner's Library"
    )
    print(f"the members' clash was a conflict in the owner's Library after {took * 1000:.0f} ms")
    check(len(in_owner) == 1, f"one conflict in the owner's Library: {in_owner}")
    resolved = (
        owner.text(team_notes)
        .replace(f"Paragraph one, sam ({attempt}).", "Paragraph one, both.")
        .replace(f"Paragraph one, dana ({attempt}).", "Paragraph one, both.")
    )
    owner.resolve(in_owner[0], resolved)
    wait_for(
        lambda: same(team_notes, resolved) and not any(open_conflicts(c, team_notes) for c in everyone),
        15,
        "the owner's resolution everywhere, no conflict left",
        interval=0.05,
    )
    passed("a clash of the two members was one conflict, resolved by the owner for everyone")

    # sam's comment reaches dana naming sam, through the owner's Library.
    pdf_sha = member.upload(pdf_bytes(), "application/pdf")
    payload = comment_payload(
        "c-team-1", "Sam asks dana.", document_id, pdf_sha, at="2026-11-29T15:00:00Z", author="Sam"
    )
    payload["origin"]["collection"] = "team"
    check(post_comment(member, payload)["outcome"] == "applied", "sam's comment")

    def dana_has_it():
        changes, _ = changes_after(third, 0)
        return next(
            (
                change
                for change in changes
                if change["entity_type"] == "logical_comment" and change["entity_id"] == "c-team-1"
            ),
            None,
        )

    change, took = wait_for(dana_has_it, 15, "sam's comment in dana's Library", interval=0.1)
    check(
        change["payload"].get("shared_author") == {"username": "sam"}, f"named after sam: {change['payload']}"
    )
    print(f"sam's comment reached dana in {took * 1000:.0f} ms, by sam")
    passed("sam's comment reached dana through the owner's Library, naming sam")

    for name in ("sam", "dana"):
        report = admin("audit-project-link", team_id, "--owner-library", "default", "--with", name)
        check(not report["problems"], f"audit of {name}'s link: {report['problems']}")
    passed("audit-project-link is clean for both people")

    # Stopping the share with sam leaves dana following; dana leaving ends only his link.
    owner.ok("DELETE", "/v1/project-shares/" + shared["sam"])
    frozen = member.text(team_notes)
    later = resolved.replace("\\end{document}", "% after sam\n\\end{document}")
    owner.write(team_notes, later)
    wait_for(lambda: third.text(team_notes) == later, 10, "dana still follows")
    time.sleep(1)
    check(member.text(team_notes) == frozen, "sam's copy is frozen")
    third.change(team_id, "remove")
    wait_for(
        lambda: (
            [
                (link["status"], link["end_reason"])
                for link in owner.links()
                if link["link_id"] == shared["dana"]
            ]
            == [("ended", "leave")]
        ),
        10,
        "dana left",
    )
    check(owner.project(team_id) is not None and owner.text(team_notes) == later, "the owner's Project stays")
    states = {
        link["peer_username"]: (link["status"], link["end_reason"])
        for link in owner.links()
        if link["project_id"] == team_id
    }
    check(
        states == {"sam": ("ended", "revoke"), "dana": ("ended", "leave")},
        f"each link ended alone: {states}",
    )
    passed("stopping sam's share left dana following; dana leaving ended only his link")


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)
    step("Build sandbox (bubblewrap) in this container")
    probe = server_python(
        "import pathlib, subprocess, tempfile\n"
        "from thoughts_server import build_sandbox\n"
        "folder = pathlib.Path(tempfile.mkdtemp())\n"
        "command, environment = build_sandbox.wrap(['/usr/bin/true'], environment={}, cwd=folder, "
        "writable=[folder])\n"
        "result = subprocess.run(command, env=environment, capture_output=True, text=True)\n"
        "print(result.returncode, result.stderr.strip().splitlines()[-1] if result.stderr.strip() else '')\n"
    ).strip()
    sandbox_works = probe.split(" ", 1)[0] == "0"
    print(f"bwrap with the build sandbox's own options, as the thoughts account: {probe!r}")
    if sandbox_works:
        passed("the build sandbox works in this container")
    else:
        print(
            "NOTE: the build sandbox cannot run in this container (user namespaces). Every Library keeps "
            "THOUGHTS_SANDBOX_BUILDS=true, so share-project is allowed; builds use the development "
            "renderer (THOUGHTS_RENDERER_BACKEND=development, THOUGHTS_ALLOW_DEVELOPMENT_BUILDS=true), "
            "which compiles nothing. Real sandboxed builds of a shared Project must be checked on Fedora."
        )

    step("The member's Library: create-library.sh sam --apply --login sam")
    result = run(["/src/deploy/fedora/create-library.sh", "sam", "--apply", "--login", "sam"])
    check(b"invite link for sam" in result.stdout, "create-library.sh --login sam")
    wait_health()
    # The owner signs in as taylor: the refusals name the owner by this login.
    as_thoughts("/srv/thoughts/venv/bin/thoughts-admin", "invite", "taylor")
    passed("Library sam with the login sam; the default Library has the login taylor")

    step("Migration 0039_project_links on PostgreSQL in both Libraries")
    systemctl("stop", *[service + ".service" for service in SERVICES])
    for database in ("thoughts", "thoughts_lib_sam"):
        as_thoughts(
            "env",
            f"THOUGHTS_DATABASE_URL=postgresql+psycopg:///{database}",
            "/srv/thoughts/venv/bin/alembic",
            "-c",
            "alembic.ini",
            "downgrade",
            "0038_review_drafts",
        )
        check(
            scalar(database, "SELECT to_regclass('project_links') IS NULL") == "t", f"{database}: downgrade"
        )
    if not sandbox_works:
        with open(ENV_FILE, "a") as output:
            output.write(
                "\n# library-test: bubblewrap cannot run in this container; compile nothing.\n"
                "THOUGHTS_RENDERER_BACKEND=development\nTHOUGHTS_ALLOW_DEVELOPMENT_BUILDS=true\n"
            )
    upgraded = as_thoughts("/srv/thoughts/venv/bin/alembic", "-c", "alembic.ini", "upgrade", "head")
    check(b"0038_review_drafts -> 0039_project_links" in upgraded.stderr, "default: alembic upgrade head")
    libraries = as_thoughts(
        "/srv/thoughts/venv/bin/thoughts-admin",
        "upgrade-library-databases",
        "--alembic-config",
        "/srv/thoughts/app/alembic.ini",
    )
    check(b"0038_review_drafts -> 0039_project_links" in libraries.stderr, "sam: upgrade-library-databases")
    # Later migrations (0040_project_sharing, 0041_restore_build_inputs, ...) follow 0039: every Library
    # ends at the head.
    heads = as_thoughts("/srv/thoughts/venv/bin/alembic", "-c", "alembic.ini", "heads")
    head = heads.stdout.decode().split()[0]
    for database in ("thoughts", "thoughts_lib_sam", "thoughts_lib_dana"):
        version = scalar(database, "SELECT version_num FROM alembic_version")
        tables = scalar(
            database,
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_name IN ('project_links', 'project_link_paths')",
        )
        print(f"{database}: alembic {version}, link tables {tables}")
        check(version == head and tables == "2", f"{database}: schema (head {head})")
    systemctl("start", *[service + ".service" for service in SERVICES])
    wait_health()
    passed(f"0038 -> 0039 -> {head} by alembic upgrade head (default) and upgrade-library-databases (sam)")

    owner = Client("taylor", create_device(None, "taylor-mac"))
    member = Client("sam", create_device("sam", "sam-mac"))
    tokens = json.loads(Path("/root/thoughts-library-dana-devices.json").read_text())["devices"]
    third = Client("dana", tokens["dana-windows-source-sync"])
    for client in (owner, member, third):
        routed(client)

    step("The member's own Project and the third Library, before")
    own_id = "new:" + str(uuid.uuid4())
    member.change(own_id, "create", name="Sam's own notes", source_folder=None)
    own_folder = member.project(own_id)["source_folders"][0]["project"]
    member.write(
        own_folder + "/tex/source/own.tex",
        "\\documentclass{article}\n\\begin{document}\nSam's own text.\n\\end{document}\n",
    )
    member.change(
        own_id,
        "include_source",
        source_file=own_folder + "/tex/source/own.tex",
        new_document_id=str(uuid.uuid4()),
    )
    own_before = fingerprint("thoughts_lib_sam", own_folder)
    own_record_before = member.project(own_id)
    third.write("docs-dana-notes/tex/source/mine.tex", "Dana's own.\n")
    third_projects = sorted(project["name"] for project in third.projects())
    third_counts = psql(
        "thoughts_lib_dana",
        "SELECT (SELECT count(*) FROM operations), "
        "(SELECT count(*) FROM source_files), "
        "(SELECT count(*) FROM entities), (SELECT count(*) FROM objects)",
    )
    passed(f"sam has {own_folder} ({len(own_before)} sources); dana has {third_projects}")

    step("The owner's Project with a LaTeX source folder, made through the API")
    project_id = "new:" + str(uuid.uuid4())
    owner.change(project_id, "create", name="Shared math", source_folder=None)
    folder = owner.project(project_id)["source_folders"][0]["project"]
    notes = folder + "/tex/source/notes.tex"
    figure = folder + "/tex/fragments/figure.tex"
    owner.write(notes, NOTES)
    owner.write(figure, "A figure caption.\n")
    owner.change(project_id, "include_source", source_file=notes, new_document_id=str(uuid.uuid4()))
    bulk = {
        f"{folder}/tex/fragments/part-{number:03d}.tex": f"Part {number}.\n" for number in range(BULK_FILES)
    }
    started = time.monotonic()
    owner.publish(bulk)
    print(f"{BULK_FILES} fragments published in one publication in {time.monotonic() - started:.1f} s")
    pdf = pdf_bytes()
    pdf_sha = owner.upload(pdf, "application/pdf")
    pdf_document = str(uuid.uuid4())
    owner.ok(
        "POST",
        "/v1/library/imports",
        {"document_id": pdf_document, "filename": "shared-paper.pdf", "object_sha256": pdf_sha},
    )
    owner.change(project_id, "import", filename="shared-paper.pdf", sha256=pdf_sha, name="Shared paper")
    page = b"<!doctype html><title>tangent</title><p>A tangent.</p>\n"
    page_sha = owner.upload(page, "text/html")
    owner.ok(
        "POST",
        "/v1/html-pages",
        {
            "operation_id": str(uuid.uuid4()),
            "folder": folder,
            "changes": [
                {"path": folder + "/tex/support/html/tangent.html", "sha256": page_sha, "base_sha256": None}
            ],
        },
    )
    original = owner.project(project_id)
    manifest = f".thoughts/projects/{sha256(project_id.encode())}/default/thoughts-project.json"
    check(owner.sha(manifest) is not None, "the Project's configuration")
    passed(
        f"{folder}: notes.tex with two proposals, a fragment, an imported PDF and an HTML page; "
        f"{len(original['documents'])} documents"
    )

    step("share-project refusals")
    refused = admin(
        "share-project", "Shared math", "--owner-library", "default", "--with", "nobody", expect=1
    )
    check(refused["error_code"] == "project_link_unknown_member", f"unknown member: {refused}")
    result = as_thoughts(
        "env",
        "THOUGHTS_SANDBOX_BUILDS=false",
        "/srv/thoughts/venv/bin/thoughts-admin",
        "share-project",
        "Shared math",
        "--owner-library",
        "default",
        "--with",
        "sam",
        check_code=False,
    )
    check(
        result.returncode == 1 and json.loads(result.stdout)["error_code"] == "project_link_sandbox_off",
        f"unsandboxed default Library: {result.stdout!r}",
    )
    for database in ("thoughts", "thoughts_lib_sam"):
        check(
            scalar(database, "SELECT count(*) FROM project_links") == "0",
            f"{database}: no link after refusals",
        )
    passed("an unknown member and an unsandboxed default Library are refused; nothing was written")

    step("share-project Shared math --with sam")
    started = time.monotonic()
    report = admin("share-project", "Shared math", "--owner-library", "default", "--with", "sam")
    print(
        f"share-project took {time.monotonic() - started:.2f} s: "
        + json.dumps({key: value for key, value in report.items() if key not in {"folders"}}, sort_keys=True)
    )
    check(
        report["status"] == "active" and report["member_library"] == "sam" and report["errors"] == {},
        "share report",
    )
    link_id = report["link_id"]
    replica = member.project(project_id)
    check(replica is not None and replica["name"] == "Shared math", "the replica is listed in sam's Library")
    check(replica["source_folders"] == original["source_folders"], "same source folders")
    check(
        [d["document_id"] for d in replica["documents"]] == [d["document_id"] for d in original["documents"]],
        "same document IDs",
    )
    for path in (notes, figure, manifest, folder + "/tex/support/thoughts_html_attachments.txt"):
        check(member.sha(path) == owner.sha(path) is not None, f"{path} copied")
    copies = {tuple(row) for row in fingerprint("thoughts_lib_sam", folder)}
    originals = {tuple(row) for row in fingerprint("thoughts", folder)}
    check(
        {(row[0], row[2]) for row in copies} == {(row[0], row[2]) for row in originals}
        and len(copies) >= BULK_FILES + 4,
        f"all {len(originals)} sources of the folder copied",
    )
    check(member.object(pdf_sha) == pdf, "the imported PDF's bytes")
    library = member.ok("GET", "/v1/library")
    check(
        "shared-paper.pdf" in {entry["filename"] for entry in library["publications"]},
        "the PDF's publication",
    )
    check(member.object(page_sha) == page, "the HTML page's bytes")
    check(
        proposal_status("thoughts_lib_sam", "agent-link-accept") == "pending",
        "the proposal is pending in sam",
    )
    owner_device = scalar("thoughts", f"SELECT device_id FROM project_links WHERE id = '{link_id}'")
    member_device = scalar("thoughts_lib_sam", f"SELECT device_id FROM project_links WHERE id = '{link_id}'")
    passed(f"link {link_id}: sources, the PDF, the HTML page and the proposal are in sam's Library")
    # The API's link service finds new links every 2 s (protocol/project-links.md 4.4): it has compared
    # this one once the link's last comparison is newer than its activation by share-project.
    _, took = wait_for(
        lambda: (
            scalar(
                "thoughts", f"SELECT last_synced_at > updated_at FROM project_links WHERE id = '{link_id}'"
            )
            == "t"
        ),
        10,
        "the API's link service picks up the link",
        interval=0.05,
    )
    print(f"the API's link service had compared the new link {took:.2f} s after the checks above")

    step("Edits cross both ways (latency from the write's answer to the other Library's GET)")
    text = owner.text(notes)
    counts_before = (
        int(
            scalar("thoughts_lib_sam", f"SELECT count(*) FROM operations WHERE device_id = '{member_device}'")
        ),
        int(scalar("thoughts", f"SELECT count(*) FROM operations WHERE device_id = '{owner_device}'")),
    )
    to_member, to_owner = [], []
    for round_number in range(1, LATENCY_ROUNDS + 1):
        text = text.replace("\\end{document}\n", f"% owner, round {round_number}\n\\end{{document}}\n")
        owner.write(notes, text)
        expected = sha256(text.encode())
        _, took = wait_for(
            lambda expected=expected: member.sha(notes) == expected,
            10,
            f"owner's round {round_number} in sam",
        )
        to_member.append(took)
        text = text.replace("\\end{document}\n", f"% member, round {round_number}\n\\end{{document}}\n")
        member.write(notes, text)
        expected = sha256(text.encode())
        _, took = wait_for(
            lambda expected=expected: owner.sha(notes) == expected,
            10,
            f"member's round {round_number} in default",
        )
        to_owner.append(took)
    proof = folder + "/tex/fragments/proof.tex"
    member.write(proof, "A proof sam wrote.\n")
    _, new_file = wait_for(lambda: owner.text(proof) == "A proof sam wrote.\n", 10, "sam's new file")
    member.delete(proof)
    _, deletion = wait_for(lambda: owner.source(proof)["deleted"], 10, "sam's deletion")
    for label, samples in (("default -> sam", to_member), ("sam -> default", to_owner)):
        print(
            f"latency {label}: "
            + ", ".join(f"{sample * 1000:.0f} ms" for sample in samples)
            + f" (median {statistics.median(samples) * 1000:.0f} ms, max {max(samples) * 1000:.0f} ms)"
        )
    print(f"latency of sam's new file: {new_file * 1000:.0f} ms, of its deletion: {deletion * 1000:.0f} ms")
    check(max(to_member + to_owner + [new_file, deletion]) < LATENCY_LIMIT, "an edit took too long")
    time.sleep(1)
    counts_after = (
        int(
            scalar("thoughts_lib_sam", f"SELECT count(*) FROM operations WHERE device_id = '{member_device}'")
        ),
        int(scalar("thoughts", f"SELECT count(*) FROM operations WHERE device_id = '{owner_device}'")),
    )
    print(
        f"link device writes: {counts_after[0] - counts_before[0]} in sam, "
        f"{counts_after[1] - counts_before[1]} in default"
    )
    check(
        counts_after[0] - counts_before[0] == LATENCY_ROUNDS
        and counts_after[1] - counts_before[1] == LATENCY_ROUNDS + 2,
        "each change made exactly one write in the other Library (no echo)",
    )
    passed(f"every edit crossed within {LATENCY_LIMIT} s, once, without echo")

    step("Proposal decisions travel")
    text = member.text(notes)
    accepted = text.replace(PROPOSAL_ACCEPT, "Third paragraph, clarified.")
    member.write(notes, accepted, claims=[claim(notes, text, "agent-link-accept", "accept")])
    check(proposal_status("thoughts_lib_sam", "agent-link-accept") == "accepted", "accepted in sam")
    _, took = wait_for(
        lambda: owner.sha(notes) == sha256(accepted.encode()), 10, "the accepted text in default"
    )
    wait_for(lambda: proposal_status("thoughts", "agent-link-accept") == "accepted", 5, "accepted in default")
    print(f"sam's accept reached default in {took * 1000:.0f} ms")
    rejected = accepted.replace(PROPOSAL_REJECT, "Fifth paragraph.")
    owner.write(notes, rejected, claims=[claim(notes, accepted, "agent-link-reject", "reject")])
    _, took = wait_for(lambda: member.sha(notes) == sha256(rejected.encode()), 10, "the rejected text in sam")
    wait_for(
        lambda: proposal_status("thoughts_lib_sam", "agent-link-reject") == "rejected", 5, "rejected in sam"
    )
    print(f"the owner's reject reached sam in {took * 1000:.0f} ms")
    check(proposal_status("thoughts", "agent-link-reject") == "rejected", "rejected in default")
    passed("sam's accept is an accept in default; the owner's reject is a reject in sam")

    step("Comments cross both ways (protocol/project-links.md 15)")
    comment_writes = (
        "SELECT count(*) FROM operations WHERE device_id = '{device}' AND entity_type = 'logical_comment'"
    )
    writes_before = (
        int(scalar("thoughts", comment_writes.format(device=owner_device))),
        int(scalar("thoughts_lib_sam", comment_writes.format(device=member_device))),
    )
    _, owner_cursor = changes_after(owner, 0)
    _, member_cursor = changes_after(member, 0)
    seen: dict[str, dict[str, dict]] = {"default": {}, "sam": {}}

    def latest(client: Client, name: str, comment_id: str) -> dict | None:
        nonlocal owner_cursor, member_cursor
        cursor = owner_cursor if name == "default" else member_cursor
        found, cursor = changes_after(client, cursor)
        if name == "default":
            owner_cursor = cursor
        else:
            member_cursor = cursor
        for change in found:
            if change["entity_type"] == "logical_comment":
                seen[name][change["entity_id"]] = change
        return seen[name].get(comment_id)

    def arrived(client: Client, name: str, comment_id: str, **wanted) -> dict | None:
        change = latest(client, name, comment_id)
        payload = (change or {}).get("payload") or {}
        return change if change and all(payload.get(key) == value for key, value in wanted.items()) else None

    root = comment_payload(
        "c-link-root", "Is this the right paper?", pdf_document, pdf_sha, at="2026-11-27T12:00:00Z",
        author="Taylor",
    )
    root_result = post_comment(owner, root)
    change, took = wait_for(
        lambda: arrived(member, "sam", "c-link-root", contents="Is this the right paper?"),
        10,
        "the owner's comment in sam's /v1/changes",
    )
    print(f"the owner's comment reached sam's /v1/changes in {took * 1000:.0f} ms")
    check(
        change["payload"].get("shared_author") == {"username": "taylor"},
        f"shared_author: {change['payload']}",
    )
    check(
        change["device_id"] == member_device and change["provenance"].startswith("project-link:"),
        "provenance",
    )
    check(change["payload"]["origin"]["pdf_sha256"] == pdf_sha, "the same origin")
    reply = comment_payload(
        "c-link-reply", "Yes, section 3.", pdf_document, pdf_sha, at="2026-11-27T12:01:00Z", author="Sam",
        parent="c-link-root",
    )
    post_comment(member, reply)
    change, took = wait_for(
        lambda: arrived(owner, "default", "c-link-reply", contents="Yes, section 3."),
        10,
        "sam's reply in the owner's /v1/changes",
    )
    print(f"sam's reply reached the owner's /v1/changes in {took * 1000:.0f} ms")
    check(change["payload"].get("shared_author") == {"username": "sam"}, "the reply names sam")
    deletion = {**root, "deleted": True, "updated_at": "2026-11-27T12:02:00Z"}
    post_comment(owner, deletion, base_revision=root_result["entity_revision"])

    def thread_deleted() -> bool:
        return all(
            arrived(client, name, comment_id, deleted=True)
            for client, name in ((owner, "default"), (member, "sam"))
            for comment_id in ("c-link-root", "c-link-reply")
        )

    _, took = wait_for(thread_deleted, 10, "the deleted thread in both Libraries")
    print(f"the owner's deletion of the thread reached sam in {took * 1000:.0f} ms")
    time.sleep(1)
    writes_after = (
        int(scalar("thoughts", comment_writes.format(device=owner_device))),
        int(scalar("thoughts_lib_sam", comment_writes.format(device=member_device))),
    )
    print(f"link device comment writes: {writes_after[1] - writes_before[1]} in sam, "
          f"{writes_after[0] - writes_before[0]} in default")
    check(
        (writes_after[0] - writes_before[0], writes_after[1] - writes_before[1]) == (1, 2),
        "each comment change was written once in the other Library (no echo)",
    )
    check(
        not psql(
            "thoughts",
            "SELECT path FROM project_link_paths WHERE path LIKE 'thoughts-link:comment/%' "
            "AND last_error IS NOT NULL",
        )
        and len(
            psql("thoughts", "SELECT path FROM project_link_paths WHERE path LIKE 'thoughts-link:comment/%'")
        )
        == 2,
        "one base per comment, no error",
    )
    passed(
        "the owner's comment reached sam's /v1/changes naming its author, sam's reply reached the owner, "
        "the deleted thread is deleted in both; each change written once"
    )

    step("Document comments made with Comment… cross both ways (protocol/project-links.md 15.5)")
    feedback_writes = (
        "SELECT count(*) FROM operations WHERE device_id = '{device}' AND entity_type = 'document_feedback'"
    )
    feedback_before = (
        int(scalar("thoughts", feedback_writes.format(device=owner_device))),
        int(scalar("thoughts_lib_sam", feedback_writes.format(device=member_device))),
    )
    _, owner_feedback_cursor = changes_after(owner, 0)
    _, member_feedback_cursor = changes_after(member, 0)
    feedback_seen: dict[str, dict[str, dict]] = {"default": {}, "sam": {}}

    def feedback_arrived(client: Client, name: str, feedback_id: str, **wanted) -> dict | None:
        nonlocal owner_feedback_cursor, member_feedback_cursor
        cursor = owner_feedback_cursor if name == "default" else member_feedback_cursor
        found, cursor = changes_after(client, cursor)
        if name == "default":
            owner_feedback_cursor = cursor
        else:
            member_feedback_cursor = cursor
        for change in found:
            if change["entity_type"] == "document_feedback":
                feedback_seen[name][change["entity_id"]] = change
        change = feedback_seen[name].get(feedback_id)
        payload = (change or {}).get("payload") or {}
        return change if change and all(payload.get(key) == value for key, value in wanted.items()) else None

    picture = b"\x89PNG\r\n\x1a\n a picture of a page of notes, library-test"
    picture_sha = owner.upload(picture, "image/png")
    question_id = str(uuid.uuid4())
    post_feedback(
        owner,
        feedback_payload(
            question_id,
            "What is this ?",
            pdf_document,
            pdf_sha,
            at="2026-11-27T12:10:00Z",
            pictures=[{"object_sha256": picture_sha, "media_type": "image/png", "width": 20, "height": 10}],
        ),
    )
    change, took = wait_for(
        lambda: feedback_arrived(member, "sam", question_id, comment="What is this ?"),
        10,
        "the owner's document comment in sam's /v1/changes",
    )
    print(f"the owner's document comment reached sam's /v1/changes in {took * 1000:.0f} ms")
    check(
        change["payload"].get("shared_author") == {"username": "taylor"},
        f"shared_author: {change['payload']}",
    )
    check(
        change["device_id"] == member_device and change["provenance"].startswith("project-link:"),
        "provenance",
    )
    check(member.object(picture_sha) == picture, "sam's Library serves the picture")
    # Sam's desktop sends back the whole record it has, shared_author included, resolving it.
    received = change["payload"]
    post_feedback(
        member,
        {
            **received,
            "comment": "What is this ? Answered in section 3.",
            "resolved_at": "2026-11-27T12:11:00Z",
            "revision": received["revision"] + 1,
            "updated_at": "2026-11-27T12:11:00Z",
        },
    )
    change, took = wait_for(
        lambda: feedback_arrived(owner, "default", question_id, resolved_at="2026-11-27T12:11:00Z"),
        10,
        "sam's resolution in the owner's /v1/changes",
    )
    print(f"sam's edit and resolution reached the owner's /v1/changes in {took * 1000:.0f} ms")
    check(
        change["payload"]["comment"] == "What is this ? Answered in section 3."
        and "shared_author" not in change["payload"],
        f"the owner's record: {change['payload']}",
    )
    check(
        feedback_arrived(member, "sam", question_id, shared_author={"username": "taylor"}),
        "sam's write kept the server's shared_author",
    )
    like_id = str(uuid.uuid4())
    post_feedback(
        owner,
        feedback_payload(
            like_id, "", pdf_document, pdf_sha, at="2026-11-27T12:12:00Z", polarity="positive", kind=None
        ),
    )
    revision = int(
        scalar(
            "thoughts",
            "SELECT revision FROM entities WHERE entity_type = 'document_feedback' "
            f"AND entity_id = '{question_id}'",
        )
    )
    owners_record = feedback_seen["default"][question_id]["payload"]
    post_feedback(
        owner,
        {
            **owners_record,
            "deleted": True,
            "deleted_at": "2026-11-27T12:13:00Z",
            "revision": revision + 1,
            "updated_at": "2026-11-27T12:13:00Z",
        },
    )
    _, took = wait_for(
        lambda: feedback_arrived(member, "sam", question_id, deleted=True),
        10,
        "the owner's deletion in sam's /v1/changes",
    )
    print(f"the owner's deletion of the document comment reached sam in {took * 1000:.0f} ms")
    time.sleep(1)
    check(
        scalar(
            "thoughts_lib_sam",
            "SELECT count(*) FROM entities WHERE entity_type = 'document_feedback' "
            f"AND entity_id = '{like_id}'",
        )
        == "0",
        "the owner's like stays in the owner's Library",
    )
    feedback_after = (
        int(scalar("thoughts", feedback_writes.format(device=owner_device))),
        int(scalar("thoughts_lib_sam", feedback_writes.format(device=member_device))),
    )
    print(
        f"link device document comment writes: {feedback_after[1] - feedback_before[1]} in sam, "
        f"{feedback_after[0] - feedback_before[0]} in default"
    )
    check(
        (feedback_after[0] - feedback_before[0], feedback_after[1] - feedback_before[1]) == (1, 2),
        "each document comment change was written once in the other Library (no echo)",
    )
    check(
        not psql(
            "thoughts",
            "SELECT path FROM project_link_paths WHERE path LIKE 'thoughts-link:feedback/%' "
            "AND last_error IS NOT NULL",
        )
        and len(
            psql("thoughts", "SELECT path FROM project_link_paths WHERE path LIKE 'thoughts-link:feedback/%'")
        )
        == 1,
        "one base for the document comment, no error",
    )
    passed(
        "the owner's document comment reached sam naming its author with its picture, sam's edit sent back "
        "with shared_author resolved it in the owner's Library, the like stayed, the deletion crossed; "
        "each change written once"
    )

    step("A simultaneous edit of one paragraph: a mirrored conflict, resolved from each side")
    for round_number, closer in ((1, "owner"), (2, "member"), (3, "both"), (4, "member's discard")):
        in_owner, in_member, mine, theirs, took = clash(owner, member, notes, round_number)
        agreed = mine.replace(f"in the owner's words ({round_number}", f"in agreed words ({round_number}")
        if closer == "owner":
            owner.resolve(in_owner, agreed)
            others, wanted = [(member, "sam")], agreed
        elif closer == "member":
            member.resolve(in_member, agreed)
            others, wanted = [(owner, "default")], agreed
        elif closer == "both":
            # Both people resolve at the same moment, each in their own Library (5: "If both are
            # closed independently"); the link may also close the second one first.
            answers = at_once(
                (
                    owner,
                    "POST",
                    f"/v1/conflicts/{in_owner['id']}/resolve",
                    resolution(owner, in_owner, agreed),
                ),
                (
                    member,
                    "POST",
                    f"/v1/conflicts/{in_member['id']}/resolve",
                    resolution(member, in_member, agreed),
                ),
            )
            print(f"round 3: both resolutions answered {[status for status, _ in answers]}")
            check(answers[0][0] == 200 and answers[1][0] in {200, 409}, f"resolutions: {answers}")
            others, wanted = [(owner, "default"), (member, "sam")], agreed
        else:
            # A discard keeps the discarding side's text, so it wins in both Libraries.
            member.ok(
                "POST",
                f"/v1/conflicts/{in_member['id']}/discard",
                {
                    "expected_revision": in_member["expected_revision"],
                    "expected_sha256": in_member["current_sha256"],
                },
            )
            others, wanted = [(owner, "default")], theirs
        resolved = 0.0
        for other, other_name in others:
            _, resolved = wait_for(
                lambda other=other, wanted=wanted: (
                    other.sha(notes) == sha256(wanted.encode()) and not other.conflicts()
                ),
                10,
                f"round {round_number}: the resolution in {other_name}",
            )
        check(owner.conflicts() == [] and member.conflicts() == [], "no conflict left")
        check(owner.text(notes) == member.text(notes) == wanted, "both have the resolution")
        print(
            f"round {round_number}: conflict shown in both after {took * 1000:.0f} ms; "
            f"closed by the {closer}, in the other Library after {resolved * 1000:.0f} ms"
        )
    # sam's app writes against the version it read, after the owner's change of the same paragraph
    # was installed in sam's Library: an ordinary conflict of sam's Library only, as with two devices.
    text = member.text(notes)
    line = next(line for line in text.splitlines() if line.startswith("Second paragraph"))
    stale = member.prepare(notes, text.replace(line, "Second paragraph in sam's words, from a stale read."))
    mine = text.replace(line, "Second paragraph in the owner's words, before sam's stale write.")
    owner.write(notes, mine)
    wait_for(lambda: member.sha(notes) == sha256(mine.encode()), 10, "the owner's change in sam")
    check(member.send(stale)["outcome"] == "conflict", "sam's stale write meets the installed change")
    time.sleep(1)
    [own_conflict] = member.conflicts()
    check(owner.conflicts() == [] and owner.text(notes) == mine, "nothing mirrored to the owner")
    agreed = mine.replace("in the owner's words, before sam's stale write", "after sam's stale write")
    member.resolve(own_conflict, agreed)
    wait_for(lambda: owner.sha(notes) == sha256(agreed.encode()), 10, "sam's resolution in default")
    check(owner.conflicts() == [] and member.conflicts() == [], "no conflict left after the stale write")
    print("round 5: sam's stale write was a conflict of sam's Library only; its resolution reached default")
    time.sleep(0.5)
    check(
        not psql(
            "thoughts",
            "SELECT path FROM project_link_paths WHERE owner_conflict_id IS NOT NULL "
            "OR member_conflict_id IS NOT NULL OR last_error IS NOT NULL",
        ),
        "the link's paths wait for no conflict and have no error",
    )
    text = owner.text(notes) + "% after the conflicts\n"
    owner.write(notes, text)
    wait_for(lambda: member.sha(notes) == sha256(text.encode()), 10, "an edit after the conflicts")
    passed(
        "mirrored conflicts closed from the owner, from the member, from both at once and by the member's "
        "discard; a stale write stays sam's own conflict; edits cross again"
    )

    step("Many edits of different paragraphs from both sides at once converge")
    paragraphs = {"owner": "Fourth paragraph", "member": "Sixth paragraph"}
    rounds, outcomes = 15, Counter()

    def editor(client, role):
        for number in range(1, rounds + 1):
            text = client.text(notes)
            line = next(line for line in text.splitlines() if line.startswith(paragraphs[role]))
            answer = client.write(notes, text.replace(line, f"{paragraphs[role]}, edit {number} of {role}."))
            outcomes[(role, answer["outcome"])] += 1
            time.sleep(0.03)

    started = time.monotonic()
    threads = [
        threading.Thread(target=editor, args=(client, role))
        for client, role in ((owner, "owner"), (member, "member"))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wrote = time.monotonic() - started
    expected = [f"{paragraphs[role]}, edit {rounds} of {role}." for role in ("owner", "member")]
    _, settled = wait_for(
        lambda: owner.sha(notes) == member.sha(notes) and all(line in owner.text(notes) for line in expected),
        15,
        "convergence",
    )
    print(
        f"{2 * rounds} writes in {wrote:.1f} s, outcomes {dict(outcomes)}; "
        f"equal in both {settled * 1000:.0f} ms after the last"
    )
    check(
        owner.conflicts() == [] and member.conflicts() == [], "no conflict from edits of different paragraphs"
    )
    check(
        not psql("thoughts", "SELECT path FROM project_link_paths WHERE last_error IS NOT NULL"),
        "no path error",
    )
    passed("both Libraries end with the last edit of each side")

    step("What sam may change, and what sam is still refused")
    document = next(
        d["document_id"] for d in member.project(project_id)["documents"] if d.get("source_file") == notes
    )
    revisions = (owner.project(project_id)["revision"], member.project(project_id)["revision"])
    # Moving a document of the shared Project to sam's own Project would remove it from the owner's.
    for action in ("plan_move_source_document", "move_source_document"):
        answer = member.change(
            project_id, action, expect=409, document_id=document, destination_project_id=own_id
        )
        check(
            answer.get("error_code") == "project_link_owner_only" and "taylor" in answer["detail"],
            f"{action}: {answer}",
        )
    # The configuration's exact bytes as the base (Client.text answers a JSON object re-encoded).
    snapshot = member.source(manifest)
    status, answer = member.call(
        "POST",
        "/v1/source-publications",
        {
            "publication_id": str(uuid.uuid4()),
            "mutations": [
                {
                    "action": "delete",
                    "operation_id": str(uuid.uuid4()),
                    "device_sequence": member.next(),
                    "path": manifest,
                    "base_revision": snapshot["revision"],
                    "base_sha256": snapshot["sha256"],
                    "base_object_sha256": snapshot["object_sha256"],
                    "client_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            ],
        },
    )
    check(
        status == 409
        and answer.get("error_code") == "project_link_owner_only"
        and "Remove the Project" in answer["detail"],
        f"deleting the configuration: {status} {answer}",
    )
    # A URL import into the replica is sam's to make now: this one stops at the address, not at the owner.
    status, answer = member.call(
        "POST",
        "/v1/library/url-imports",
        {"project": "Shared math", "name": "A paper", "url": "https://127.0.0.1/a.pdf"},
    )
    check(status == 422 and answer.get("error_code") == "address_refused", f"URL import: {status} {answer}")
    check(
        (owner.project(project_id)["revision"], member.project(project_id)["revision"]) == revisions,
        "refusals changed nothing",
    )
    check(member.sha(manifest) == owner.sha(manifest), "refusals changed no source")
    member.change(project_id, "set_review_kind", review_kind="project")
    member.change(project_id, "set_document_published", document_id=document, published=False)
    wait_for(
        lambda: any(
            d["document_id"] == document for d in owner.project(project_id).get("unpublished_documents", [])
        ),
        10,
        "sam's unpublish in default",
    )
    member.change(project_id, "set_document_published", document_id=document, published=True)
    wait_for(
        lambda: not owner.project(project_id).get("unpublished_documents"), 10, "sam's publish in default"
    )
    check(
        owner.project(project_id)["review_kind"] == "knowledge"
        and member.project(project_id)["review_kind"] == "project",
        "each keeps its own review kind",
    )
    passed(
        "moving out of the shared Project and deleting its configuration are refused with "
        "project_link_owner_only and the owner's name; a URL import, publish, unpublish and the review "
        "kind work from sam"
    )

    step("The owner's structure reaches sam")
    owner.change(project_id, "rename_document", document_id=document, name="The owner's title")
    owner.change(project_id, "add_source_folder", name="Figures")
    added = next(
        f["project"] for f in owner.project(project_id)["source_folders"] if f["folder"] == "Figures"
    )
    _, took = wait_for(
        lambda: (
            lambda replica: (
                replica is not None
                and added in [f["project"] for f in replica["source_folders"]]
                and json.loads(member.text(manifest)).get("document_names", {}).get(document)
                == "The owner's title"
            )
        )(member.project(project_id)),
        10,
        "the owner's rename and new folder in sam",
    )
    check(
        member.sha(added + "/.ThoughtIgnore") == owner.sha(added + "/.ThoughtIgnore") is not None,
        "the new folder's files",
    )
    member.write(added + "/tex/assets/plot.tex", "A plot sam drew.\n")
    wait_for(
        lambda: owner.text(added + "/tex/assets/plot.tex") == "A plot sam drew.\n",
        10,
        "sam's file in the new folder",
    )
    print(f"the owner's rename and new folder reached sam in {took * 1000:.0f} ms")
    passed(
        "a document renamed and a folder added by the owner reach sam; sam's file in that folder comes back"
    )

    step("More of what crosses after the share")
    later_pdf = pdf_bytes(width=210)
    later_sha = owner.upload(later_pdf, "application/pdf")
    owner.ok(
        "POST",
        "/v1/library/imports",
        {"document_id": str(uuid.uuid4()), "filename": "later-paper.pdf", "object_sha256": later_sha},
    )
    owner.change(project_id, "import", filename="later-paper.pdf", sha256=later_sha, name="Later paper")
    # The moment sam's configuration names the PDF, sam's Library has its bytes (4.2).
    wait_for(
        lambda: later_sha in member.text(manifest), 10, "the later PDF in sam's configuration", interval=0.002
    )
    status, _ = member.call("GET", "/v1/objects/" + later_sha)
    check(status == 200, f"sam's configuration names the later PDF before sam has it ({status})")
    wait_for(
        lambda: "later-paper.pdf" in {d.get("filename") for d in member.project(project_id)["documents"]},
        10,
        "the owner's later PDF in sam",
    )
    check(member.object(later_sha) == later_pdf, "the later PDF's bytes")
    later_id = next(
        d["document_id"]
        for d in owner.project(project_id)["documents"]
        if d.get("filename") == "later-paper.pdf"
    )
    owner.change(project_id, "remove_document", document_id=later_id)
    wait_for(
        lambda: "later-paper.pdf" not in {d.get("filename") for d in member.project(project_id)["documents"]},
        10,
        "the owner's removal of the later PDF in sam",
    )
    notes_pdf = next(
        d["filename"] for d in owner.project(project_id)["documents"] if d.get("source_file") == notes
    )
    for client, other, database, label in (
        (member, owner, "thoughts", "sam's"),
        (owner, member, "thoughts_lib_sam", "the owner's"),
    ):
        figure_bytes = f"\x89PNG {label} figure {uuid.uuid4()}".encode()
        snapshot = client.ok(
            "POST",
            "/v1/build-input-snapshots",
            {
                "target": notes_pdf,
                "project": folder,
                "entries": [
                    {
                        "path": folder + "/tex/assets/fig.png",
                        "sha256": client.upload(figure_bytes, "image/png"),
                        "size_bytes": len(figure_bytes),
                        "media_type": "image/png",
                        "role": "asset",
                    }
                ],
            },
        )
        wait_for(
            lambda database=database, snapshot=snapshot: (
                latest_snapshot(database, notes_pdf) == snapshot["sha256"]
            ),
            10,
            f"{label} build inputs in the other Library",
        )
        check(other.object(sha256(figure_bytes)) == figure_bytes, f"{label} figure's bytes")
    page = b"<!doctype html><title>sam</title><p>sam's page.</p>\n"
    page_path = folder + "/tex/support/html/sam.html"
    member.ok(
        "POST",
        "/v1/html-pages",
        {
            "operation_id": str(uuid.uuid4()),
            "folder": folder,
            "changes": [{"path": page_path, "sha256": member.upload(page, "text/html"), "base_sha256": None}],
        },
    )
    wait_for(
        lambda: (
            page_path
            in {
                entry["path"]
                for entry in owner.ok("GET", "/v1/html-pages?folder=" + urllib.parse.quote(folder))["pages"]
            }
        ),
        10,
        "sam's HTML page in default",
    )
    check(owner.object(sha256(page)) == page, "sam's page's bytes")
    # The owner changes a file at the moment sam deletes it: an edit wins over a deletion.
    target = folder + "/tex/fragments/part-000.tex"
    answers = at_once(
        (owner, "POST", "/v1/sources/apply", owner.prepare(target, "Changed by the owner.\n")),
        (
            member,
            "POST",
            "/v1/source-publications",
            {
                "publication_id": str(uuid.uuid4()),
                "mutations": [
                    {
                        "action": "delete",
                        "operation_id": str(uuid.uuid4()),
                        "device_sequence": member.next(),
                        "path": target,
                        "base_revision": member.source(target)["revision"],
                        "base_sha256": member.sha(target),
                        "base_object_sha256": member.sha(target),
                        "client_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                ],
            },
        ),
    )
    wait_for(
        lambda: owner.text(target) == member.text(target) == "Changed by the owner.\n",
        10,
        f"the edit wins over the deletion (answers {[status for status, _ in answers]})",
    )
    # A folder the owner adds that sam's Library already uses is blocked; text still crosses.
    operation_id = str(uuid.uuid4())
    taken = server_python(
        "import sys\nfrom thoughts_server.source_folder_names import import_folder_name\n"
        "print(import_folder_name('Tables', sys.argv[1]))",
        operation_id,
    ).strip()
    member.write(taken + "/own.tex", "sam's own folder.\n")
    owner.change(project_id, "add_source_folder", name="Tables", operation_id=operation_id)
    wait_for(lambda: owner.links()[0]["blocked_folders"] == [taken], 10, "the colliding folder is blocked")
    check(
        member.text(taken + "/own.tex") == "sam's own folder.\n"
        and taken not in [f["project"] for f in member.project(project_id)["source_folders"]],
        "sam's folder kept, the configuration held back",
    )
    text = owner.text(notes) + "% while a folder is blocked\n"
    owner.write(notes, text)
    wait_for(lambda: member.sha(notes) == sha256(text.encode()), 10, "an edit while a folder is blocked")
    member.delete(taken + "/own.tex")
    wait_for(
        lambda: taken in [f["project"] for f in member.project(project_id)["source_folders"]],
        10,
        "the folder taken in once sam's file is gone",
    )
    check(owner.links()[0]["blocked_folders"] == [], "no folder blocked any more")
    passed(
        "a later PDF and its removal, build inputs both ways, sam's HTML page, an edit against a deletion, "
        "and a blocked folder taken in once free"
    )

    step("sam's own Project and the third Library are untouched")
    check(fingerprint("thoughts_lib_sam", own_folder) == own_before, "sam's own sources")
    own_record = member.project(own_id)
    check(
        own_record["revision"] == own_record_before["revision"]
        and own_record["documents"] == own_record_before["documents"],
        "sam's own Project record",
    )
    folders = json.loads(
        scalar("thoughts_lib_sam", f"SELECT folders FROM project_links WHERE id = '{link_id}'")
    )
    stray = [
        row[0]
        for row in psql(
            "thoughts_lib_sam",
            "SELECT DISTINCT entity_id FROM operations "
            f"WHERE device_id = '{member_device}' "
            "AND entity_type = 'source'",
        )
        if not any(row[0].startswith(linked + "/") for linked in folders)
    ]
    check(not stray, f"the link device wrote outside the shared folders: {stray}")
    check(sorted(project["name"] for project in third.projects()) == third_projects, "dana's Projects")
    check(
        psql(
            "thoughts_lib_dana",
            "SELECT (SELECT count(*) FROM operations), "
            "(SELECT count(*) FROM source_files), "
            "(SELECT count(*) FROM entities), (SELECT count(*) FROM objects)",
        )
        == third_counts,
        "dana's database",
    )
    check(scalar("thoughts_lib_dana", "SELECT count(*) FROM project_links") == "0", "no link in dana")
    check(third.text("docs-dana-notes/tex/source/mine.tex") == "Dana's own.\n", "dana's source")
    check(third.links() == [], "dana lists no link")
    passed("sam's own Project unchanged; the link device wrote only in the shared folders; dana unchanged")

    step("GET /v1/project-links")
    [mine] = owner.links()
    [theirs] = member.links()
    print(json.dumps({"default": mine, "sam": theirs}, indent=1, sort_keys=True))
    check(
        (mine["role"], mine["status"], mine["peer_username"], mine["project_id"])
        == ("owner", "active", "sam", project_id),
        "the owner's listing",
    )
    check(
        (theirs["role"], theirs["status"], theirs["peer_username"]) == ("member", "active", "taylor"),
        "the member's listing",
    )
    check(
        mine["open_conflicts"] == theirs["open_conflicts"] == 0
        and not mine["last_error"]
        and not theirs["last_error"],
        "no conflict or error",
    )
    passed("both Libraries list the link; the third lists none")

    step("Builds: each Library was asked for its own render check")
    for database, device in (("thoughts", owner_device), ("thoughts_lib_sam", member_device)):
        rows, _ = wait_for(
            lambda database=database, device=device: finished_builds(database, device),
            60,
            f"{database}: the link's builds finish",
        )
        print(
            f"{database}: builds requested by the link device: "
            + ", ".join(
                f"{target} {status}{' (' + error[:80] + ')' if error else ''}"
                for target, status, error in rows
            )
        )
        check(any(row[1] == "succeeded" for row in rows), f"{database}: a build of the link succeeded")
    passed(
        "the link asked both Libraries for builds, which ran (development renderer)"
        if not sandbox_works
        else "the link asked both Libraries for builds, which ran"
    )

    step("An API restart: the link resumes, nothing is written twice")

    def link_writes():
        return (
            scalar("thoughts", f"SELECT count(*) FROM operations WHERE device_id = '{owner_device}'"),
            scalar(
                "thoughts_lib_sam", f"SELECT count(*) FROM operations WHERE device_id = '{member_device}'"
            ),
        )

    before = link_writes()
    systemctl("restart", "thoughts-api.service")
    wait_health()
    time.sleep(3)
    check(link_writes() == before, f"the restarted service wrote again: {before} -> {link_writes()}")
    text = owner.text(notes) + "% after the restart\n"
    owner.write(notes, text)
    _, took = wait_for(lambda: member.sha(notes) == sha256(text.encode()), 10, "an edit after the restart")
    print(f"after the restart, an edit reached sam in {took * 1000:.0f} ms")
    passed("after a restart the comparison wrote nothing and edits cross again")

    step("The default Library without the sandbox: the link is suspended")
    original_env = Path(ENV_FILE).read_text()
    try:
        Path(ENV_FILE).write_text(original_env + "\nTHOUGHTS_SANDBOX_BUILDS=false\n")
        systemctl("restart", "thoughts-api.service")
        wait_health()
        text = owner.text(notes) + "% while the default Library is unsandboxed\n"
        owner.write(notes, text)
        _, took = wait_for(
            lambda: "sandbox_off" in (owner.links()[0]["last_error"] or ""), 10, "the suspension"
        )
        time.sleep(1)
        check(
            member.sha(notes) != sha256(text.encode()),
            "an edit crossed while the default Library was unsandboxed",
        )
        print(f"suspended after {took * 1000:.0f} ms: {owner.links()[0]['last_error']}")
    finally:
        Path(ENV_FILE).write_text(original_env)
        systemctl("restart", "thoughts-api.service")
        wait_health()
    _, took = wait_for(
        lambda: member.sha(notes) == sha256(text.encode()), 10, "the edit once sandboxed again"
    )
    wait_for(lambda: not owner.links()[0]["last_error"], 10, "the suspension cleared")
    print(f"sandboxed again: the held edit reached sam {took * 1000:.0f} ms after the API was back")
    passed(
        "with THOUGHTS_SANDBOX_BUILDS=false the service copies nothing; once sandboxed again it catches up"
    )

    step("audit-project-link")
    audit = admin("audit-project-link", "Shared math", "--owner-library", "default", "--with", "sam")
    check(
        audit["ok"]
        and audit["pending"] == []
        and audit["conflicts"] == []
        and audit["in_sync"] == audit["paths"] >= 4
        and audit["comments"]["pending"] == []
        and audit["comments"]["compared"] == audit["comments"]["in_sync"] == 2
        and audit["document_comments"] == {"compared": 1, "in_sync": 1, "pending": []},
        f"clean audit: {audit}",
    )
    print(f"clean: {audit['paths']} paths in sync, warnings {len(audit['warnings'])}")
    object_sha = member.source(notes)["object_sha256"]
    object_path = Path(
        server_python(
            "import pathlib, sys\nfrom thoughts_server.object_store import ObjectStore\n"
            "print(ObjectStore(pathlib.Path(sys.argv[1])).path(sys.argv[2]))",
            "/srv/thoughts/libraries/sam/objects",
            object_sha,
        ).strip()
    )
    worktree_file = Path("/srv/thoughts/libraries/sam/worktree") / figure
    saved = (object_path.read_bytes(), object_path.stat().st_mode, worktree_file.read_bytes())
    try:
        object_path.chmod(0o644)
        object_path.write_bytes(b"tampered\n")
        worktree_file.write_bytes(b"edited on disk\n")
        audit = admin(
            "audit-project-link", "Shared math", "--owner-library", "default", "--with", "sam", expect=1
        )
    finally:
        object_path.write_bytes(saved[0])
        object_path.chmod(saved[1] & 0o7777)
        worktree_file.write_bytes(saved[2])
    problems = {(problem["path"], problem["problem"], problem["library"]) for problem in audit["problems"]}
    print("tampered: " + json.dumps(sorted(problems)))
    check(
        not audit["ok"]
        and (notes, "corrupt_object", "sam") in problems
        and (figure, "worktree_differs", "sam") in problems,
        "the audit reports the tampered copy",
    )
    audit = admin("audit-project-link", "Shared math", "--owner-library", "default", "--with", "sam")
    check(audit["ok"], "clean again once restored")
    passed("clean, then corrupt_object and worktree_differs in sam (exit 1), clean once restored")

    step("unshare-project: sam keeps a frozen copy")
    ended = admin(
        "unshare-project", "Shared math", "--owner-library", "default", "--with", "sam", "--reason", "revoke"
    )
    check(
        (ended["status"], ended["member_status"], ended["end_reason"]) == ("ended", "frozen", "revoke"),
        "ended",
    )
    frozen_text = member.text(notes)
    installs = scalar(
        "thoughts_lib_sam", f"SELECT count(*) FROM operations WHERE device_id = '{member_device}'"
    )
    owner.write(notes, owner.text(notes) + "% the owner, after the link\n")
    member.write(notes, frozen_text + "% sam, after the link\n")
    time.sleep(3)
    check(member.text(notes) == frozen_text + "% sam, after the link\n", "sam's copy no longer changes")
    check("% sam, after the link" not in owner.text(notes), "the owner no longer receives sam's edits")
    check(
        scalar("thoughts_lib_sam", f"SELECT count(*) FROM operations WHERE device_id = '{member_device}'")
        == installs,
        "no write of the link after the end",
    )
    check(
        [(link["status"], link["end_reason"]) for link in owner.links()] == [("ended", "revoke")],
        "owner's row",
    )
    check(
        [(link["status"], link["end_reason"]) for link in member.links()] == [("frozen", "revoke")],
        "sam's row",
    )
    member.change(project_id, "rename_document", document_id=document, name="Sam's copy")
    passed("the link ended: no change crosses any more, and sam may now change the copy's structure")

    step("The owner removes a shared Project: the link ends, sam keeps the copy")
    scratch_id = "new:" + str(uuid.uuid4())
    owner.change(scratch_id, "create", name="Shared scratch", source_folder=None)
    scratch = owner.project(scratch_id)["source_folders"][0]["project"]
    owner.write(scratch + "/tex/source/scratch.tex", "Scratch.\n")
    admin("share-project", scratch_id, "--owner-library", "default", "--with", "sam")
    check(member.text(scratch + "/tex/source/scratch.tex") == "Scratch.\n", "the scratch Project copied")
    owner.change(scratch_id, "remove")
    wait_for(
        lambda: (
            [
                (link["status"], link["end_reason"])
                for link in member.links()
                if link["project_id"] == scratch_id
            ]
            == [("frozen", "owner_removed_project")]
        ),
        10,
        "the link ends when the owner removes the Project",
    )
    check(
        member.project(scratch_id) is not None
        and member.text(scratch + "/tex/source/scratch.tex") == "Scratch.\n",
        "sam keeps the copy",
    )
    passed("removing the Project ended its link (owner_removed_project); sam keeps the copy")

    step("sam restructures a shared Project; the owner's Library follows")
    drafts_id = "new:" + str(uuid.uuid4())
    owner.change(drafts_id, "create", name="Shared drafts", source_folder=None)
    drafts = owner.project(drafts_id)["source_folders"][0]["project"]
    drafts_manifest = f".thoughts/projects/{sha256(drafts_id.encode())}/default/thoughts-project.json"
    first, second = drafts + "/tex/source/first.tex", drafts + "/tex/source/second.tex"
    for path, words in ((first, "First draft."), (second, "Second draft.")):
        owner.write(path, standalone(words))
        owner.change(drafts_id, "include_source", source_file=path, new_document_id=str(uuid.uuid4()))
    drafts_link = admin("share-project", drafts_id, "--owner-library", "default", "--with", "sam")["link_id"]
    ids = {path: listed(owner, drafts_id)[path]["document_id"] for path in (first, second)}
    check(set(listed(member, drafts_id)) == {first, second}, "the drafts in sam's Library")
    # sam adds a document, renames one, removes one, moves one into a new folder and renames the Project.
    added = drafts + "/tex/source/third.tex"
    third_id = str(uuid.uuid4())
    member.write(added, standalone("Sam's third draft."))
    member.change(drafts_id, "include_source", source_file=added, new_document_id=third_id)
    member.change(drafts_id, "rename_document", document_id=ids[first], name="Sam's first")
    member.change(drafts_id, "remove_document", document_id=ids[second])
    member.change(drafts_id, "add_source_folder", name="Chapters")
    chapters = next(
        f["project"] for f in member.project(drafts_id)["source_folders"] if f["folder"] == "Chapters"
    )
    moved = chapters + "/tex/source/third.tex"
    member.write(moved, standalone("Sam's third draft."))
    configuration = json.loads(member.text(drafts_manifest))
    target = next(f["folder_id"] for f in configuration["source_folders"] if f["path"] == chapters)
    for declaration in configuration["documents"]:
        if declaration["document_id"] == third_id:
            declaration["source"] = {"folder_id": target, "path": "tex/source/third.tex"}
    member.write(drafts_manifest, json.dumps(configuration, indent=2) + "\n")
    member.delete(added)
    member.change(drafts_id, "rename", name="Drafts of two")

    def restructured(client: Client) -> bool:
        project = client.project(drafts_id)
        if project is None or project["name"] != "Drafts of two":
            return False
        documents = listed(client, drafts_id)
        return (
            documents.get(first, {}).get("name") == "Sam's first"
            and second not in documents
            and documents.get(moved, {}).get("document_id") == third_id
            and added not in documents
            and chapters in [f["project"] for f in project["source_folders"]]
            and client.text(moved) == standalone("Sam's third draft.")
            and client.text(added) is None
        )

    check(restructured(member), "sam's own Library shows sam's changes")
    _, took = wait_for(lambda: restructured(owner), 15, "sam's structural changes in default", interval=0.1)
    print(f"sam's last structural change reached the owner's Library in {took * 1000:.0f} ms")
    wait_for(lambda: owner.sha(drafts_manifest) == member.sha(drafts_manifest), 10, "the same configuration")
    check(owner.text(second) == standalone("Second draft."), "a removed document's source stays")
    [drafts_row] = [link for link in owner.links() if link["link_id"] == drafts_link]
    check(
        drafts_row["status"] == "active"
        and not drafts_row["last_error"]
        and not drafts_row["blocked_folders"],
        f"the link is clean: {drafts_row}",
    )
    passed(
        "a document added, one renamed, one removed, one moved into a new folder and the Project renamed by "
        "sam: the owner's Library shows the same"
    )

    step("sam removes a shared Project: sam leaves the share, the owner's Project stays")
    prefixes = (drafts, chapters, drafts_manifest.rsplit("/", 1)[0])
    owner_sources = {prefix: fingerprint("thoughts", prefix) for prefix in prefixes}
    owner_project = owner.project(drafts_id)
    drafts_device = scalar("thoughts", f"SELECT device_id FROM project_links WHERE id = '{drafts_link}'")
    owner_operations = scalar(
        "thoughts", f"SELECT count(*) FROM operations WHERE device_id = '{drafts_device}'"
    )
    member.change(drafts_id, "remove")
    check(member.project(drafts_id) is None, "the Project left sam's Library")
    _, took = wait_for(
        lambda: (
            [(link["status"], link["end_reason"]) for link in owner.links() if link["link_id"] == drafts_link]
            == [("ended", "leave")]
        ),
        10,
        "the owner's side ends with leave",
        interval=0.05,
    )
    print(f"the owner's side of the link ended {took * 1000:.0f} ms after sam's removal")
    check(
        [(link["status"], link["end_reason"]) for link in member.links() if link["link_id"] == drafts_link]
        == [("frozen", "leave")],
        "sam's side: frozen, leave",
    )
    time.sleep(2)
    check(
        {prefix: fingerprint("thoughts", prefix) for prefix in owner_sources} == owner_sources,
        "the owner's sources are as before",
    )
    after = owner.project(drafts_id)

    def outline(project: dict) -> list:
        return [
            (d["document_id"], d["name"], d.get("source_file"))
            for d in project["documents"] + project.get("unpublished_documents", [])
        ]

    check(
        after is not None
        and after["name"] == owner_project["name"]
        and outline(after) == outline(owner_project)
        and after["source_folders"] == owner_project["source_folders"]
        and after["revision"] == owner_project["revision"],
        "the owner's Project is as before",
    )
    check(
        scalar("thoughts", f"SELECT count(*) FROM operations WHERE device_id = '{drafts_device}'")
        == owner_operations,
        "the link wrote nothing into the owner's Library",
    )
    owner.write(first, standalone("First draft, after sam left."))
    time.sleep(1)
    check(member.project(drafts_id) is None, "nothing comes back to sam")
    # Shared again, sam gets the Project as the owner has it; nothing of sam's old copy goes back.
    again = admin("share-project", drafts_id, "--owner-library", "default", "--with", "sam")
    check(again["link_id"] == drafts_link, "the same link, live again")
    check(
        member.project(drafts_id) is not None
        and member.project(drafts_id)["name"] == "Drafts of two"
        and member.text(first) == standalone("First draft, after sam left.")
        and member.sha(drafts_manifest) == owner.sha(drafts_manifest),
        "sam has the owner's Project again",
    )
    check(owner.text(first) == standalone("First draft, after sam left."), "the owner's text stays")
    passed(
        "sam's removal ended the link with leave on both sides and removed nothing of the owner's; shared "
        "again, sam gets the owner's Project back"
    )

    several_people(owner, member, third)

    step("The API's log: no failed comparison")
    log = Path("/run/stub-systemd/thoughts-api.service.log").read_text(errors="replace")
    failures = [line for line in log.splitlines() if "project link" in line]
    for line in failures[:20]:
        print("  " + line)
    check(not failures, "the link service logged failures")
    passed("the link service logged no failure")


if __name__ == "__main__":
    try:
        main()
    except Failure as error:
        print(f"FAIL: {error}", file=sys.stderr, flush=True)
        diagnostics()
        sys.exit(1)
    print("\nPROJECT LINKS PASSED", flush=True)
