# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Review drafts: the before step of a review card, live on every device (protocol/review-drafts.md).

The Mac (``test-token``, device ``test-device``) and the phone (``second-token``, ``second-device``)
of one Library share a card's before step; §5 (Conformance) is covered item by item, then the
server rules of §2 and §3 (tombstones, sequence, retention, waits, shutdown) and the migration.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from test_agent_notes import alembic_config, run_in_thread
from test_multi_library import OTHER, router_client, two_libraries  # noqa: F401 - fixtures

from alembic import command
from thoughts_server import api, review_drafts
from thoughts_server.models import Base, Operation, ReviewDraft, ReviewDraftCounter

MAC = {"Authorization": "Bearer test-token"}
PHONE = {"Authorization": "Bearer second-token"}
CARD = "6f1c2d3e-0000-4000-8000-000000000001"
OTHER_CARD = "6f1c2d3e-0000-4000-8000-000000000002"
NOTE = "So I think I know, I mean, I have like a rough idea of the high-level stuff"
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")


def draft(tags=("Unsure", "OK", "Glasses"), note=NOTE, based="2026-10-04T08:12:00Z") -> dict:
    return {"before_tags": list(tags), "before_note": note, "based_on_answer_at": based}


def put(client, card=CARD, body=None, headers=MAC, status=200) -> dict:
    body = draft() if body is None else body
    response = client.put(f"/v1/review-drafts/{card}", json=body, headers=headers)
    assert response.status_code == status, response.text
    return response.json()


def remove(client, card=CARD, reason: str | None = "answered", headers=MAC, status=200) -> dict:
    content = None if reason is None else json.dumps({"reason": reason})
    response = client.request("DELETE", f"/v1/review-drafts/{card}", content=content, headers=headers)
    assert response.status_code == status, response.text
    return response.json()


