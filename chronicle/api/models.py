"""The record shapes of spec section 4, as they are stored on disk.

Every model here round-trips through JSON in `data/repo/`: what
`model_dump(mode="json", by_alias=True)` writes is exactly the file, and the
file is the durable record. The index and the API responses are both derived
from these.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

# Spec section 4 says "Hugo allowlist"; which keys are in it is ADR 007,
# amended 2026-09-16 against the real blog's 347 posts and the dashboard
# port's field set.
FRONTMATTER_ALLOWLIST = (
    "title",
    "author",
    "type",
    "date",
    "lastmod",
    "draft",
    "url",
    "slug",
    "description",
    "summary",
    "categories",
    "tags",
    "series",
    "featureImage",
    "shareImage",
)

# The social channels a draft can carry a suggested announcement for (ADR
# 021). Fixed, not open: announcements are draft-only text a human copies by
# hand, so a new channel is a deliberate change here, never a caller's key.
ANNOUNCEMENT_CHANNELS = ("x", "bluesky", "linkedin")

SUBMISSION_STATUSES = ("new", "claimed", "drafted", "discarded")
DRAFT_STATUSES = (
    "drafting",
    "in_review",
    "revision_requested",
    # No longer produced (issue #70): kept so a record written before that
    # still loads until `Store.migrate_previewed` moves it at startup.
    "previewed",
    "approved",
    "published",
    "unpublished",
    "rejected",
    "deleted",
)
RUN_KINDS = ("preview", "publish", "unpublish", "delete", "preview_teardown")
# A run is queued by the api, claimed and moved to building by a builder, and
# ends succeeded or failed. `requeued` is not a status: a run a crashed
# builder left behind goes back to `queued`, which is the same state it was
# in before anyone claimed it.
RUN_STATUSES = ("queued", "building", "succeeded", "failed")


def now_stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def slugify(title: str) -> str:
    kebab = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return kebab


# A slug becomes a filename component (`posts/{slug}.json`) in more than one
# place (digest, draft slug pinning, from_post import): this is the one
# pattern all of them check against, so `/` and `..` can never reach a path.
SLUG_PATTERN = re.compile(r"^[a-z0-9_-]+$")


def is_valid_slug(slug: str) -> bool:
    return bool(slug) and bool(SLUG_PATTERN.fullmatch(slug))


class Material(BaseModel):
    name: str
    text: str | None = None
    url: str | None = None


class Submission(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    created_at: str
    from_: str = Field(alias="from")
    brief: str
    materials: list[Material] = []
    image_ids: list[str] = []
    status: str = "new"
    claimed_by: str | None = None
    draft_id: str | None = None
    # The submission as first posted is version 1, so a record written before
    # submissions were mutable (no field on disk) reads back as version 1 and
    # the first revision is version 2. Deliberately not 0: unlike a draft, a
    # submission never exists without content.
    version_no: int = 1


class SubmissionVersion(BaseModel):
    """One revision of a submission's editable content (brief, materials,
    image ids), stored beside the record so a stale write can be shown what
    moved underneath it. The internal git history carries the same diffs."""

    submission_id: str
    version_no: int
    author: str
    created_at: str
    base_version: int
    message: str = ""
    brief: str = ""
    materials: list[Material] = []
    image_ids: list[str] = []


class DraftImage(BaseModel):
    image_id: str
    filename: str
    role: str
    # The path the post itself used to reach this image (a frontmatter value
    # or a body reference), kept so publish (C4) can rewrite references
    # against wherever the image ends up. None for images picked up only by
    # the static/images/<slug>/ directory sweep, which has no reference to
    # record.
    source_ref: str | None = None


def to_lf(text: str) -> str:
    """Text with LF line endings only: CRLF and a lone CR both become LF.

    A draft's body is always stored and compared in this form (issue #51),
    so a body imported or saved with CRLF never diffs as a full rewrite
    against the editor's LF on its next save."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


