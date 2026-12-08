"""Author-facing names for a draft's status.

The state machine's own strings (`in_review`, `revision_requested`) are the
API contract, the stored records, and the filter query values, and none of
them change. This is render layer only: `status_label` is what every UI
template calls when it shows a draft's status to a human, the same way
`ui_time.local_time` is the one place a stamp becomes a clock time.

A reader sees exactly four words: Draft, Approved, Published, Rejected
(issue #70). Everything before approval is Draft, whether or not it was
submitted or previewed: from the editor's side those are one stage, written
and waiting on him. The state machine tracks facts a reader does not think of
as states (a preview was built, a reviewer asked for changes, the post was
once live); those are shown as detail next to the four-word status, by
`status_details`, never as a status of their own.

The mapping is a plain dict so a test can hold it against `DRAFT_STATUSES`:
adding a status to the state machine fails `tests/test_ui_status.py` until it
is given a label here. At render time an unknown value is shown as it is
rather than failing a whole page over one record; the test is the guard.
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import DRAFT_STATUSES

DRAFT = "Draft"
APPROVED = "Approved"
PUBLISHED = "Published"
REJECTED = "Rejected"
DELETED = "Deleted"

# The whole vocabulary a reader sees, in the order the board's filter lists it.
STATUS_WORDS: tuple[str, ...] = (DRAFT, APPROVED, PUBLISHED, REJECTED, DELETED)
FOUR_WORDS: tuple[str, ...] = (DRAFT, APPROVED, PUBLISHED, REJECTED)

STATUS_LABELS: dict[str, str] = {
    "drafting": DRAFT,
    "in_review": DRAFT,
    "previewed": DRAFT,
    "revision_requested": DRAFT,
    "unpublished": DRAFT,
    "approved": APPROVED,
    "published": PUBLISHED,
    "rejected": REJECTED,
    "deleted": DELETED,
}


# Which Lattice state colour a status carries, or "" for the neutral badge.
# A state colour carries state and nothing else: `published` is done (ok) and
# `rejected` / `deleted` are bad/removed. Draft and Approved stay neutral on
# purpose: the label already says which, and colouring them apart would be
# decoration. "Waiting on a person" (warn) is no longer a status colour; it
# belongs to the `Came back from review` detail (`status_details`), which is
# where a draft that a reviewer sent back is told apart on the board.
STATUS_TONES: dict[str, str] = {
    "drafting": "",
    "previewed": "",
    "revision_requested": "",
    "unpublished": "",
    "in_review": "",
    "approved": "",
    "published": "ok",
    "rejected": "bad",
    "deleted": "bad",
}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def status_tone(status: str) -> str:
    return STATUS_TONES.get(status, "")


def label_counts(counts: dict[str, int]) -> dict[str, int]:
    """Per-status counts summed under the human labels, in vocabulary
    order. A status the mapping does not know keeps its own name."""
    totals: dict[str, int] = {word: 0 for word in STATUS_WORDS}
    for status, count in counts.items():
        label = status_label(status)
        totals[label] = totals.get(label, 0) + count
    return totals


# --- The board's filter ----------------------------------------------------
#
# The filter's query values are the state machine's and stay so: `?status=` on
# the board still takes one raw status. A label covers several statuses, so
# its option carries them as a comma list, which `parse_status_filter` reads
# back. Nothing on the API side takes a list.


def statuses_for_label(label: str) -> tuple[str, ...]:
    return tuple(status for status in DRAFT_STATUSES if STATUS_LABELS.get(status) == label)


def filter_options() -> list[tuple[str, str]]:
    """(query value, text) for each status label, in vocabulary order."""
    return [(",".join(statuses_for_label(word)), word) for word in STATUS_WORDS]


def parse_status_filter(value: str | None) -> list[str]:
    """The raw statuses a `?status=` value names: one, or a comma list.

    De-duplicated, order preserved, so a repeated status in a hand-typed URL
    (`?status=drafting,drafting`) does not render its cards twice.
    """
    seen: dict[str, None] = {}
    for part in (value or "").split(","):
        if part:
            seen[part] = None
    return list(seen)


# --- Detail ------------------------------------------------------------------
#
# What the eight statuses know that the four words do not say. Each is a
# (text, tone) pair for a small badge beside the status badge.

CAME_BACK = "Came back from review"
WAS_PUBLISHED = "Was published"
PREVIEW_BUILT = "Preview built"
PREVIEW_STALE = "Preview out of date"
PUBLISHING = "Publishing"
PUBLISH_PR_OPEN = "Publish PR open"
UNPUBLISH_PR_OPEN = "Unpublish PR open"
DELETE_PENDING = "Delete pending"


def came_back_from_review(
    status: str, *, request_seq: int | None, answered_seq: int | None
) -> bool:
    """True while a reviewer's request for changes is still unanswered.

    Read from the event stream (`Index.revision_answer_seqs`), not the
    feedback log: `request_seq` is the newest event that moved the draft to
    `revision_requested`, `answered_seq` the newest event that moved it back
    out of the author's hands (a submit to `in_review`, or review ending in
    `approved`, `published`, `rejected` or `unpublished`). The request is
    still open exactly when it happened more recently than any such answer,
    which is an ordering question the event stream settles exactly: every
    status change writes one (`store._append_event`), including `submit` and
    `approve`, which the feedback log never recorded and which is what made
    the older, log-only version of this check unable to tell a fresh
    `revise` apart from an answered resubmit once both landed on
    `previewed`, or tell a stale request apart from one a later publish had
    already answered. Neither gap needs a special case now: the event
    ordering resolves both, `previewed` included.

    `revision_requested` is that fact directly, true regardless of the seqs:
    reaching that status this round always is the request. `drafting` and
    `previewed` are where the seqs decide it, since both are reached whether
    or not a resubmit came in between; every other status is never open.
    """
    if status == "revision_requested":
        return True
    if status not in ("drafting", "previewed"):
        return False
    if request_seq is None:
        return False
    return answered_seq is None or request_seq > answered_seq


@dataclass(frozen=True)
class Detail:
    text: str
    tone: str = ""


def status_details(
    status: str,
    *,
    came_back: bool = False,
    preview_built: bool = False,
    has_preview: bool = False,
    publish_run_active: bool = False,
    publish_pr_open: bool = False,
    unpublish_pr_open: bool = False,
    delete_pending: bool = False,
) -> list[Detail]:
    """The facts to show beside a status badge, most important first.

    `preview_built` is whether the last preview build succeeded at all, and
    `has_preview` whether it built the draft's current text; the board knows
    neither and passes the defaults. The rest are what the editor already
    computes for its buttons. Nothing here repeats the status badge itself,
    so an approved post shows one "Approved", never two.
    """
    details: list[Detail] = []
    if delete_pending:
        details.append(Detail(DELETE_PENDING, "warn"))
    if came_back:
        details.append(Detail(CAME_BACK, "warn"))
    if preview_built and status in ("drafting", "in_review", "revision_requested"):
        details.append(Detail(PREVIEW_BUILT if has_preview else PREVIEW_STALE))
    if status == "unpublished":
        details.append(Detail(WAS_PUBLISHED))
    if publish_run_active:
        details.append(Detail(PUBLISHING))
    elif publish_pr_open:
        details.append(Detail(PUBLISH_PR_OPEN))
    if unpublish_pr_open:
        details.append(Detail(UNPUBLISH_PR_OPEN))
    return details
