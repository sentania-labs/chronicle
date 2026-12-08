"""The one status-label helper, held against the state machine.

The labels are render layer only: the API's status values, the stored
records, and the board's filter query values keep the state machine's own
strings. A reader sees four words; the finer statuses are detail.
"""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from chronicle.api.deps import Services
from chronicle.api.models import DRAFT_STATUSES, FeedbackEntry
from chronicle.api.ui_status import (
    STATUS_LABELS,
    STATUS_WORDS,
    Detail,
    came_back_from_review,
    filter_options,
    label_counts,
    parse_status_filter,
    status_details,
    status_label,
)

from .conftest import auth
from .test_ui import make_draft

# Issue #70: everything before approval reads Draft, and approval is its own
# word. `previewed` is never produced any more but still has a label, since a
# record not yet migrated can load.
EXPECTED = {
    "drafting": "Draft",
    "in_review": "Draft",
    "previewed": "Draft",
    "revision_requested": "Draft",
    "unpublished": "Draft",
    "approved": "Approved",
    "published": "Published",
    "rejected": "Rejected",
    "deleted": "Deleted",
}


def test_every_status_has_a_label_and_the_labels_match_status_words() -> None:
    # A status added to the state machine fails here until it is given a label.
    assert set(STATUS_LABELS) == set(DRAFT_STATUSES)
    assert STATUS_WORDS == ("Draft", "Approved", "Published", "Rejected", "Deleted")
    for status in DRAFT_STATUSES:
        assert status_label(status) == EXPECTED[status]
    assert set(STATUS_LABELS.values()) == set(STATUS_WORDS)


def test_expected_table_covers_the_whole_state_machine() -> None:
    assert set(EXPECTED) == set(DRAFT_STATUSES)


def _feedback(services: Services, draft_id: str, action: str, text: str = "x") -> None:
    services.store._append_feedback(
        FeedbackEntry(
            draft_id=draft_id,
            author="editor",
            created_at="2026-09-01T10:00:00-05:00",
            action=action,
            version_no=1,
            text=text,
        )
    )


# --- Detail --------------------------------------------------------------


def test_the_facts_the_finer_statuses_carried_are_detail() -> None:
    assert status_details("drafting") == []
    assert status_details("in_review") == []
    assert status_details("published") == []
    assert status_details("rejected") == []
    assert status_details("unpublished") == [Detail("Was published")]
    # The badge already says Approved; the detail never repeats it (issue #70).
    assert status_details("approved") == []
    assert status_details("drafting", came_back=True) == [Detail("Came back from review", "warn")]
    # A built preview is detail on a working draft: current or out of date.
    for status in ("drafting", "in_review", "revision_requested"):
        assert status_details(status, preview_built=True, has_preview=True) == [
            Detail("Preview built")
        ]
        assert status_details(status, preview_built=True, has_preview=False) == [
            Detail("Preview out of date")
        ]
    # No build at all (or the board, which passes neither): no preview detail.
    assert status_details("drafting", has_preview=True) == []
    # Past the working stages a preview is not news.
    for status in ("approved", "published", "rejected", "unpublished", "previewed"):
        details = status_details(status, preview_built=True, has_preview=True)
        assert Detail("Preview built") not in details
    # Two facts at once: both show.
    assert [
        d.text
        for d in status_details("drafting", came_back=True, preview_built=True, has_preview=True)
    ] == [
        "Came back from review",
        "Preview built",
    ]
    # A publish in flight is detail on whichever word the status has.
    assert status_details("approved", publish_run_active=True)[-1] == Detail("Publishing")
    assert status_details("approved", publish_pr_open=True)[-1] == Detail("Publish PR open")
    assert status_details("published", unpublish_pr_open=True) == [Detail("Unpublish PR open")]