def changes(client, headers=MAC, **params) -> dict:
    response = client.get("/v1/review-drafts/changes", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def assert_error(response, status: int, error_code: str) -> None:
    assert response.status_code == status, response.text
    answer = response.json()
    assert answer["error_code"] == error_code and answer["detail"], answer


def rows(client) -> dict[str, ReviewDraft]:
    with client.app.state.database.session_factory() as session:
        return {row.card_id: row for row in session.scalars(sa.select(ReviewDraft))}


def age(client, card: str, days: float) -> None:
    """Make the card's last change ``days`` old."""
    with client.app.state.database.session_factory() as session:
        session.execute(
            sa.update(ReviewDraft)
            .where(ReviewDraft.card_id == card)
            .values(updated_at=datetime.now(UTC) - timedelta(days=days))
        )
        session.commit()


# ------------------------------------------------------------------ capability and routes


def test_capability_is_advertised(client):
    assert review_drafts.CAPABILITY == "review_drafts_v1"
    assert review_drafts.CAPABILITY in api.SERVER_CAPABILITIES
    assert "review_drafts_v1" in client.get("/v1/health").json()["capabilities"]
    assert "review_drafts_v1" in client.get("/v1/ready").json()["capabilities"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/v1/review-drafts/changes"),
        ("get", f"/v1/review-drafts/{CARD}"),
        ("put", f"/v1/review-drafts/{CARD}"),
        ("delete", f"/v1/review-drafts/{CARD}"),
    ],
)
def test_every_route_requires_a_device_token(client, method, path):
    assert client.request(method.upper(), path).status_code == 401
    assert client.request(method.upper(), path, headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_other_processes_wake_the_long_polls_through_the_librarys_listener(client):
    # The listener connection forwards the channel's NOTIFY (PostgreSQL) to the drafts' broker.
    forwarded = client.app.state.trace_event_broker._forwarded
    assert forwarded[review_drafts.REVIEW_DRAFTS_CHANNEL] == client.app.state.review_drafts.broker.notify


def test_a_write_notifies_other_processes_on_postgresql_only():
    executed = []

    class Dialect:
        name = "postgresql"

    class Bind:
        dialect = Dialect()

    class FakeSession:
        def get_bind(self):
            return Bind()

        def execute(self, statement, parameters=None):
            executed.append((str(statement), parameters))

    review_drafts.notify_other_processes(FakeSession())
    assert executed == [("SELECT pg_notify(:channel, '')", {"channel": "thoughts_review_drafts"})]
    Dialect.name = "sqlite"
    review_drafts.notify_other_processes(FakeSession())
    assert len(executed) == 1


# ------------------------------------------------------------------ §5 Conformance


def test_5_1_put_then_get_returns_the_draft_and_revisions_count_changes(client):
    first = put(client)
    assert first == {
        "card_id": CARD,
        "before_tags": ["Unsure", "OK", "Glasses"],
        "before_note": NOTE,
        "based_on_answer_at": "2026-10-04T08:12:00Z",
        "revision": 1,
        "sequence": first["sequence"],
        "updated_at": first["updated_at"],
        "from_this_device": True,
    }
    assert first["sequence"] >= 1 and STAMP.fullmatch(first["updated_at"])
    got = client.get(f"/v1/review-drafts/{CARD}", headers=PHONE)
    assert got.status_code == 200
    assert got.json() == {**first, "from_this_device": False}
    assert client.get(f"/v1/review-drafts/{CARD}", headers=MAC).json() == first

    second = put(client, body=draft(tags=("Unsure", "OK")), headers=PHONE)
    assert second["revision"] == 2 and second["sequence"] > first["sequence"]
    assert second["before_tags"] == ["Unsure", "OK"] and second["from_this_device"] is True

    # The same content again changes nothing: same revision, sequence and time, also from another device.
    again = put(client, body=draft(tags=("Unsure", "OK")), headers=MAC)
    assert again == {**second, "from_this_device": False}
    assert put(client, body=draft(tags=("Unsure", "OK")), headers=PHONE) == second
    assert client.get(f"/v1/review-drafts/{CARD}", headers=MAC).json()["revision"] == 2

    # The order of the picks is content; so are the note and the answer it is based on.
    assert put(client, body=draft(tags=("OK", "Unsure")))["revision"] == 3
    assert put(client, body=draft(tags=("OK", "Unsure"), note="Rough idea"))["revision"] == 4
    based_on_null = put(client, body=draft(tags=("OK", "Unsure"), note="Rough idea", based=None))
    assert based_on_null["revision"] == 5 and based_on_null["based_on_answer_at"] is None


def test_5_2_a_waiting_changes_request_answers_within_a_second_of_another_devices_put(client):
    cursor = changes(client, PHONE)["cursor"]
    thread, result = run_in_thread(
        lambda: client.get("/v1/review-drafts/changes", params={"after": cursor, "wait": 10}, headers=PHONE)
    )
    time.sleep(0.5)
    written = put(client, headers=MAC)
    thread.join(timeout=10)
    assert result["elapsed"] < 0.5 + 1.0, result["elapsed"]
    answer = result["response"].json()
    assert answer == {"changes": [{**written, "from_this_device": False}], "cursor": written["sequence"],
                      "more": False}
    # The writer's own poll shows it as its own echo.
    assert changes(client, MAC, after=cursor)["changes"] == [written]


def test_5_2_the_wait_ends_when_the_change_is_committed_not_at_the_recheck(client):
    """Measured from the write: the waiter is woken by the commit, not by its next database read."""
    cursor = changes(client)["cursor"]
    woke: dict = {}

    def wait() -> None:
        response = client.get("/v1/review-drafts/changes", params={"after": cursor, "wait": 20},
                              headers=PHONE)
        woke["at"], woke["response"] = time.monotonic(), response

    thread = threading.Thread(target=wait)
    thread.start()
    time.sleep(0.7)
    before_write = time.monotonic()
    put(client, headers=MAC)
    thread.join(timeout=10)
    assert woke["response"].json()["changes"][0]["card_id"] == CARD
    assert woke["at"] - before_write < 0.5, woke["at"] - before_write


def test_5_3_an_answered_delete_answers_a_tombstone_the_feed_delivers_after_the_cursor(client):
    put(client, headers=PHONE)
    cursor = changes(client)["cursor"]
    tombstone = remove(client, reason="answered", headers=PHONE)
    assert tombstone == {
        "card_id": CARD,
        "deleted": True,
        "reason": "answered",
        "revision": 2,
        "sequence": cursor + 1,
        "updated_at": tombstone["updated_at"],
        "from_this_device": True,
    }
    assert changes(client, MAC, after=cursor) == {
        "changes": [{**tombstone, "from_this_device": False}], "cursor": tombstone["sequence"], "more": False}
    assert_error(client.get(f"/v1/review-drafts/{CARD}", headers=MAC), 404, "review_draft_not_found")


def test_5_3_a_waiting_changes_request_answers_a_delete(client):
    put(client)
    cursor = changes(client, PHONE)["cursor"]
    thread, result = run_in_thread(
        lambda: client.get("/v1/review-drafts/changes", params={"after": cursor, "wait": 10}, headers=PHONE)
    )
    time.sleep(0.4)
    remove(client, reason="answered")
    thread.join(timeout=10)
    assert result["elapsed"] < 0.4 + 1.0
    [change] = result["response"].json()["changes"]
    assert (change["deleted"], change["reason"], change["from_this_device"]) == (True, "answered", False)


@pytest.mark.parametrize("note", ["", "   \n\t "])
def test_5_4_an_empty_put_deletes_with_reason_cleared(client, note):
    put(client)
    tombstone = put(client, body={"before_tags": [], "before_note": note, "based_on_answer_at": None})
    assert tombstone["deleted"] is True and tombstone["reason"] == "cleared" and tombstone["revision"] == 2
    assert set(tombstone) == {"card_id", "deleted", "reason", "revision", "sequence", "updated_at",
                              "from_this_device"}
    assert_error(client.get(f"/v1/review-drafts/{CARD}", headers=MAC), 404, "review_draft_not_found")
    assert_error(client.get(f"/v1/review-drafts/{CARD}", headers=PHONE), 404, "review_draft_not_found")
    # The tombstone keeps no content.
    row = rows(client)[CARD]
    assert (row.before_tags, row.before_note, row.based_on_answer_at) == ([], "", None)
    # Clearing it again changes nothing.
    assert put(client, body={"before_tags": [], "before_note": ""}) == tombstone


def test_a_note_without_tags_is_a_draft(client):
    answer = put(client, body=draft(tags=(), note="Only a note"))
    assert answer["before_tags"] == [] and answer["before_note"] == "Only a note"
    # A note is stored as typed, spaces included.
    assert put(client, body=draft(tags=("OK",), note="  "))["before_note"] == "  "


def test_5_5_without_after_the_changes_request_lists_current_drafts_only(client):
    first = put(client, card=CARD)
    second = put(client, card=OTHER_CARD, body=draft(tags=("Sure",)), headers=PHONE)
    remove(client, card=CARD, reason="cleared")
    never_drafted = remove(client, card="never-drafted", reason="answered", headers=PHONE)
    for params in ({}, {"after": 0}, {"after": -3}, {"after": ""}):
        answer = changes(client, MAC, **params)
        assert answer == {"changes": [{**second, "from_this_device": False}],
                          "cursor": never_drafted["sequence"], "more": False}, params
    assert first["sequence"] < second["sequence"] < never_drafted["sequence"]


def test_an_after_above_the_highest_sequence_answers_every_current_draft_and_the_real_cursor(client):
    written = put(client)
    answer = changes(client, after=written["sequence"] + 1000, wait=0)
    assert answer == {"changes": [written], "cursor": written["sequence"], "more": False}


TOO_MANY_TAGS = [f"Tag {index}" for index in range(65)]


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"before_tags": TOO_MANY_TAGS}, "at most 64"),
        ({"before_tags": ["x" * 201]}, "1 to 200"),
        ({"before_tags": [""]}, "1 to 200"),
        ({"before_tags": ["OK", "Unsure", "OK"]}, "repeats"),
        ({"before_tags": ["OK"], "before_note": "n" * 20_001}, "at most 20000"),
        ({"before_tags": ["OK", 3]}, "must be a string"),
        ({"before_tags": [None]}, "must be a string"),
        ({"before_tags": "OK"}, "array"),
        ({"before_tags": None}, "array"),
        ({"before_tags": ["OK"], "before_note": 5}, "before_note"),
        ({"before_tags": ["OK"], "before_note": None}, "before_note"),
        ({"before_tags": ["OK"], "based_on_answer_at": "yesterday"}, "RFC 3339"),
        ({"before_tags": ["OK"], "based_on_answer_at": "2026-10-04"}, "RFC 3339"),
        ({"before_tags": ["OK"], "based_on_answer_at": "2026-10-04T08:12:00"}, "RFC 3339"),
        ({"before_tags": ["OK"], "based_on_answer_at": "2026-13-04T08:12:00Z"}, "RFC 3339"),
        ({"before_tags": ["OK"], "based_on_answer_at": 1759565520}, "RFC 3339"),
    ],
)
def test_5_6_limits_are_refused_with_invalid_review_draft(client, body, detail):
    response = client.put(f"/v1/review-drafts/{CARD}", json=body, headers=MAC)
    assert_error(response, 422, "invalid_review_draft")
    assert detail in response.json()["detail"]
    assert CARD not in rows(client)


