#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""An invited person's Library made on PostgreSQL by accepting the invitation, end to end
(protocol/project-links.md 14.4, account_libraries.py).

Run by inner.sh --accounts inside the library-test container, as root, after inner.sh has installed
the fake production server and created the Library "dana". It sets up what install-native.sh does
once (the accounts database the server's account owns, the three settings), restarts the services,
then, through the one API on port 8080 as the apps and the join page do:

- the owner shares a Project by email; the invitation is accepted with a username and password;
- that made the schema lib_acct_<id> in thoughts_accounts, migrated to the head, and a folder of its
  own, and listed it in the server's registry; the API serves it at once (the new login signs in,
  its Library holds the shared Project) and every worker supervises it within seconds, with no
  restart and nothing done as root;
- a second person gets a schema of their own; nothing lands in the public schema;
- after an API restart (ExecStartPre migrates every Library, these included) both still sign in;
- backup.sh dumps the accounts database.

Only the Python standard library is used, as in project_links.py, whose helpers it borrows.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import project_links as pl  # noqa: E402

PASSWORD = "a long enough password"
ACCOUNTS = Path("/srv/thoughts/libraries/accounts.json")
WORKERS = ["thoughts-worker", "thoughts-export-worker", "thoughts-anchor-worker", "thoughts-review-worker"]


def post_public(path: str, body: dict) -> tuple[int, dict]:
    """A request with no device token, as the join page sends it."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(pl.API + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def supervised_libraries() -> dict[str, set[str]]:
    """Which Library each worker service's children serve, from their environments (read as thoughts:
    a rootless container's root may not read them, as inner.sh says)."""
    found: dict[str, set[str]] = {}
    for worker in WORKERS:
        pids = pl.run(["pgrep", "-f", f"/srv/thoughts/venv/bin/{worker}$"], check_code=False).stdout.split()
        found[worker] = set()
        for pid in pids:
            environment = pl.run(["runuser", "-u", "thoughts", "--", "cat", f"/proc/{pid.decode()}/environ"],
                                 check_code=False).stdout
            for item in environment.split(b"\0"):
                if item.startswith(b"THOUGHTS_DEFAULT_LIBRARY_ID="):
                    found[worker].add(item.split(b"=", 1)[1].decode())
    return found


