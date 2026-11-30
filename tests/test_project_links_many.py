# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A Project shared with several people at once: one link per person, the owner's Library the hub
(protocol/project-links.md 16, 29 Nov 2026)."""

from __future__ import annotations

import pytest
import test_project_links
from test_project_links import (
    MEMBER,
    NOTES,
    PROJECT_ID,
    THIRD,
    Device,
    _comment,
    _comment_payload,
    _feedback,
    _feedback_payload,
    _post_feedback,
    _shared_project,
    handles,
)

from thoughts_server import project_links
from thoughts_server.models import ProjectLink
from thoughts_server.project_links import (
    ProjectLinkError,
    ProjectLinkService,
    audit_project_link,
    listing,
    share_project,
    unshare_project,
)

FEEDBACK_ID = "6a1e2b3c-4d5e-4f60-8a7b-9c0d1e2f3a4b"

# The fixtures of the two-Library tests: the owner (default), dana and carla.
libraries = test_project_links.libraries
router = test_project_links.router


def _share_with(client, username: str) -> str:
    return share_project(handles(client), PROJECT_ID, owner_library="default", member_username=username)[
        "link_id"
    ]


def _settle(client, rounds: int = 4) -> None:
    """The link service's comparisons, as the API runs them (every link of every Library), until quiet."""
    service = ProjectLinkService(handles(client), request_builds=False)
    for _ in range(rounds):
        service.run_once(force=True)


def _three(client) -> dict:
    shared = _shared_project(client)
    shared["third"] = Device(client, THIRD)
    shared["links"] = {name: _share_with(client, name) for name in ("dana", "carla")}
    return shared


def _texts(shared: dict, path: str) -> list[str | None]:
    return [shared[who].text(path) for who in ("owner", "member", "third")]


def test_a_project_is_shared_with_two_people_and_every_edit_reaches_everyone(router):
    shared = _three(router)
    owner, dana, carla, notes = shared["owner"], shared["member"], shared["third"], shared["notes"]
    assert shared["links"]["dana"] != shared["links"]["carla"]
    # Both copies are seeded with the owner's Project.
    assert _texts(shared, notes) == [NOTES] * 3
    assert dana.project()["name"] == carla.project()["name"] == "Shared math"
    # The owner's edit reaches both people.
    owner.write(notes, NOTES.replace("Third paragraph.", "Third paragraph, by the owner."))
    _settle(router)
    assert len(set(_texts(shared, notes))) == 1 and "by the owner" in carla.text(notes)
    # A member's edit reaches the owner and, from the owner's Library, the other member.
    text = dana.text(notes).replace("First paragraph", "First paragraph (dana)")
    dana.write(notes, text)
    _settle(router)
    assert _texts(shared, notes) == [text] * 3
    # Both members change different paragraphs at once: the owner's Library merges, everyone converges.
    dana.write(notes, text.replace("Second paragraph", "Second paragraph (dana)"))
    carla.write(notes, text.replace("Third paragraph, by the owner.", "Third paragraph (carla)."))
    _settle(router)
    final = owner.text(notes)
    assert "Second paragraph (dana)" in final and "Third paragraph (carla)." in final
    assert _texts(shared, notes) == [final] * 3
    # A new file of one member reaches everyone; its deletion too.
    proof = shared["folder"] + "/tex/fragments/proof.tex"
    carla.write(proof, "Carla's proof.\n")
    _settle(router)
    assert _texts(shared, proof) == ["Carla's proof.\n"] * 3
    dana.delete(proof)
    _settle(router)
    assert _texts(shared, proof) == [None] * 3
    # Every link is clean, and the owner's Library lists both people.
    found = handles(router)
    for name, link_id in shared["links"].items():
        member = found[name]
        report = audit_project_link(found, PROJECT_ID, owner_library="default", member_username=name)
        assert not report["problems"], report
        with member.session() as session:
            assert session.get(ProjectLink, link_id).status == "active"
    with found["default"].session() as session:
        rows = [(row["peer_username"], row["role"], row["status"]) for row in listing(session)["links"]]
    assert sorted(rows) == [("carla", "owner", "active"), ("dana", "owner", "active")]


def test_an_edit_beats_a_deletion_across_two_members(router):
    shared = _three(router)
    dana, carla = shared["member"], shared["third"]
    figure = shared["folder"] + "/tex/fragments/figure.tex"
    # dana deletes the figure while carla edits it: the edit wins everywhere.
    dana.delete(figure)
    carla.write(figure, "A figure caption, improved by carla.\n")
    _settle(router)
    assert _texts(shared, figure) == ["A figure caption, improved by carla.\n"] * 3


def test_two_members_editing_one_line_get_one_conflict_in_the_owners_library(router):
    shared = _three(router)
    owner, dana, carla, notes = shared["owner"], shared["member"], shared["third"], shared["notes"]
    dana.write(notes, NOTES.replace("Second paragraph, which", "Second paragraph (dana), which"))
    carla.write(notes, NOTES.replace("Second paragraph, which", "Second paragraph (carla), which"))
    _settle(router)
    # The first member's version reached the owner; the second one's clashes there, mirrored to them.
    conflicts = owner.conflicts()
    assert len(conflicts) == 1 and conflicts[0]["path"] == notes
    mirrored = [who for who in ("member", "third") if shared[who].conflicts()]
    assert len(mirrored) == 1
    # The owner resolves it: everyone gets the resolution, no conflict is left anywhere.
    resolved = NOTES.replace("Second paragraph, which", "Second paragraph (both), which")
    owner.resolve(conflicts[0], resolved)
    _settle(router)
    assert _texts(shared, notes) == [resolved] * 3
    assert owner.conflicts() == dana.conflicts() == carla.conflicts() == []