def test_5_6_the_limits_themselves_are_accepted(client):
    tags = [f"{index:03d}" + "t" * 197 for index in range(64)]
    answer = put(client, body={"before_tags": tags, "before_note": "n" * 20_000,
                               "based_on_answer_at": "2026-10-04T08:12:00.123+02:00"})
    assert answer["before_tags"] == tags and len(answer["before_note"]) == 20_000
    # The answer time is kept as sent.
    assert answer["based_on_answer_at"] == "2026-10-04T08:12:00.123+02:00"
    # Characters, not bytes: 200 three-byte characters are one tag.
    assert put(client, card=OTHER_CARD, body=draft(tags=("€" * 200,)))["before_tags"] == ["€" * 200]


@pytest.mark.parametrize("card", ["not_a_card", "card.1", "a" * 129, "c%C3%A9", "card%20one"])
def test_5_6_a_bad_card_id_is_refused_on_every_route(client, card):
    path = f"/v1/review-drafts/{card}"
    assert_error(client.put(path, json=draft(), headers=MAC), 422, "invalid_review_draft")
    assert_error(client.get(path, headers=MAC), 422, "invalid_review_draft")
    assert_error(client.request("DELETE", path, headers=MAC), 422, "invalid_review_draft")
    assert rows(client) == {}