def test_came_back_is_read_from_event_order_not_the_status_alone() -> None:
    # revision_requested is the fact directly, regardless of the seqs.
    assert came_back_from_review("revision_requested", request_seq=None, answered_seq=None)
    assert came_back_from_review("revision_requested", request_seq=2, answered_seq=5)
    # request_seq newer than answered_seq (or no answer at all): open.
    assert came_back_from_review("drafting", request_seq=5, answered_seq=None)
    assert came_back_from_review("previewed", request_seq=5, answered_seq=2)
    # No request at all: never open.
    assert not came_back_from_review("drafting", request_seq=None, answered_seq=None)
    assert not came_back_from_review("drafting", request_seq=None, answered_seq=2)
    # A later answer (submit, approve, publish, reject or unpublish) settles it.
    assert not came_back_from_review("drafting", request_seq=2, answered_seq=5)
    assert not came_back_from_review("previewed", request_seq=2, answered_seq=5)
    # Only these three statuses can carry an open request; everything else is
    # False without even looking at the seqs.
    for status in ("in_review", "approved", "published", "rejected", "unpublished"):
        assert not came_back_from_review(status, request_seq=5, answered_seq=None)


def test_came_back_does_not_reappear_after_a_resubmit_and_preview() -> None:
    # The reviewer's scenario: request_revision (seq 2), then a preview
    # (drafting), then a resubmit to in_review (seq 4), then a further
    # preview success lands back on previewed. The resubmit is the newer
    # event, so the request is answered even though the status is previewed
    # again, exactly as it was on the first pass through revision_requested.
    assert not came_back_from_review("previewed", request_seq=2, answered_seq=4)
    # Straight out of revision_requested with no resubmit yet, previewed does
    # still show it: this is the case #37 was closed for.
    assert came_back_from_review("previewed", request_seq=5, answered_seq=2)


def test_board_shows_the_four_word_status_with_the_detail_beside_it(
    client: TestClient, services: Services
) -> None:
    make_draft(services, "revision_requested", title="Sent back")
    built = make_draft(services, "in_review", title="Built")
    _build_preview(services, built)
    make_draft(services, "unpublished", title="Pulled", with_publish=True)
    make_draft(services, "approved", title="Going out")
    board = client.get("/content/drafts").text
    assert "Needs revision" not in board
    assert "Previewed<" not in board
    assert "Unpublished<" not in board
    for detail in ("Came back from review", "Was published"):
        assert board.count(f">{detail}</span>") == 1
    # The board does not know whether a preview is current, so it shows none.
    assert "Preview built" not in board and "Preview out of date" not in board
    # The warn tone moved with the signal.
    assert 'lat-badge--warn">Came back from review</span>' in board
    assert board.count(">Draft</span>") == 3
    assert board.count(">Approved</span>") == 1
    assert ">In review</span>" not in board


def test_a_preview_does_not_erase_that_a_reviewer_sent_it_back(
    client: TestClient, services: Services
) -> None:
    # Issue #37: Preview on a revision_requested draft stages a revise, which
    # used to clear `Needs revision` and with it the reviewer's request.
    draft_id = make_draft(services, "in_review", title="Reviewed")
    client.post(
        f"/content/drafts/{draft_id}/actions/request_revision", data={"feedback": "tighten it"}
    )
    assert services.store.get_draft(draft_id).status == "revision_requested"
    assert ">Came back from review</span>" in client.get("/content/drafts").text

    previewed = client.post(f"/content/drafts/{draft_id}/actions/preview")
    assert previewed.status_code == 200
    assert services.store.get_draft(draft_id).status == "drafting"
    board = client.get("/content/drafts").text
    assert ">Came back from review</span>" in board
    editor = client.get(f"/content/drafts/{draft_id}").text
    assert '<span id="status-detail" data-refresh>' in editor
    assert ">Came back from review</span>" in editor

    # Resubmitting answers it: the draft is in review, which reads Draft.
    client.post(f"/content/drafts/{draft_id}/actions/submit")
    assert services.store.get_draft(draft_id).status == "in_review"
    board = client.get("/content/drafts").text
    assert "Came back from review" not in board
    assert ">Draft</span>" in board
    assert ">In review</span>" not in board