class Claim(BaseModel):
    author: str
    since: str


class Draft(BaseModel):
    id: str
    created_at: str
    updated_at: str
    slug: str | None = None
    # The directory name under static/images/ this draft's images live in,
    # pinned once and never recomputed (ADR 015): the last non-empty path
    # segment of frontmatter["url"] when one is set (an import, or a new
    # draft that already has a url), the pinned slug otherwise. Set at the
    # same moment the slug is pinned (import, or first preview/approve).
    image_dir: str | None = None
    # ADR 028: what the filename and default url are built from, pinned with
    # the slug. Routing only, never a publication date: `frontmatter["date"]`
    # holds a date only when somebody (or a prior publication) set one. None on
    # a record pinned before this field, which routes by its frontmatter date.
    route_date: str | None = None
    # The date the post carried when it was first observed live on main. Kept
    # through an unpublish, which clears `live_published`.
    first_published_date: str | None = None
    title: str = ""
    frontmatter: dict[str, Any] = {}
    body: str = ""
    status: str = "drafting"
    version_no: int = 0
    source_submission: str | None = None
    source_post: dict[str, str] | None = None
    images: list[DraftImage] = []
    # The old advisory claim (issue #64 replaced it with the editor lock, ADR
    # 025). A record that still carries one loads with it dropped, so no
    # response shows a holder nobody can release any more (Codex round).
    claim: Claim | None = None

    @field_validator("claim", mode="before")
    @classmethod
    def _drop_legacy_claim(cls, value: Any) -> None:
        return None

    # Issue #51: a record stored with CRLF before this rule loads as LF, and
    # nothing assigned to `body` reaches disk with a CR in it.
    @field_validator("body", mode="before")
    @classmethod
    def _body_lf(cls, value: Any) -> Any:
        return to_lf(value) if isinstance(value, str) else value

    @field_serializer("body")
    def _dump_body_lf(self, value: str) -> str:
        return to_lf(value)

    # What the last successful publish or unpublish run actually wrote
    # (branch, PR number and URL, the commit sha, the post's path and url,
    # the stamped date, the exact image site-paths placed, and the post
    # file's own blob sha). Unpublish needs this to know precisely what to
    # delete without recomputing it from the draft's current state,
    # reconciliation's content_drift check compares against post_blob_sha,
    # and republish reads date from here to keep it stable (spec section 9).
    published: dict[str, Any] | None = None
    # What is currently live on main (post_path, url, date, images,
    # post_blob_sha): recorded when a publish/republish PR actually merges,
    # when digest lands a published working record, or when a draft is
    # imported with `from_post`, and cleared when an unpublish PR merges or
    # reconciliation marks the post unpublished. Kept separate from
    # `published` because `_publish` overwrites `published` the moment a
    # republish PR opens (before it merges), whereas unpublish and republish
    # stale-image cleanup need what is actually on main. None when not live
    # or on legacy records written before this field existed.
    live_published: dict[str, Any] | None = None
    # Suggested social announcements, one optional entry per channel in
    # ANNOUNCEMENT_CHANNELS (ADR 021). Draft-only: never frontmatter, never
    # part of the converted post, never sent anywhere by Chronicle. A record
    # written before this field existed loads with an empty mapping.
    announcements: dict[str, str] = {}
    # The public link the watcher last filled into `announcements` (issue
    # #71), so a later publish at a different url swaps it rather than
    # adding a second one. None until a publish merge has filled one.
    announcement_link: str | None = None
    # True while a delete is waiting on GitHub (closing an open publish PR,
    # running an unpublish PR, or waiting for an unpublish PR to merge). Not
    # a status: the post keeps its current status until the delete settles,
    # and edits and other actions are refused with 409 while this is set.
    delete_pending: bool = False