def test_5_6_a_body_above_128_kib_is_too_large(client):
    body = json.dumps({**draft(), "padding": "x" * (128 * 1024)}).encode()
    response = client.put(f"/v1/review-drafts/{CARD}", content=body,
                          headers={**MAC, "Content-Type": "application/json"})
    assert_error(response, 413, "review_draft_too_large")
    # Without a Content-Length too (chunked).
    response = client.put(f"/v1/review-drafts/{CARD}", content=iter([body[:70_000], body[70_000:]]),
                          headers={**MAC, "Content-Type": "application/json"})
    assert_error(response, 413, "review_draft_too_large")
    deleted = client.request("DELETE", f"/v1/review-drafts/{CARD}", content=body, headers=MAC)
    assert_error(deleted, 413, "review_draft_too_large")
    assert rows(client) == {}
    # Exactly 128 KiB is accepted (unknown fields are ignored).
    exact = json.dumps({**draft(), "padding": ""}).encode()
    exact = json.dumps({**draft(), "padding": "x" * (128 * 1024 - len(exact))}).encode()
    assert len(exact) == 128 * 1024
    response = client.put(f"/v1/review-drafts/{CARD}", content=exact,
                          headers={**MAC, "Content-Type": "application/json"})
    assert response.status_code == 200, response.text
    assert "padding" not in response.json()


@pytest.mark.parametrize("content", [b"", b"not json", b"[1, 2]", b'"text"', b"null", b"\xff\xfe{"])
def test_a_put_body_that_is_not_a_json_object_is_refused(client, content):
    response = client.put(f"/v1/review-drafts/{CARD}", content=content,
                          headers={**MAC, "Content-Type": "application/json"})
    assert_error(response, 422, "invalid_review_draft")


def test_fields_left_out_are_empty_and_unknown_fields_are_ignored(client):
    answer = put(client, body={"before_tags": ["OK"], "answer_shown_at": "2026-11-22T19:12:03Z"})
    assert (answer["before_note"], answer["based_on_answer_at"]) == ("", None)
    assert "answer_shown_at" not in answer and "answer_shown_at" not in client.get(
        f"/v1/review-drafts/{CARD}", headers=MAC).json()
    assert put(client, body={})["deleted"] is True


def test_5_7_drafts_belong_to_their_library(router_client):  # noqa: F811
    written = put(router_client, headers=MAC)
    assert router_client.get(f"/v1/review-drafts/{CARD}", headers=MAC).json() == written
    assert_error(router_client.get(f"/v1/review-drafts/{CARD}", headers=OTHER), 404, "review_draft_not_found")
    assert changes(router_client, OTHER) == {"changes": [], "cursor": 0, "more": False}
    assert changes(router_client, OTHER, after=0, wait=0)["changes"] == []
    # The other Library's own draft of the same card is its own, and the first Library never sees it.
    theirs = put(router_client, body=draft(tags=("Sure",), note="theirs"), headers=OTHER)
    assert theirs["revision"] == 1 and theirs["sequence"] == 1
    assert router_client.get(f"/v1/review-drafts/{CARD}", headers=MAC).json() == written
    assert changes(router_client, MAC)["changes"] == [written]
    # A wait in one Library is not ended by a write in the other.
    cursor = changes(router_client, OTHER)["cursor"]
    thread, result = run_in_thread(
        lambda: router_client.get("/v1/review-drafts/changes", params={"after": cursor, "wait": 2},
                                  headers=OTHER)
    )
    time.sleep(0.4)
    put(router_client, body=draft(tags=("Unsure",)), headers=MAC)
    thread.join(timeout=10)
    assert result["response"].json() == {"changes": [], "cursor": cursor, "more": False}
    assert result["elapsed"] >= 1.9