def sign_in(username: str) -> pl.Client:
    status, answer = post_public("/v1/web/login", {"username": username, "password": PASSWORD})
    pl.check(status == 200, f"{username} signs in: {status} {answer!r:.300}")
    return pl.Client(username, answer["token"])


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)
    pl.step("What install-native.sh sets up once: the accounts database and three settings")
    if pl.scalar("postgres", "SELECT 1 FROM pg_database WHERE datname = 'thoughts_accounts'") != "1":
        pl.run(["runuser", "-u", "postgres", "--", "createdb", "--owner=thoughts", "thoughts_accounts"])
        pl.run(["runuser", "-u", "postgres", "--", "psql", "-qc", "REVOKE CONNECT ON DATABASE thoughts_accounts FROM PUBLIC"])
    pl.run(["install", "-d", "-o", "thoughts", "-g", "thoughts", "-m", "0700", "/srv/thoughts/libraries"])
    settings = ("THOUGHTS_ACCOUNTS_DATABASE_URL=postgresql+psycopg:///thoughts_accounts",
                f"THOUGHTS_ACCOUNT_LIBRARIES_FILE={ACCOUNTS}",
                "THOUGHTS_ALEMBIC_CONFIG=/srv/thoughts/app/alembic.ini")
    text = Path(pl.ENV_FILE).read_text()
    probe = pl.server_python(
        "import pathlib, subprocess, tempfile\n"
        "from thoughts_server import build_sandbox\n"
        "folder = pathlib.Path(tempfile.mkdtemp())\n"
        "command, environment = build_sandbox.wrap(['/usr/bin/true'], environment={}, cwd=folder, writable=[folder])\n"
        "print(subprocess.run(command, env=environment, capture_output=True).returncode)\n").strip()
    with open(pl.ENV_FILE, "a") as output:
        output.write("\n" + "\n".join(line for line in settings if line.split("=", 1)[0] + "=" not in text) + "\n")
        if probe != "0" and "THOUGHTS_RENDERER_BACKEND=development" not in text:
            output.write("THOUGHTS_RENDERER_BACKEND=development\nTHOUGHTS_ALLOW_DEVELOPMENT_BUILDS=true\n")
    pl.systemctl("restart", *[service + ".service" for service in pl.SERVICES])
    pl.wait_health()
    pl.as_thoughts("/srv/thoughts/venv/bin/thoughts-admin", "invite", "taylor")
    health = json.loads(__import__("urllib.request").request.urlopen(pl.API + "/v1/health").read())
    pl.check("project_sharing_v1" in health["capabilities"], "the API shares Projects")
    pl.passed("thoughts_accounts owned by thoughts; the settings; the services restarted once, for the setup")

    pl.step("The owner's Project, shared by email")
    owner = pl.Client("taylor", pl.create_device(None, "accounts-owner-mac"))
    pl.routed(owner)
    project_id = "new:" + str(uuid.uuid4())
    owner.change(project_id, "create", name="Invited notes", source_folder=None)
    folder = owner.project(project_id)["source_folders"][0]["project"]
    notes = folder + "/tex/source/notes.tex"
    owner.write(notes, "\\documentclass{article}\n\\begin{document}\nFor the invited person.\n\\end{document}\n")
    owner.change(project_id, "include_source", source_file=notes, new_document_id=str(uuid.uuid4()))
    invited = owner.ok("POST", "/v1/project-shares", {"project_id": project_id, "email": "lena@example.org"})
    pl.check(invited["state"] == "invited" and invited["spare_libraries"] == 1000, f"invitation: {invited!r:.300}")
    token = invited["invite_url"].split("#", 1)[1]
    pl.passed("invitation made; the server answers that it makes Libraries itself")

    pl.step("Accepting makes the Library: schema, migrations, folder, registry, no restart")
    pids_before = {service: pl.run(["pgrep", "-f", f"/srv/thoughts/venv/bin/{service}$"], check_code=False).stdout
                   for service in ("thoughts-api",) + tuple(WORKERS)}
    started = time.monotonic()
    status, joined = post_public("/v1/project-invitations/accept", {"token": token, "username": "lena", "password": PASSWORD})
    took = time.monotonic() - started
    pl.check(status == 200 and joined.get("shared") is True, f"accept: {status} {joined!r:.500}")
    print(f"accept answered in {took:.1f} s")
    [entry] = json.loads(ACCOUNTS.read_text())["libraries"]
    library = entry["id"]
    schema = "lib_" + library.replace("-", "_")
    pl.check(re.fullmatch(r"acct-[0-9a-f]{12}", library) is not None, f"Library id {library}")
    pl.check(Path(entry["root"]).is_dir() and Path(entry["root"]).stat().st_uid == int(pl.run(["id", "-u", "thoughts"]).stdout),
             "the Library's folder belongs to thoughts")
    tables = pl.scalar("thoughts_accounts", f"SELECT count(*) FROM information_schema.tables WHERE table_schema = '{schema}'")
    version = pl.scalar("thoughts_accounts", f"SELECT version_num FROM {schema}.alembic_version")
    public = pl.scalar("thoughts_accounts", "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")
    print(f"{schema}: {tables} tables, alembic {version}; public schema: {public} tables")
    head = pl.as_thoughts("/srv/thoughts/venv/bin/alembic", "-c", "alembic.ini", "heads").stdout.decode().split()[0]
    pl.check(int(tables) > 40 and version == head and public == "0", f"schema of its own, migrated to the head {head}")
    pids_after = {service: pl.run(["pgrep", "-f", f"/srv/thoughts/venv/bin/{service}$"], check_code=False).stdout
                  for service in pids_before}
    pl.check(pids_after["thoughts-api"] == pids_before["thoughts-api"], "the API was not restarted")
    pl.passed(f"{library}: schema {schema} at the head, folder, registry entry; answered in {took:.1f} s")

    pl.step("The new account signs in at once and has the shared Project; the workers supervise it")
    lena = sign_in("lena")
    links = lena.links()
    pl.check([(link["role"], link["peer_username"]) for link in links] == [("member", "taylor")], f"links: {links!r:.300}")
    pl.wait_for(lambda: lena.text(notes) is not None, 30, "the shared note in lena's Library")
    pl.wait_for(lambda: all(library in served for served in supervised_libraries().values()), 30,
                "every worker supervises the new Library")
    pl.passed("lena signs in, has the Project, and every worker serves her Library, no restart")

    pl.step("A second person, invited to another Project, gets a schema of their own")
    # Since 29 Nov 2026 a Project is shared with several people: inviting bert to lena's Project too is
    # accepted (protocol/project-links.md 16); withdrawn here, bert joins from another Project's invitation.
    waiting = owner.ok("POST", "/v1/project-shares", {"project_id": project_id, "email": "bert@example.org"})
    pl.check(waiting["state"] == "invited", f"a second person is invited beside lena: {waiting!r:.300}")
    owner.ok("DELETE", f"/v1/project-invitations/{waiting['invitation']['invitation_id']}")
    other_id = "new:" + str(uuid.uuid4())
    owner.change(other_id, "create", name="Second invited notes", source_folder=None)
    other_folder = owner.project(other_id)["source_folders"][0]["project"]
    owner.write(other_folder + "/tex/source/other.tex", "\\documentclass{article}\n\\begin{document}\nOther.\n\\end{document}\n")
    second = owner.ok("POST", "/v1/project-shares", {"project_id": other_id, "email": "bert@example.org"})
    status, answer = post_public("/v1/project-invitations/accept",
                                 {"token": second["invite_url"].split("#", 1)[1], "username": "bert", "password": PASSWORD})
    pl.check(status == 200 and answer["shared"], f"bert: {status} {answer!r:.300}")
    ids = [item["id"] for item in json.loads(ACCOUNTS.read_text())["libraries"]]
    schemas = pl.psql("thoughts_accounts", "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'lib_acct_%' ORDER BY 1")
    pl.check(len(set(ids)) == 2 and len(schemas) == 2, f"two Libraries, two schemas: {ids} {schemas}")
    bert = sign_in("bert")
    pl.check(len(bert.links()) == 1 and len(lena.links()) == 1, "each sees only its own link")
    bert_library = ids[1]
    # bert's Project link is stopped first: a Library with a live link is not removed.
    bert_link = [link for link in owner.links() if link["peer_username"] == "bert"][0]
    owner.ok("DELETE", f"/v1/project-shares/{bert_link['link_id']}")
    pl.passed("bert's Library is separate from lena's")

    pl.step("Someone with an account is not asked for a new one; sharing again resumes the stopped link")
    third_id = "new:" + str(uuid.uuid4())
    owner.change(third_id, "create", name="Third shared notes", source_folder=None)
    third_folder = owner.project(third_id)["source_folders"][0]["project"]
    owner.write(third_folder + "/tex/source/third.tex", "\\documentclass{article}\n\\begin{document}\nThird.\n\\end{document}\n")
    direct = owner.ok("POST", "/v1/project-shares", {"project_id": third_id, "email": "Lena@Example.org"})
    pl.check(direct["state"] == "shared" and direct["username"] == "lena" and "email" not in direct,
             f"an address that joined before is shared at once: {direct!r:.300}")
    fourth_id = "new:" + str(uuid.uuid4())
    owner.change(fourth_id, "create", name="Fourth shared notes", source_folder=None)
    fourth_folder = owner.project(fourth_id)["source_folders"][0]["project"]
    owner.write(fourth_folder + "/tex/source/fourth.tex", "\\documentclass{article}\n\\begin{document}\nFourth.\n\\end{document}\n")
    other_address = owner.ok("POST", "/v1/project-shares", {"project_id": fourth_id, "email": "lena.work@example.org"})
    token4 = other_address["invite_url"].split("#", 1)[1]
    status, wrong = post_public("/v1/project-invitations/accept",
                                {"token": token4, "existing": True, "username": "lena", "password": "not the password at all"})
    pl.check(status == 401 and wrong.get("error_code") == "sign_in_failed", f"a wrong password: {status} {wrong!r:.200}")
    accounts_before = len(json.loads(ACCOUNTS.read_text())["libraries"])
    status, added = post_public("/v1/project-invitations/accept",
                                {"token": token4, "existing": True, "username": "lena", "password": PASSWORD})
    pl.check(status == 200 and added.get("existing_account") is True and added.get("shared") is True,
             f"lena adds it to her account: {status} {added!r:.300}")
    pl.check(len(json.loads(ACCOUNTS.read_text())["libraries"]) == accounts_before, "no Library made for it")
    pl.check(len(lena.links()) == 3, f"lena has three Projects: {lena.links()!r:.300}")
    again = owner.ok("POST", "/v1/project-shares", {"project_id": other_id, "username": "bert"})
    pl.check(again["link_id"] == bert_link["link_id"], f"bert's stopped link resumed, no collision: {again!r:.300}")
    owner.ok("DELETE", f"/v1/project-shares/{bert_link['link_id']}")
    pl.passed("existing accounts accept into their Library; a known address and a second share need no new account")

    pl.step("After an API restart both still sign in (ExecStartPre migrates these Libraries too)")
    pl.systemctl("restart", "thoughts-api.service")
    pl.wait_health()
    sign_in("lena")
    sign_in("bert")
    pl.passed("both sign in after a restart")

    pl.step("remove-library.sh: an invited person's schema, and a registry Library, with a copy kept")
    report = pl.run(["/src/deploy/fedora/remove-library.sh", bert_library]).stdout.decode()
    pl.check("Report only" in report and "Logins:       bert" in report, f"report: {report!r:.600}")
    pl.check(json.loads(ACCOUNTS.read_text())["libraries"][1]["id"] == bert_library, "a report changes nothing")
    removed = pl.run(["/src/deploy/fedora/remove-library.sh", bert_library, "--apply"]).stdout.decode()
    print(removed[-400:])
    pl.wait_health()
    bert_schema = "lib_" + bert_library.replace("-", "_")
    pl.check(pl.scalar("thoughts_accounts", f"SELECT count(*) FROM information_schema.schemata WHERE schema_name = '{bert_schema}'") == "0",
             "bert's schema dropped")
    pl.check([item["id"] for item in json.loads(ACCOUNTS.read_text())["libraries"]] == [library], "bert unlisted, lena kept")
    copies = list(Path("/root").glob(f"thoughts-library-{bert_library}-removed-*/database.dump"))
    pl.check(len(copies) == 1 and copies[0].stat().st_size > 0, "a copy of bert's schema kept")
    status, _ = post_public("/v1/web/login", {"username": "bert", "password": PASSWORD})
    pl.check(status == 401, f"bert no longer signs in: {status}")
    sign_in("lena")
    shared = pl.run(["/src/deploy/fedora/remove-library.sh", "dana"]).stdout.decode()
    pl.check("Report only" in shared and "Database:     thoughts_lib_dana" in shared, f"dana report: {shared!r:.400}")
    pl.run(["/src/deploy/fedora/remove-library.sh", "dana", "--apply"])
    pl.wait_health()
    pl.check(pl.scalar("postgres", "SELECT count(*) FROM pg_database WHERE datname = 'thoughts_lib_dana'") == "0", "dana's database dropped")
    pl.check(not Path("/srv/thoughts/libraries/dana").exists(), "dana's files removed")
    pl.check(all(item["id"] != "dana" for item in json.loads(Path("/etc/thoughts/libraries.json").read_text())["libraries"]),
             "dana unlisted")
    sign_in("lena")
    pl.passed("bert's schema and dana's Library removed, copies kept, lena unaffected")

    pl.step("backup.sh dumps the accounts database")
    pl.run(["runuser", "-u", "thoughts", "--", "bash", "-c",
            "set -a; . /etc/thoughts/server.env; set +a; /usr/local/sbin/thoughts-backup"])
    dumps = list(Path("/srv/thoughts/backups").glob("thoughts-accounts-*.dump"))
    pl.check(bool(dumps), "a dump of thoughts_accounts")
    pl.passed(f"{dumps[0].name}")


if __name__ == "__main__":
    try:
        main()
    except pl.Failure as error:
        print(f"FAIL: {error}")
        pl.diagnostics()
        sys.exit(1)