def _build_preview(services: Services, draft_id: str) -> None:
    """A succeeded preview run of the draft's current version."""
    store = services.store
    draft = store.get_draft(draft_id)
    run = store._queue_run(draft_id, "preview")
    store.index.upsert_run(run)
    store.start_run(run.id, "builder-1", "0.164.0", False, built_version=draft.version_no)
    store.finish_run(run.id, "builder-1", True, {"preview_url": f"/preview/{draft.slug}/"})


def _finish_queued_preview(services: Services, draft_id: str) -> None:
    store = services.store
    draft = store.get_draft(draft_id)
    run = store.last_run(draft_id, kind="preview")
    assert run is not None
    store.start_run(run.id, "builder-1", "0.164.0", False, built_version=draft.version_no)
    store.finish_run(run.id, "builder-1", True, {"preview_url": f"/preview/{draft.slug}/"})


def test_came_back_still_shows_after_a_preview_straight_out_of_revision_requested(
    client: TestClient, services: Services
) -> None:
    """The event-ordering fix, first half: request revision, revise (via
    Preview), and a successful build, which leaves the draft at `drafting`
    (issue #70), with no resubmit yet. The request is still open, so the
    badge must show."""
    draft_id = make_draft(services, "in_review", title="Reviewed")
    client.post(
        f"/content/drafts/{draft_id}/actions/request_revision", data={"feedback": "tighten it"}
    )
    client.post(f"/content/drafts/{draft_id}/actions/preview")
    _finish_queued_preview(services, draft_id)
    assert services.store.get_draft(draft_id).status == "drafting"

    board = client.get("/content/drafts").text
    assert ">Came back from review</span>" in board
    editor = client.get(f"/content/drafts/{draft_id}").text
    assert ">Came back from review</span>" in editor


def test_came_back_does_not_show_after_a_full_resubmit_round_trip(
    client: TestClient, services: Services
) -> None:
    """The event-ordering fix, second half, and the reviewer's own scenario
    (part-b, fix round finding A): request revision, revise, preview, a real
    resubmit back to in_review, then a further preview success, which leaves
    it in review (issue #70). The resubmit answers the request, so the badge
    must not show."""
    draft_id = make_draft(services, "in_review", title="Reviewed")
    client.post(
        f"/content/drafts/{draft_id}/actions/request_revision", data={"feedback": "tighten it"}
    )
    client.post(f"/content/drafts/{draft_id}/actions/preview")
    _finish_queued_preview(services, draft_id)
    assert services.store.get_draft(draft_id).status == "drafting"

    client.post(f"/content/drafts/{draft_id}/actions/submit")
    assert services.store.get_draft(draft_id).status == "in_review"
    client.post(f"/content/drafts/{draft_id}/actions/preview")
    _finish_queued_preview(services, draft_id)
    assert services.store.get_draft(draft_id).status == "in_review"

    board = client.get("/content/drafts").text
    assert "Came back from review" not in board
    editor = client.get(f"/content/drafts/{draft_id}").text
    assert "Came back from review" not in editor


def test_a_rejected_then_restored_draft_did_not_come_back(
    client: TestClient, services: Services
) -> None:
    draft_id = make_draft(services, "in_review")
    client.post(f"/content/drafts/{draft_id}/actions/reject", data={"feedback": "no"})
    client.post(f"/content/drafts/{draft_id}/actions/restore")
    assert services.store.get_draft(draft_id).status == "drafting"
    assert "Came back from review" not in client.get("/content/drafts").text


def test_a_revised_published_post_does_not_show_a_stale_request(
    client: TestClient, services: Services
) -> None:
    draft_id = make_draft(services, "drafting", with_publish=True)
    _feedback(services, draft_id, "request_revision")
    assert "Came back from review" not in client.get("/content/drafts").text