# ------------------------------------------------------------------ the changes request


def test_a_wait_with_nothing_new_answers_empty_after_the_wait_not_before(client):
    written = put(client)
    started = time.monotonic()
    answer = changes(client, PHONE, after=written["sequence"], wait=1)
    elapsed = time.monotonic() - started
    assert answer == {"changes": [], "cursor": written["sequence"], "more": False}
    assert 0.9 <= elapsed < 3, elapsed
    # Without wait it answers at once.
    started = time.monotonic()
    assert changes(client, PHONE, after=written["sequence"])["changes"] == []
    assert time.monotonic() - started < 0.5


def test_writing_the_same_content_again_does_not_end_a_wait(client):
    written = put(client)
    thread, result = run_in_thread(
        lambda: client.get("/v1/review-drafts/changes", params={"after": written["sequence"], "wait": 2},
                           headers=PHONE)
    )
    time.sleep(0.4)
    assert put(client) == written
    remove(client, card=OTHER_CARD, reason="cleared")
    remove(client, card=OTHER_CARD, reason="cleared")  # a tombstone deleted again: nothing new
    thread.join(timeout=10)
    # Only the first delete of OTHER_CARD is a change.
    [change] = result["response"].json()["changes"]
    assert change["card_id"] == OTHER_CARD and change["reason"] == "cleared"
    assert result["elapsed"] < 0.4 + 1.0
    cursor = change["sequence"]
    started = time.monotonic()
    assert put(client) == written
    assert changes(client, PHONE, after=cursor, wait=1)["changes"] == []
    assert time.monotonic() - started >= 0.9


def test_a_wait_without_after_and_without_drafts_answers_the_first_change(client):
    thread, result = run_in_thread(
        lambda: client.get("/v1/review-drafts/changes", params={"wait": 10}, headers=PHONE)
    )
    time.sleep(0.4)
    written = put(client)
    thread.join(timeout=10)
    assert result["elapsed"] < 0.4 + 1.0
    assert result["response"].json() == {"changes": [{**written, "from_this_device": False}],
                                         "cursor": written["sequence"], "more": False}


def test_a_wait_that_began_without_after_answers_a_tombstone_too(client):
    """The first change of a Library may be a delete: the waiting device hears of it."""
    assert changes(client, PHONE) == {"changes": [], "cursor": 0, "more": False}
    thread, result = run_in_thread(
        lambda: client.get("/v1/review-drafts/changes", params={"after": 0, "wait": 10}, headers=PHONE)
    )
    time.sleep(0.4)
    tombstone = remove(client, reason="answered")
    thread.join(timeout=10)
    assert result["elapsed"] < 0.4 + 1.0
    assert result["response"].json() == {"changes": [{**tombstone, "from_this_device": False}],
                                         "cursor": tombstone["sequence"], "more": False}


def test_a_write_of_another_process_ends_the_wait_at_the_next_database_read(client):
    """No NOTIFY on SQLite: the waiter reads the database again every POLLING_RECHECK_SECONDS."""
    cursor = changes(client)["cursor"]
    other_process = review_drafts.ReviewDraftService(client.app.state.database)
    thread, result = run_in_thread(
        lambda: client.get("/v1/review-drafts/changes", params={"after": cursor, "wait": 10}, headers=PHONE)
    )
    time.sleep(0.4)
    written, changed = other_process.put("test-device", CARD, json.dumps(draft()).encode())
    thread.join(timeout=10)
    assert changed
    assert result["elapsed"] < 0.4 + review_drafts.POLLING_RECHECK_SECONDS + 1.0
    assert result["response"].json()["changes"] == [{**written, "from_this_device": False}]


@pytest.mark.parametrize(
    "params",
    [{"after": "x"}, {"after": "1.5"}, {"after": "1e3"}, {"wait": "2.5"}, {"wait": "soon"},
     {"after": "9" * 40}],
)
def test_a_non_integer_after_or_wait_is_400(client, params):
    response = client.get("/v1/review-drafts/changes", params=params, headers=MAC)
    assert_error(response, 400, "invalid_review_draft")


def test_wait_is_limited_to_0_to_25_seconds(client):
    started = time.monotonic()
    assert changes(client, after=1, wait=-10) == {"changes": [], "cursor": 0, "more": False}
    assert time.monotonic() - started < 0.5
    assert review_drafts.MAX_WAIT_SECONDS == 25