def test_a_members_comment_reaches_the_other_member_naming_who_made_it(router):
    shared = _three(router)
    found = handles(router)
    a, b, c = found["default"], found["dana"], found["carla"]
    document = shared["owner"].project()["documents"][0]
    shared["member"].comment(
        _comment_payload("c-many-1", document, contents="Dana asks.", author="Dana")
    )
    _settle(router)
    assert _comment(b, "c-many-1")[2].get("shared_author") is None
    assert _comment(a, "c-many-1")[2]["shared_author"] == {"username": "dana"}
    # Through the owner's Library the copy keeps naming the person who made it, not the owner.
    _, deleted, copied = _comment(c, "c-many-1")
    assert (
        not deleted
        and copied["contents"] == "Dana asks."
        and copied["shared_author"] == {"username": "dana"}
    )
    # carla replies; dana sees the reply as carla's.
    reply = _comment_payload(
        "c-many-2",
        document,
        contents="Carla answers.",
        parent="c-many-1",
        root="c-many-1",
        at="2026-11-27T10:05:00Z",
        author="Carla",
    )
    shared["third"].comment(reply)
    _settle(router)
    assert _comment(b, "c-many-2")[2]["shared_author"] == {"username": "carla"}
    assert _comment(a, "c-many-2")[2]["shared_author"] == {"username": "carla"}
    # A document comment made with Comment… by carla reaches dana as carla's too.
    _post_feedback(shared["third"], _feedback_payload(FEEDBACK_ID, document, comment="Carla's remark."))
    _settle(router)
    assert _feedback(b, FEEDBACK_ID)[2]["shared_author"] == {"username": "carla"}
    assert _feedback(a, FEEDBACK_ID)[2]["shared_author"] == {"username": "carla"}


def test_stopping_or_leaving_ends_one_persons_link_only(router):
    shared = _three(router)
    owner, dana, carla, notes = shared["owner"], shared["member"], shared["third"], shared["notes"]
    found = handles(router)
    # The owner stops sharing with dana: his copy freezes, carla keeps following.
    unshare_project(found, PROJECT_ID, owner_library="default", member_username="dana")
    owner.write(notes, NOTES + "% after dana\n")
    _settle(router)
    assert carla.text(notes) == NOTES + "% after dana\n" and dana.text(notes) == NOTES
    dana.write(notes, NOTES + "% dana's own copy\n")
    _settle(router)
    assert owner.text(notes) == carla.text(notes) == NOTES + "% after dana\n"
    # carla leaves by removing her copy: the owner's Project stays, dana's frozen copy too.
    carla.change("remove")
    _settle(router)
    with found["default"].session() as session:
        states = {row.member_username: (row.status, row.end_reason) for row in session.query(ProjectLink)}
    assert states == {"dana": ("ended", "revoke"), "carla": ("ended", "leave")}
    assert owner.project() is not None and owner.text(notes) == NOTES + "% after dana\n"
    # Shared again with dana: his link resumes (the same link), carla's stays ended.
    again = _share_with(router, "dana")
    assert again == shared["links"]["dana"]
    _settle(router)
    with found["default"].session() as session:
        live = [row.member_username for row in session.query(ProjectLink) if row.status == "active"]
    assert live == ["dana"]


def test_the_owner_removing_the_project_ends_every_link(router):
    shared = _three(router)
    shared["owner"].change("remove")
    _settle(router)
    found = handles(router)
    with found["default"].session() as session:
        assert {row.status for row in session.query(ProjectLink)} == {"ended"}
    for name in ("dana", "carla"):
        with found[name].session() as session:
            [row] = session.query(ProjectLink).all()
            assert (row.status, row.end_reason) == ("frozen", "owner_removed_project")
    assert shared["member"].text(shared["notes"]) == shared["third"].text(shared["notes"]) == NOTES


def test_the_same_person_twice_a_members_reshare_and_the_limit_are_refused(router, monkeypatch):
    shared = _three(router)
    with pytest.raises(ProjectLinkError) as refused:
        _share_with(router, "dana")
    assert refused.value.error_code == "project_link_exists" and "dana" in str(refused.value)
    assert refused.value.details["member_username"] == "dana"
    # A member does not share the Project on (no chains).
    with pytest.raises(ProjectLinkError) as refused:
        share_project(handles(router), PROJECT_ID, owner_library="dana", member_username="carla")
    assert refused.value.error_code == "project_link_exists" and "taylor" in str(refused.value)
    # As many people as MEMBER_LIMIT; then a new person is refused.
    unshare_project(handles(router), PROJECT_ID, owner_library="default", member_username="carla")
    monkeypatch.setattr(project_links, "MEMBER_LIMIT", 1)
    with pytest.raises(ProjectLinkError) as refused:
        _share_with(router, "carla")
    assert refused.value.error_code == "project_link_limit"
    assert shared["third"].text(shared["notes"]) == NOTES


def test_the_member_listing_has_its_own_link_only(router):
    _three(router)
    for headers, peer in ((MEMBER, "taylor"), (THIRD, "taylor")):
        links = router.get("/v1/project-links", headers=headers).json()["links"]
        assert [(link["role"], link["peer_username"]) for link in links] == [("member", peer)]