def test_editor_details_come_from_what_the_page_already_knows(
    client: TestClient, services: Services
) -> None:
    draft_id = make_draft(services, "in_review")
    editor = client.get(f"/content/drafts/{draft_id}").text
    # `make_draft` records no preview run, so there is no preview detail.
    assert "Preview built" not in editor and "Preview out of date" not in editor
    assert re.search(r'id="status-pill"[^>]*>Draft</span>', editor)

    _build_preview(services, draft_id)
    editor = client.get(f"/content/drafts/{draft_id}").text
    assert ">Preview built</span>" in editor
    assert re.search(r'id="status-pill"[^>]*>Draft</span>', editor)

    draft = services.store.get_draft(draft_id)
    services.store.save_draft(draft_id, "scott", draft.version_no, draft.frontmatter, "edited")
    editor = client.get(f"/content/drafts/{draft_id}").text
    assert ">Preview out of date</span>" in editor
    assert "Preview built" not in editor

    published = make_draft(services, "approved", with_publish=True)
    editor = client.get(f"/content/drafts/{published}").text
    assert ">In review</span>" not in editor
    assert re.search(r'id="status-pill"[^>]*>Approved</span>', editor)


def test_an_approved_post_shows_exactly_one_approved_badge(
    client: TestClient, services: Services
) -> None:
    # Issue #70: Approved is the status word now, so the detail no longer
    # repeats it beside the badge.
    draft_id = make_draft(services, "approved", with_publish=True)
    _build_preview(services, draft_id)
    editor = client.get(f"/content/drafts/{draft_id}").text
    assert editor.count(">Approved</span>") == 1
    assert re.search(r'id="status-pill"[^>]*>Approved</span>', editor)


# --- The filter ------------------------------------------------------------


def test_the_filter_lists_status_words_that_map_onto_all_values() -> None:
    options = filter_options()
    assert [text for _value, text in options] == list(STATUS_WORDS)
    assert len({text for _value, text in options}) == 5
    covered = [status for value, _text in options for status in parse_status_filter(value)]
    assert sorted(covered) == sorted(DRAFT_STATUSES)
    values = dict((text, value) for value, text in options)
    assert values["Published"] == "published"
    assert values["Rejected"] == "rejected"
    assert values["Deleted"] == "deleted"
    assert parse_status_filter(values["Approved"]) == ["approved"]
    assert "in_review" in parse_status_filter(values["Draft"])
    assert parse_status_filter("previewed") == ["previewed"]
    assert parse_status_filter(None) == []
    # A repeated status in a hand-typed URL does not double the list.
    assert parse_status_filter("drafting,drafting") == ["drafting"]
    assert parse_status_filter("drafting,previewed,drafting") == ["drafting", "previewed"]


def test_board_filter_has_each_word_once_and_no_raw_status_text(
    client: TestClient, services: Services
) -> None:
    board = client.get("/content/drafts").text
    select = board[board.index('<select class="lat-select" id="status"') :]
    select = select[: select.index("</select>")]
    texts = re.findall(r">([^<]+)</option>", select)
    assert texts == ["all", "Draft", "Approved", "Published", "Rejected", "Deleted"]
    assert '<option value="published">Published</option>' in select
    assert '<option value="rejected">Rejected</option>' in select
    assert '<option value="deleted">Deleted</option>' in select
    draft_value = dict((text, value) for value, text in filter_options())["Draft"]
    assert sorted(draft_value.split(",")) == sorted(
        ["drafting", "in_review", "previewed", "revision_requested", "unpublished"]
    )
    assert f'<option value="{draft_value}">Draft</option>' in select