def test_changes_are_oldest_first_in_pages_of_200(client):
    service = client.app.state.review_drafts
    written = [
        service.put("second-device", f"card-{index:03d}", json.dumps(draft(tags=(f"T{index}",))).encode())[0]
        for index in range(203)
    ]
    service.delete("test-device", "card-000", "answered")
    service.put("second-device", "card-001", json.dumps(draft(tags=("Changed",))).encode())

    first = changes(client, MAC, after=0)  # every current draft, in pages
    assert first["more"] is True and len(first["changes"]) == 200
    expected = [f"card-{index:03d}" for index in range(2, 202)]
    assert [change["card_id"] for change in first["changes"]] == expected
    assert first["cursor"] == first["changes"][-1]["sequence"]
    rest = changes(client, MAC, after=first["cursor"])
    assert rest["more"] is False
    assert [(change["card_id"], change.get("reason")) for change in rest["changes"]] == [
        ("card-202", None), ("card-000", "answered"), ("card-001", None)]
    sequences = [change["sequence"] for change in first["changes"] + rest["changes"]]
    assert sequences == sorted(sequences) and len(set(sequences)) == len(sequences)

    # After a cursor, changes include tombstones and come oldest first.
    page = changes(client, PHONE, after=written[0]["sequence"])
    assert page["more"] is True and len(page["changes"]) == 200
    assert page["changes"][0]["card_id"] == "card-002"
    assert all(change["from_this_device"] for change in page["changes"])