class Version(BaseModel):
    draft_id: str
    version_no: int
    author: str
    created_at: str
    base_version: int
    message: str = ""
    frontmatter: dict[str, Any] = {}
    body: str = ""
    # Carried so a version restores the announcements that were current when
    # it was written, the same way it restores frontmatter and body.
    announcements: dict[str, str] = {}

    # Same rule as `Draft.body` (issue #51), so a diff against a version
    # written with CRLF shows only the lines that changed.
    @field_validator("body", mode="before")
    @classmethod
    def _body_lf(cls, value: Any) -> Any:
        return to_lf(value) if isinstance(value, str) else value

    @field_serializer("body")
    def _dump_body_lf(self, value: str) -> str:
        return to_lf(value)


class FeedbackEntry(BaseModel):
    draft_id: str
    author: str
    created_at: str
    action: str
    version_no: int
    text: str
    # Set only for a `pr_closed` entry (issue 60 finding 1): the durable
    # marker `observe_pr_outcome` checks before writing a second one on a
    # retry. None on every entry written before this field existed and on
    # every other action, which never needs the check.
    pr_number: int | None = None


class Post(BaseModel):
    slug: str
    path: str
    title: str
    date: str
    sha: str


class Image(BaseModel):
    image_id: str
    sha256: str
    filename: str
    bytes: int
    mime: str


class Run(BaseModel):
    id: str
    draft_id: str
    kind: str
    status: str = "queued"
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    # Relative to the data directory, so the record survives the volume being
    # mounted somewhere else in another container.
    log_path: str | None = None
    # Rendered on the run page (chronicle/api/ui_templates.py:run_log_page), so
    # every value here is operator-facing, not developer-facing. `error_class`
    # is a fixed string naming what failed (see `GitHubApiError`'s docstring);
    # `message`, when present, is a fixed, non-leaking sentence written by the
    # caller, never `str(exc)` or other exception text. A writer that wants to
    # record exception detail puts it in the log and in `error_class`, never
    # in `result`.
    result: dict[str, Any] | None = None
    # Set when a builder claims the run: which builder took it, the Hugo it
    # actually used, and whether that Hugo differs from the version the site's
    # own Pages workflow names (spec section 8; drift never blocks a build).
    builder_id: str | None = None
    hugo_version: str | None = None
    toolchain_drift: bool = False
    # The draft's version_no at the moment this run's build actually read it,
    # so a `preview_succeeded` transition can be skipped when the draft has
    # since moved on to a newer version the build never saw (round C3 review).
    built_version: int | None = None
    # `store.text_fingerprint` of the frontmatter and body at `built_version`,
    # so an announcement-only save (issue #69) does not make the build stale.
    # None on a run started before this field existed.
    built_text: str | None = None
    # A publish run only: the draft's `version_no` when `approve` queued it,
    # which is the version the reviewer approved. The publisher refuses to
    # convert a draft that has moved past it (issue 41). None on a run queued
    # before this field existed, and on every other run kind.
    approved_version: int | None = None
    # Set by `Store.requeue_run` when a crashed builder or publisher put this
    # run back on the queue. `created_at` stays the record of when the run
    # was first created; the queue-timeout sweep measures its waiting window
    # from this instead so a run requeued after already sitting past the
    # timeout gets a fresh window rather than failing on the next sweep
    # (ADR 020 amendment). None on a run that has never been requeued.
    requeued_at: str | None = None
    # A `preview_teardown` run only: the slug and preview run id whose built
    # output should be removed. Recording the specific preview run id keeps a
    # late teardown from deleting a newer preview built after a restore.
    teardown_slug: str | None = None
    teardown_run_id: str | None = None


class WatchEntry(BaseModel):
    """One open Chronicle-opened PR the watcher is polling (ADR 013).

    Persisted at `data/repo/watch/<draft_id>.json`, one per draft: an
    idempotent re-run of `approve` or `unpublish` resets the same branch and
    updates the same PR rather than opening a second, so a draft never has
    more than one Chronicle PR open at a time.
    """

    draft_id: str
    kind: str  # "publish" | "unpublish"
    branch: str
    pr_number: int
    pr_url: str
    created_at: str
    poll_interval_seconds: float | None = None
    # The draft's `version_no` this run actually converted (`Run.built_version`,
    # stamped by `Store.start_run`). Checked against the draft's current
    # version when the PR merges, so a save made while the PR was still open
    # is not silently reported as published (round C4 review, P1). None for
    # `unpublish`, which never needs it.
    built_version: int | None = None