def test_a_word_filter_finds_every_status_it_covers(client: TestClient, services: Services) -> None:
    make_draft(services, "drafting", title="Alpha")
    make_draft(services, "previewed", title="Bravo")  # a legacy record, not yet migrated
    make_draft(services, "revision_requested", title="Charlie")
    make_draft(services, "unpublished", title="Delta", with_publish=True)
    make_draft(services, "in_review", title="Echo")
    make_draft(services, "approved", title="Foxtrot")
    make_draft(services, "rejected", title="Golf")

    draft_value = dict((text, value) for value, text in filter_options())["Draft"]
    found = client.get("/content/drafts", params={"status": draft_value}).text
    for shown in ("Alpha", "Bravo", "Charlie", "Delta", "Echo"):
        assert shown in found
    for hidden in ("Foxtrot", "Golf"):
        assert hidden not in found
    assert f'<option value="{draft_value}" selected>Draft</option>' in found

    approved = client.get("/content/drafts", params={"status": "approved"}).text
    assert "Foxtrot" in approved and "Echo" not in approved and "Alpha" not in approved
    assert '<option value="approved" selected>Approved</option>' in approved


def test_a_raw_status_query_value_still_works_and_is_not_mislabelled(
    client: TestClient, services: Services
) -> None:
    make_draft(services, "previewed", title="Bravo")
    make_draft(services, "drafting", title="Alpha")
    found = client.get("/content/drafts?status=previewed").text
    assert "Bravo" in found and "Alpha" not in found
    # It is not one of the four options, so it is not shown as the wider word.
    assert '<option value="previewed" selected>previewed</option>' in found
    assert "selected>Draft<" not in found
    raw_review = client.get("/content/drafts?status=in_review")
    assert raw_review.status_code == 200
    published = client.get("/content/drafts?status=published").text
    assert '<option value="published" selected>Published</option>' in published


def test_admin_status_counts_are_summed_under_the_four_words(
    admin_client: TestClient, services: Services
) -> None:
    for status in ("drafting", "previewed", "revision_requested", "in_review", "approved"):
        make_draft(services, status)
    assert label_counts({"drafting": 1, "previewed": 2, "in_review": 1, "approved": 1}) == {
        "Draft": 4,
        "Approved": 1,
        "Published": 0,
        "Rejected": 0,
        "Deleted": 0,
    }
    page = admin_client.get("/admin").text
    assert page.count("<td>Draft</td>") == 1
    assert page.count("<td>Approved</td>") == 1
    assert "<td>In review</td>" not in page
    assert "<td>Previewed</td>" not in page and "<td>Needs revision</td>" not in page


def test_the_api_still_speaks_the_raw_status_values(
    client: TestClient, services: Services, agent_token: str
) -> None:
    draft_id = make_draft(services, "in_review")
    response = client.get(f"/v1/drafts/{draft_id}", headers=auth(agent_token))
    assert response.status_code == 200
    assert response.json()["status"] == "in_review"


def test_board_labels_render_and_filter_values_stay_raw(
    client: TestClient, services: Services
) -> None:
    make_draft(services, "revision_requested", title="Needs work")
    board = client.get("/content/drafts")
    assert ">Draft</span>" in board.text
    assert "status: revision_requested" not in board.text
    # The filter's option values are the API's, only the text is friendly.
    assert '<option value="published">Published</option>' in board.text
    assert "Needs revision" not in board.text

    filtered = client.get("/content/drafts?status=revision_requested")
    assert "Needs work" in filtered.text


def test_editor_pill_uses_the_label(client: TestClient, services: Services) -> None:
    draft_id = make_draft(services, "revision_requested")
    editor = client.get(f"/content/drafts/{draft_id}")
    assert re.search(r'id="status-pill"[^>]*>Draft</span>', editor.text)
    assert ">Came back from review</span>" in editor.text
    assert ">revision_requested<" not in editor.text


def test_admin_status_page_uses_labels(admin_client: TestClient, services: Services) -> None:
    make_draft(services, "in_review")
    make_draft(services, "approved")
    response = admin_client.get("/admin")
    assert response.status_code == 200
    assert "<td>Approved</td>" in response.text
    assert "<td>approved</td>" not in response.text
    assert "In review" not in response.text
    assert "<td>in_review</td>" not in response.text