def test_concurrent_writers_get_distinct_increasing_sequences_and_no_lost_revision(client):
    results: list[dict] = []
    lock = threading.Lock()

    def write(index: int) -> None:
        headers = MAC if index % 2 else PHONE
        own = client.put(f"/v1/review-drafts/card-{index}", json=draft(tags=(f"T{index}",)), headers=headers)
        shared = client.put(f"/v1/review-drafts/{CARD}", json=draft(tags=(f"T{index}",)), headers=headers)
        with lock:
            results.extend([own.json(), shared.json()])

    threads = [threading.Thread(target=write, args=(index,)) for index in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(results) == 24
    sequences = [result["sequence"] for result in results]
    assert len(set(sequences)) == 24 and set(sequences) == set(range(1, 25))
    shared = sorted((result for result in results if result["card_id"] == CARD), key=lambda r: r["sequence"])
    # Every write of the shared card counted: revisions follow the sequence order.
    assert [result["revision"] for result in shared] == list(range(1, 13))
    assert client.get(f"/v1/review-drafts/{CARD}", headers=MAC).json()["revision"] == 12


# ------------------------------------------------------------------ tombstones, revisions, card IDs


def test_card_ids_are_compared_case_insensitively_and_stored_lowercase(client):
    upper = put(client, card=CARD.upper())
    assert upper["card_id"] == CARD
    assert client.get(f"/v1/review-drafts/{CARD}", headers=PHONE).json()["revision"] == 1
    assert put(client, card=CARD, body=draft(tags=("OK",)))["revision"] == 2
    assert remove(client, card="6F1C2D3E-0000-4000-8000-000000000001")["card_id"] == CARD
    assert list(rows(client)) == [CARD]
    # The server does not check that the card exists; any 1 to 128 [A-Za-z0-9-] is an ID.
    assert put(client, card="A" * 128)["card_id"] == "a" * 128


def test_a_delete_without_a_draft_is_recorded_so_the_other_devices_hear_of_it(client):
    remove(client, card=OTHER_CARD)
    cursor = changes(client, PHONE)["cursor"]
    tombstone = remove(client, reason=None)  # no body: reason cleared
    assert tombstone["reason"] == "cleared" and tombstone["revision"] == 1
    assert changes(client, PHONE, after=cursor)["changes"] == [{**tombstone, "from_this_device": False}]
    # Deleting a tombstone again changes nothing...
    assert remove(client, reason=None, headers=PHONE) == {**tombstone, "from_this_device": False}
    assert changes(client, PHONE, after=tombstone["sequence"])["changes"] == []
    # ...except "answered" after "cleared" (emptied, then answered): the other devices Sync for it.
    answered = remove(client, reason="answered")
    assert answered["reason"] == "answered" and answered["sequence"] > tombstone["sequence"]
    assert changes(client, PHONE, after=tombstone["sequence"])["changes"] == [{**answered, "from_this_device": False}]
    # An answered tombstone stays answered.
    assert remove(client, reason="answered") == answered
    assert remove(client, reason="cleared", headers=PHONE) == {**answered, "from_this_device": False}


@pytest.mark.parametrize(
    "content", [b"not json", b"[]", b'{"reason": "done"}', b'{"reason": 1}']
)
def test_a_delete_body_must_name_a_known_reason(client, content):
    put(client)
    response = client.request("DELETE", f"/v1/review-drafts/{CARD}", content=content, headers=MAC)
    assert_error(response, 422, "invalid_review_draft")
    assert client.get(f"/v1/review-drafts/{CARD}", headers=MAC).status_code == 200


def test_delete_bodies_may_be_empty_or_name_no_reason(client):
    for content in (b"", b"  ", b"{}", b'{"reason": null}'):
        put(client)
        response = client.request("DELETE", f"/v1/review-drafts/{CARD}", content=content, headers=MAC)
        assert response.status_code == 200 and response.json()["reason"] == "cleared", content


def test_revisions_go_on_counting_through_deletes(client):
    assert put(client)["revision"] == 1
    assert remove(client, reason="answered")["revision"] == 2
    again = put(client, body=draft(note="Next time"))
    assert again["revision"] == 3 and "deleted" not in again
    assert put(client, body={"before_tags": []})["revision"] == 4
    # A draft written again with the content it had before the delete is a change.
    assert put(client, body=draft(note="Next time"))["revision"] == 5


def test_drafts_are_not_part_of_the_library(client):
    def operations() -> int:
        with client.app.state.database.session_factory() as session:
            return session.scalar(sa.select(sa.func.count()).select_from(Operation))

    before_changes = client.get("/v1/changes", headers=MAC).json()
    before_projections = client.get("/v1/projections", headers=MAC).json()
    count = operations()
    put(client)
    remove(client, reason="answered")
    put(client, card=OTHER_CARD)
    assert operations() == count
    assert client.get("/v1/changes", headers=MAC).json() == before_changes
    assert client.get("/v1/projections", headers=MAC).json() == before_projections


# ------------------------------------------------------------------ §3 retention


def test_old_tombstones_are_deleted_and_old_drafts_become_cleared_tombstones(client):
    client.app.state.review_drafts._next_prune = time.monotonic() + 3600  # only writes prune here
    put(client, card="answered-long-ago")
    remove(client, card="answered-long-ago", reason="answered")
    put(client, card="abandoned", headers=PHONE)
    put(client, card="recent")
    remove(client, card="recently-answered", reason="answered")
    age(client, "answered-long-ago", 31)
    age(client, "abandoned", 30.5)
    age(client, "recent", 29)
    age(client, "recently-answered", 29)
    cursor = changes(client)["cursor"]

    trigger = put(client, card="trigger")  # every write prunes
    stored = rows(client)
    assert "answered-long-ago" not in stored
    assert stored["abandoned"].deleted and stored["abandoned"].deleted_reason == "cleared"
    assert stored["abandoned"].device_id == review_drafts.SERVER_DEVICE_ID
    assert not stored["recent"].deleted and stored["recently-answered"].deleted
    # The cleared draft is a change every device hears of, from none of them.
    for headers in (MAC, PHONE):
        feed = changes(client, headers, after=cursor)["changes"]
        assert [change["card_id"] for change in feed] == ["trigger", "abandoned"]
        assert feed[1] == {"card_id": "abandoned", "deleted": True, "reason": "cleared", "revision": 2,
                           "sequence": trigger["sequence"] + 1, "updated_at": feed[1]["updated_at"],
                           "from_this_device": False}
    assert_error(client.get("/v1/review-drafts/abandoned", headers=PHONE), 404, "review_draft_not_found")
    # The new tombstone is kept 30 days from now.
    age(client, "abandoned", 29.9)
    put(client, card="trigger", body=draft(tags=("OK",)))
    assert "abandoned" in rows(client)


def test_reads_prune_at_most_every_interval(client):
    service = client.app.state.review_drafts
    put(client, card="abandoned")
    age(client, "abandoned", 31)
    service._next_prune = time.monotonic() + 3600
    assert client.get("/v1/review-drafts/abandoned", headers=MAC).status_code == 200
    service._next_prune = 0.0
    assert_error(client.get("/v1/review-drafts/abandoned", headers=MAC), 404, "review_draft_not_found")
    assert service._next_prune > time.monotonic() + review_drafts.PRUNE_INTERVAL_SECONDS - 5
    # A changes request prunes too, and its feed has the change.
    put(client, card="other")
    age(client, "other", 31)
    service._next_prune = 0.0
    cursor = rows(client)["abandoned"].sequence
    assert [(change["card_id"], change["reason"]) for change in changes(client, after=cursor)["changes"]] == [
        ("other", "cleared")]
    assert service.prune() == 0  # nothing left to prune


def test_the_sequence_never_goes_back_when_the_newest_rows_are_pruned(client):
    put(client, card="first")
    last = remove(client, card="first", reason="answered")
    age(client, "first", 31)
    assert client.app.state.review_drafts.prune() == 0
    assert rows(client) == {}
    # The highest sequence handed out is still the cursor, and the next change is above it.
    assert changes(client) == {"changes": [], "cursor": last["sequence"], "more": False}
    assert put(client, card="second")["sequence"] == last["sequence"] + 1


def test_a_schema_without_the_counter_row_starts_above_the_stored_sequences(client):
    put(client, card="first")
    put(client, card="second")
    with client.app.state.database.session_factory() as session:
        session.execute(sa.delete(ReviewDraftCounter))
        session.commit()
    assert changes(client)["cursor"] == 2
    assert put(client, card="third")["sequence"] == 3
    with client.app.state.database.session_factory() as session:
        assert session.get(ReviewDraftCounter, 1).last_sequence == 3


# ------------------------------------------------------------------ shutdown and migration


def test_stopping_ends_a_waiting_changes_request_at_once(client):
    cursor = changes(client)["cursor"]
    thread, result = run_in_thread(
        lambda: client.get("/v1/review-drafts/changes", params={"after": cursor, "wait": 20}, headers=PHONE)
    )
    time.sleep(0.5)
    stopped_at = time.monotonic()
    client.portal.call(client.app.state.held_requests.stop)
    thread.join(timeout=10)
    assert time.monotonic() - stopped_at < 1.5
    assert result["response"].json() == {"changes": [], "cursor": cursor, "more": False}


def counter_rows(engine) -> list[tuple]:
    with engine.connect() as connection:
        found = connection.execute(sa.text("select id, last_sequence from review_draft_counter"))
        return [tuple(row) for row in found]


def test_migration_0038_creates_and_drops_the_draft_tables(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    monkeypatch.setenv("THOUGHTS_DATABASE_URL", url)
    tables = {"review_drafts", "review_draft_counter"}
    engine = sa.create_engine(url)
    try:
        Base.metadata.create_all(
            engine, tables=[table for table in Base.metadata.sorted_tables if table.name not in tables]
        )
        config = alembic_config(url)
        command.stamp(config, "0037_reading_overlay_requests")
        command.upgrade(config, "0038_review_drafts")
        inspector = sa.inspect(engine)
        for name in tables:
            assert {column["name"] for column in inspector.get_columns(name)} == set(
                Base.metadata.tables[name].columns.keys()
            )
            assert {index["name"] for index in inspector.get_indexes(name)} == {
                index.name for index in Base.metadata.tables[name].indexes
            }
        assert any(index["unique"] for index in inspector.get_indexes("review_drafts")
                   if index["name"] == "ix_review_drafts_sequence")
        assert counter_rows(engine) == [(1, 0)]
        command.downgrade(config, "0037_reading_overlay_requests")
        assert not tables & set(sa.inspect(engine).get_table_names())

        # A server that created review_drafts itself: the counter starts above its sequences.
        Base.metadata.tables["review_drafts"].create(engine)
        with engine.begin() as connection:
            connection.execute(sa.insert(Base.metadata.tables["review_drafts"]).values(
                card_id="card", before_tags=[], before_note="", based_on_answer_at=None, revision=4,
                sequence=7, updated_at=datetime.now(UTC), device_id="test-device", deleted=True,
                deleted_reason="cleared"))
        command.upgrade(config, "0038_review_drafts")
        assert counter_rows(engine) == [(1, 7)]
        command.downgrade(config, "0037_reading_overlay_requests")

        # A server that auto-created its whole schema already has both tables.
        Base.metadata.create_all(engine)
        command.upgrade(config, "0038_review_drafts")
        with engine.connect() as connection:
            version = connection.scalar(sa.text("select version_num from alembic_version"))
        assert version == "0038_review_drafts"
    finally:
        engine.dispose()


def test_migration_0038_follows_0037():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    assert script.get_revision("0038_review_drafts").down_revision == "0037_reading_overlay_requests"
    # 0039_project_links is the head now (test_project_links).
    assert "0038_review_drafts" in {revision.revision for revision in script.iterate_revisions("heads", "base")}