RECONCILE_FLAG_TYPES = (
    "draft_published_missing_on_main",
    "post_on_main_without_published_draft",
    "post_removed_without_unpublish",
    "slug_drift",
    "content_drift",
)
RECONCILE_RESOLUTIONS = ("mark_published", "mark_unpublished", "import_as_draft", "ignore")


class ReconcileFlag(BaseModel):
    """A mismatch between main and Chronicle's records (spec section 12, ADR 005).

    Flags only, never a correction: nothing here changes a draft or a post
    record on its own; `Store.resolve_flag` only acts once an admin picks a
    resolution.
    """

    id: str
    type: str
    created_at: str
    slug: str | None = None
    draft_id: str | None = None
    detail: str = ""
    # Set only on a `record_publish_behind_draft` flag (issue 60 finding
    # 2): the merge-specific identity that dedupe keys on, so a distinct
    # later publish-behind event (a different built/current version pair)
    # is never suppressed by an earlier, still-unresolved one for the same
    # draft. None on every flag written before this field existed and on
    # every other flag type.
    built_version: int | None = None
    current_version: int | None = None
    # The main blob sha a `content_drift` flag was raised against, so
    # resolving it `ignore` can record exactly what was acknowledged
    # (`Store.resolve_flag`) rather than re-deriving it from `detail` text.
    # None for every other flag type.
    main_sha: str | None = None
    resolved: bool = False
    resolution: str | None = None
    resolved_at: str | None = None
    resolved_by: str | None = None


class Event(BaseModel):
    seq: int
    ts: str
    type: str
    actor: str
    draft_id: str | None = None
    submission_id: str | None = None
    from_status: str | None = None
    to_status: str | None = None
    # Set only on a `draft.pr_merged` or `draft.pr_closed` event (issue 60
    # finding 1): the durable marker `observe_pr_outcome` checks before
    # writing a second one on a retry. None on every event written before
    # this field existed and on every other event type.
    pr_number: int | None = None


def render_submission_content(brief: str, materials: list[Material], image_ids: list[str]) -> str:
    """Render a submission version as text for diffing."""
    lines = ["brief:", brief, ""]
    for number, material in enumerate(materials, start=1):
        lines.append(f"material {number}: {material.name}")
        if material.url:
            lines.append(f"url: {material.url}")
        if material.text:
            lines.extend(["text:", material.text])
        lines.append("")
    lines.extend(f"image: {image_id}" for image_id in image_ids)
    return "\n".join(lines) + "\n"


def render_content(
    frontmatter: dict[str, Any], body: str, announcements: dict[str, str] | None = None
) -> str:
    """Render a version as text for diffing, in allowlist field order.

    Announcements are appended as a clearly labelled block after the body, in
    `ANNOUNCEMENT_CHANNELS` order, so an announcement-only save still shows a
    non-empty diff (a round of review found `_content_at` otherwise rendered
    only frontmatter and body, making such a save look like a no-op change).
    """
    lines = ["---"]
    for key in FRONTMATTER_ALLOWLIST:
        if key in frontmatter:
            value = frontmatter[key]
            rendered = value if isinstance(value, str) else repr(value)
            lines.append(f"{key}: {rendered}")
    lines.append("---")
    lines.append("")
    text = "\n".join(lines) + body
    if announcements:
        blocks = ["", "--- announcements ---"]
        for key in ANNOUNCEMENT_CHANNELS:
            if key in announcements:
                blocks.append(f"{key}: {announcements[key]}")
        text += "\n" + "\n".join(blocks) + "\n"
    return text
