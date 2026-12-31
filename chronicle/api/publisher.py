"""Publish and unpublish runs: the git data API and pull requests.

Spec section 9. Runs in the api process alongside the watcher (ADR 013): it
claims `publish` and `unpublish` queue entries, which the builder's own
`claim_next` never looks at (`kind="preview"` only), builds one commit
through the git data API, opens or updates a PR, and records the result on
the run and on the draft (`Store.record_publish_result`). Merge itself is
the watcher's job (`watcher.py`), not this module's.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from . import convert, lint
from . import digest as digest_mod
from .admin_deps import AdminServices, InstallationToken
from .errors import ApiError
from .github_client import (
    AppRepoOps,
    GitHubApiError,
    GitHubRepoOps,
    TestRepoOps,
    parse_owner_repo,
)
from .models import Draft, Run, WatchEntry, now_stamp
from .settings import DEFAULT_PUBLISH_QUEUE_TIMEOUT_SECONDS
from .store import Store

log = logging.getLogger("chronicle.api.publisher")

PUBLISHER_ACTOR = "chronicle-publisher"
PUBLISHER_RUN_KINDS = ("publish", "unpublish", "delete")
# The clock lives in convert.py, so store._pin_slug can use it without
# publisher.py and store.py importing each other.
PUBLISH_TZ = convert.PUBLISH_TZ
stamp_publish_date = convert.stamp_publish_date
HEARTBEAT_PATH = ("state", "publisher", "heartbeat.json")


class PublishFailed(Exception):
    def __init__(self, error_class: str, message: str) -> None:
        super().__init__(message)
        self.error_class = error_class


def _installation_token(admin: AdminServices, installation_id: str) -> str:
    """Mint-and-cache an installation token; duplicated from routes/admin.py
    and digest_runner.py on purpose (existing pattern: each caller of the
    App JWT flow keeps its own copy rather than share a private route
    helper across modules)."""
    cached = admin.cached_installation_token(installation_id)
    if cached is not None:
        expires = datetime.fromisoformat(cached.expires_at)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires > datetime.now(tz=UTC):
            return cached.token
    record = admin.github_store.load()
    assert record is not None
    app_jwt = admin.github_client.mint_app_jwt(record.app_id, admin.github_store.pem(record))
    minted = admin.github_client.mint_installation_token(app_jwt, installation_id)
    admin.cache_installation_token(
        installation_id, InstallationToken(token=minted["token"], expires_at=minted["expires_at"])
    )
    return str(minted["token"])


@dataclass(frozen=True)
class RepoTarget:
    ops: GitHubRepoOps
    owner: str
    repo: str
    default_branch: str
    # A raw bearer token, for the one caller that is not a GitHubRepoOps
    # method: `digest.clone_or_update`'s git-over-https auth (watcher and
    # reconcile both fetch the default branch after a merge, spec section 9
    # and 12), which needs a token string, not a JSON API call.
    token_provider: Any = None

    @property
    def repo_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}.git"


def build_repo_target(admin: AdminServices) -> RepoTarget | None:
    """The repo-scoped ops client and default branch, or None if nothing
    is configured yet (no GitHub App installed, no test-token mode)."""
    settings = admin.settings
    if settings.test_token_mode:
        if not settings.github_test_repo:
            raise PublishFailed(
                "test_token_misconfigured",
                "CHRONICLE_GITHUB_TEST_TOKEN is set but CHRONICLE_GITHUB_TEST_REPO is not",
            )
        owner, repo = parse_owner_repo(settings.github_test_repo)
        token = settings.github_test_token or ""
        test_ops: GitHubRepoOps = TestRepoOps(
            owner=owner, repo=repo, api_base=settings.github_api_base, static_token=token
        )
        return RepoTarget(
            ops=test_ops,
            owner=owner,
            repo=repo,
            default_branch="main",
            token_provider=lambda: token,
        )

    record = admin.github_store.load()
    if record is None or not record.owner_repo or not record.default_branch:
        return None
    installation_id = record.installation_id
    if not installation_id:
        return None
    owner, repo = parse_owner_repo(record.owner_repo)
    token_provider = lambda: _installation_token(admin, installation_id)  # noqa: E731
    app_ops: GitHubRepoOps = AppRepoOps(
        owner=owner, repo=repo, api_base=settings.github_api_base, token_provider=token_provider
    )
    return RepoTarget(
        ops=app_ops,
        owner=owner,
        repo=repo,
        default_branch=record.default_branch,
        token_provider=token_provider,
    )


def _pr_title(draft: Draft, kind: str) -> str:
    verb = "Publish" if kind == "publish" else "Unpublish"
    return f"{verb}: {draft.title}"


def _pr_body(
    draft: Draft,
    kind: str,
    run_id: str,
    preview_url: str | None,
    post_url: str | None,
    images: list[dict[str, str]],
) -> str:
    summary = str(draft.frontmatter.get("summary") or draft.frontmatter.get("description") or "")
    lines = [f"# {draft.title}", ""]
    if summary:
        lines += [summary, ""]
    # The post's own page inside the preview site is the useful link; the
    # site root is kept as a second line for anyone who wants to browse from
    # there. A run recorded before post_url existed carries only the root.
    if post_url:
        lines.append(f"Preview: {post_url}")
        if preview_url and preview_url != post_url:
            lines.append(preview_url)
        lines.append("")
    elif preview_url:
        lines += [f"Preview: {preview_url}", ""]
    lines.append(f"Run: {run_id}")
    if images:
        lines.append("")
        lines.append("Images:")
        lines.extend(f"- {image['url']}" for image in images)
    lines += ["", f"chronicle: {kind}"]
    return "\n".join(lines)


def _open_or_update_pr(
    store: Store,
    ops: GitHubRepoOps,
    default_branch: str,
    branch: str,
    draft: Draft,
    kind: str,
    run_id: str,
    preview_url: str | None,
    post_url: str | None,
    images: list[dict[str, str]],
    built_version: int | None,
) -> WatchEntry:
    """Idempotent: an already-open PR for this branch gets its body updated
    instead of a second PR being opened, whether or not this process still
    has the earlier watch record (a restart, or a first-ever publish after
    an abandoned attempt, both go through this same path)."""
    body = _pr_body(draft, kind, run_id, preview_url, post_url, images)
    open_prs = ops.list_open_pulls_by_head(branch)
    if open_prs:
        pr = open_prs[0]
        ops.update_pull_body(int(pr["number"]), body)
    else:
        pr = ops.create_pull(_pr_title(draft, kind), branch, default_branch, body)
    entry = WatchEntry(
        draft_id=draft.id,
        kind=kind,
        branch=branch,
        pr_number=int(pr["number"]),
        pr_url=str(pr["html_url"]),
        created_at=now_stamp(),
        built_version=built_version,
    )
    store.record_watch(entry, PUBLISHER_ACTOR)
    return entry


def _reset_branch(ops: GitHubRepoOps, default_branch: str, branch: str, commit_sha: str) -> None:
    existing = ops.get_ref(f"heads/{branch}")
    if existing is None:
        ops.create_ref(f"heads/{branch}", commit_sha)
    else:
        ops.update_ref(f"heads/{branch}", commit_sha, force=True)


def _base_tree_sha(ops: GitHubRepoOps, default_branch: str) -> tuple[str, str]:
    ref = ops.get_ref(f"heads/{default_branch}")
    if ref is None:
        raise PublishFailed("default_branch_missing", f"no ref heads/{default_branch} on the repo")
    base_sha = str(ref["object"]["sha"])
    commit = ops.get_commit(base_sha)
    return base_sha, str(commit["tree"]["sha"])


def _publish(
    store: Store, ops: GitHubRepoOps, default_branch: str, draft: Draft, run: Run
) -> dict[str, Any]:
    if run.approved_version is not None and draft.version_no != run.approved_version:
        # `Store.save_draft` refuses new versions while this run is in flight,
        # so this is the backstop for any other writer: never convert text
        # that is not the version `approve` was given. The run fails and the
        # draft returns to `in_review` with a feedback entry (issue 41).
        raise PublishFailed(
            "draft_moved_since_approval",
            f"draft {draft.id} was approved at version {run.approved_version} but is now at"
            f" version {draft.version_no}",
        )
    if not draft.slug:
        raise PublishFailed("no_slug", f"draft {draft.id} has no pinned slug")

    # Check for dangling image references before conversion (issue 86).
    _check_missing_image_refs(draft)

    # `live_record` is what is on main now, for the stale-image cleanup below.
    # `draft.published` counts only for a legacy record with no
    # `live_published`.
    live_record = draft.live_published
    if live_record is None and store.is_live_on_main(draft):
        live_record = draft.published
    prior_date = store.prior_publication_date(draft)
    # ADR 028: both stamps come from the run's creation time, so a requeued run
    # commits the same file and a fresh attempt after a failure gets a new one.
    run_date = convert.publish_date_from(run.created_at)
    stamped_frontmatter = dict(draft.frontmatter)
    if not stamped_frontmatter.get("date"):
        stamped_frontmatter["date"] = prior_date or run_date
    if live_record or prior_date:
        stamped_frontmatter["lastmod"] = run_date
    linted_body, lint_warnings = lint.lint_and_normalize_body(draft.body, slug=draft.slug)
    for warning in lint_warnings:
        log.info("run %s: lint: %s", run.id, warning)
    # The normalization pass can add leading slashes that turn bare
    # ``images/<slug>/file`` refs into ``/images/<slug>/file`` refs; check
    # again so that those newly-formed refs are also validated (issue 86
    # review, P2).
    _check_missing_image_refs_for_body(linted_body, draft)
    working_draft = draft.model_copy(
        update={"body": linted_body, "frontmatter": stamped_frontmatter}
    )
    static_dir = digest_mod.read_static_dir_from_state(store.data_dir)
    content_dir = digest_mod.read_content_dir_from_state(store.data_dir)
    new_post_dir = digest_mod.read_new_post_dir_from_state(store.data_dir)
    converted = convert.convert(working_draft, static_dir, content_dir, new_post_dir)

    base_sha, base_tree = _base_tree_sha(ops, default_branch)
    post_blob_sha = ops.create_blob(
        base64.b64encode(converted.text.encode("utf-8")).decode("ascii")
    )
    entries: list[dict[str, Any]] = [
        {"path": converted.post_path, "mode": "100644", "type": "blob", "sha": post_blob_sha}
    ]
    images: list[dict[str, str]] = []
    for placement in converted.images:
        data = store.image_blob(placement.image_id).read_bytes()
        blob_sha = ops.create_blob(base64.b64encode(data).decode("ascii"))
        entries.append(
            {"path": placement.site_path, "mode": "100644", "type": "blob", "sha": blob_sha}
        )
        images.append({"path": placement.site_path, "url": placement.url})

    # A republish that detached an image since the last merged publish must
    # delete its old blob from main, or `record_publish_result` below
    # overwrites the saved image list and a later unpublish never learns the
    # orphan needs removing (round C4 review, P2). Read from `live_published`
    # (what is actually on main) rather than an unmerged republish PR's
    # `draft.published`, falling back to `draft.published` only for legacy live
    # records written before `live_published` existed.
    prior_paths = (
        set()
        if not live_record or live_record.get("kind") == "unpublish"
        else {image["path"] for image in live_record.get("images", [])}
    )
    new_paths = {placement.site_path for placement in converted.images}
    for stale_path in sorted(prior_paths - new_paths):
        entries.append({"path": stale_path, "mode": "100644", "type": "blob", "sha": None})

    tree_sha = ops.create_tree(base_tree, entries)
    verb = "update" if live_record or prior_date else "publish"
    commit_sha = ops.create_commit(f"chronicle: {verb} {draft.slug}", tree_sha, [base_sha])

    branch = f"post/{draft.slug}"
    _reset_branch(ops, default_branch, branch, commit_sha)

    preview_run = store.last_run(draft.id, kind="preview")
    preview_url = None
    if preview_run is not None and preview_run.status == "succeeded":
        result = preview_run.result or {}
        if not result.get("torn_down"):
            preview_url = result.get("preview_url")
    post_url = store.resolve_run_post_url(preview_run, draft)

    watch = _open_or_update_pr(
        store,
        ops,
        default_branch,
        branch,
        draft,
        "publish",
        run.id,
        preview_url,
        post_url,
        images,
        run.built_version,
    )

    store.record_publish_result(
        draft.id,
        PUBLISHER_ACTOR,
        kind="publish",
        branch=branch,
        pr_number=watch.pr_number,
        pr_url=watch.pr_url,
        commit_sha=commit_sha,
        post_path=converted.post_path,
        url=converted.url,
        date=str(stamped_frontmatter["date"]),
        images=images,
        post_blob_sha=post_blob_sha,
    )
    return {
        "branch": branch,
        "pr_number": watch.pr_number,
        "pr_url": watch.pr_url,
        "commit_sha": commit_sha,
    }


def _live_unpublish_target(store: Store, draft: Draft) -> dict[str, Any] | None:
    """The post and image set currently live on main for `draft`.

    Prefers `draft.live_published` (recorded when a publish PR actually merged,
    on digest, or on `from_post`) so an unmerged republish PR that overwrote
    `draft.published` cannot poison the delete tree with unmerged images or
    omit detached images still on main. Falls back to `draft.published` for
    legacy records written before `live_published` existed, and to
    `draft.source_post` for legacy `from_post` imports with no `published`
    dict yet.
    """
    if draft.live_published is not None:
        return draft.live_published
    if draft.published is not None:
        return draft.published
    if draft.source_post is not None:
        slug = draft.source_post.get("slug") or draft.slug or ""
        post_path = draft.source_post.get("path") or ""
        if not post_path:
            return None
        date = str(draft.frontmatter.get("date") or "")
        sha = str(draft.source_post.get("sha") or "")
        if slug:
            try:
                post = store.get_post(slug)
                date = post.date or date
                sha = post.sha or sha
            except ApiError:
                pass
        images = store.site_images_for_post(post_path, draft.image_dir or slug)
        return {
            "kind": "source_post",
            "post_path": post_path,
            "url": convert.post_url(draft, slug),
            "date": date,
            "images": images,
            "post_blob_sha": sha,
        }
    return None


def _unpublish(
    store: Store, ops: GitHubRepoOps, default_branch: str, draft: Draft, run: Run
) -> dict[str, Any]:
    published = _live_unpublish_target(store, draft)
    if not published:
        raise PublishFailed(
            "not_published", f"draft {draft.id} has no recorded publish to unpublish"
        )
    slug = draft.slug or ""
    branch = f"post/{slug}"

    base_sha, base_tree = _base_tree_sha(ops, default_branch)
    entries: list[dict[str, Any]] = [
        {"path": published["post_path"], "mode": "100644", "type": "blob", "sha": None}
    ]
    for image in published.get("images", []):
        entries.append({"path": image["path"], "mode": "100644", "type": "blob", "sha": None})

    tree_sha = ops.create_tree(base_tree, entries)
    commit_sha = ops.create_commit(f"chronicle: unpublish {slug}", tree_sha, [base_sha])
    _reset_branch(ops, default_branch, branch, commit_sha)

    watch = _open_or_update_pr(
        store, ops, default_branch, branch, draft, "unpublish", run.id, None, None, [], None
    )

    store.record_publish_result(
        draft.id,
        PUBLISHER_ACTOR,
        kind="unpublish",
        branch=branch,
        pr_number=watch.pr_number,
        pr_url=watch.pr_url,
        commit_sha=commit_sha,
        post_path=published["post_path"],
        url=published["url"],
        date=str(published["date"]),
        # Keep the recorded images and blob sha while the unpublish PR is
        # open: if it is closed without merging and Delete/Unpublish is
        # retried later, the retry still knows every file on main to remove.
        images=list(published.get("images", [])),
        post_blob_sha=str(published.get("post_blob_sha") or ""),
    )
    return {
        "branch": branch,
        "pr_number": watch.pr_number,
        "pr_url": watch.pr_url,
        "commit_sha": commit_sha,
    }


def _delete(
    store: Store, ops: GitHubRepoOps, default_branch: str, draft: Draft, run: Run
) -> dict[str, Any]:
    """Close an open publish/republish PR and delete its branch for a pending
    delete. If the post is also live on main, open the unpublish PR next."""
    if not draft.delete_pending:
        raise PublishFailed("delete_cancelled", f"draft {draft.id} no longer has a delete pending")
    watch = store.get_watch(draft.id)
    closed_pr: int | None = None
    closed_branch: str | None = None
    if watch is None:
        if draft.status == "published":
            raise PublishFailed(
                "pr_already_merged",
                f"publish PR for draft {draft.id} already merged",
            )
    elif watch.kind == "publish":
        pr = ops.get_pull(watch.pr_number)
        if pr.get("merged"):
            raise PublishFailed(
                "pr_already_merged",
                f"publish PR #{watch.pr_number} already merged",
            )
        if pr.get("state") == "open":
            ops.close_pull(watch.pr_number)
        ops.delete_ref(f"heads/{watch.branch}")
        store.clear_watch(draft.id, PUBLISHER_ACTOR, f"PR #{watch.pr_number} closed for delete")
        closed_pr = watch.pr_number
        closed_branch = watch.branch
    elif watch.kind == "unpublish":
        return {
            "pr_number": watch.pr_number,
            "pr_url": watch.pr_url,
            "unpublish_pr_opened": True,
        }

    # If the post is live on main (a revised post whose republish PR was just
    # closed), unpublish the live post next.
    if store.is_live_on_main(draft):
        unpublish_result = _unpublish(store, ops, default_branch, draft, run)
        return {
            **unpublish_result,
            "closed_pr_number": closed_pr,
            "unpublish_pr_opened": True,
        }
    return {
        "closed_pr_number": closed_pr,
        "branch": closed_branch,
        "unpublish_pr_opened": False,
    }


def recover_stuck_runs(store: Store) -> int:
    """Put back on the queue any publish/unpublish/delete run a crashed api
    left mid-flight.

    No lease directory the way the builder has one (ADR 013): the
    publisher is the only writer of `publish`/`unpublish`/`delete` claim
    state, since this round assumes a single api replica, so "was anyone
    building this when the process died" reduces to "is it still marked
    `building`" with no second signal to cross-check.
    """
    recovered = 0
    for kind in PUBLISHER_RUN_KINDS:
        for run in store.runs_in_flight(kind):
            store.requeue_run(run.id, PUBLISHER_ACTOR, "publisher restarted mid-run")
            recovered += 1
    return recovered


def claim_next(store: Store) -> Run | None:
    for entry in store.queued_entries():
        if entry.get("kind") not in PUBLISHER_RUN_KINDS:
            continue
        run = store.get_run(str(entry["run_id"]))
        if run.status == "queued":
            return run
    return None


def run_one(store: Store, target: RepoTarget, run: Run) -> Run:
    draft = store.get_draft(run.draft_id)
    run = store.start_run(
        run.id,
        PUBLISHER_ACTOR,
        hugo_version="",
        toolchain_drift=False,
        built_version=draft.version_no,
    )
    try:
        if run.kind == "publish":
            result = _publish(store, target.ops, target.default_branch, draft, run)
        elif run.kind == "unpublish":
            result = _unpublish(store, target.ops, target.default_branch, draft, run)
        elif run.kind == "delete":
            result = _delete(store, target.ops, target.default_branch, draft, run)
        else:  # pragma: no cover - claim_next never hands back another kind
            raise PublishFailed("unknown_run_kind", run.kind)
    except httpx.HTTPError as exc:
        log.warning("run %s: GitHub unreachable: %s", run.id, exc)
        return store.finish_run(
            run.id,
            PUBLISHER_ACTOR,
            succeeded=False,
            result={"error_class": "github_unreachable", "message": "could not reach GitHub"},
        )[0]
    except GitHubApiError as exc:
        log.warning("run %s: GitHub call failed: %s", run.id, exc.error_class)
        return store.finish_run(
            run.id, PUBLISHER_ACTOR, succeeded=False, result={"error_class": exc.error_class}
        )[0]
    except (PublishFailed, convert.ConversionError) as exc:
        error_class = exc.error_class if isinstance(exc, PublishFailed) else "conversion_failed"
        log.warning("run %s: %s: %s", run.id, error_class, exc)
        fail_result: dict[str, Any] = {"error_class": error_class}
        if error_class == "pr_already_merged":
            fail_result["message"] = (
                "the publish pull request already merged; click Delete again to unpublish"
            )
        return store.finish_run(run.id, PUBLISHER_ACTOR, succeeded=False, result=fail_result)[0]
    return store.finish_run(run.id, PUBLISHER_ACTOR, succeeded=True, result=result)[0]


def tick(store: Store, admin: AdminServices) -> bool:
    """One claimed run, built and recorded; False when the queue is empty
    or nothing is configured to publish against yet."""
    run = claim_next(store)
    if run is None:
        return False
    target = build_repo_target(admin)
    if target is None:
        log.info("run %s: no GitHub App or test-token repo configured yet, leaving queued", run.id)
        return False
    run_one(store, target, run)
    return True


def expire_unclaimed_runs(
    store: Store, timeout_seconds: float, now: datetime | None = None
) -> list[Run]:
    """Fail every publish or unpublish run that has sat `queued` past the timeout.

    A run nobody claims (no GitHub App or test-token repo configured, or a
    publisher that is not draining) would otherwise hold `Store.active_publish_run`
    open forever and freeze its draft (issue 44). It fails through the ordinary
    `finish_run` path, so a publish returns to `in_review` and an unpublish
    leaves the draft `published`, each with a feedback entry carrying the
    reason. Only `queued` runs are touched: a `building` one belongs to
    `recover_stuck_runs`.

    The waiting window is measured from `run.requeued_at` when a crashed
    builder or publisher put the run back on the queue, and from
    `run.created_at` otherwise (ADR 020 amendment): `created_at` stays a
    record of when the run was first created, but a run whose window would
    otherwise already be spent the moment it is requeued must get a fresh
    one to be claimed in, not fail on the very next sweep.
    """
    current = now or datetime.now().astimezone()
    cutoff = current - timedelta(seconds=timeout_seconds)
    expired: list[Run] = []
    for entry in store.queued_entries():
        if entry.get("kind") not in PUBLISHER_RUN_KINDS:
            continue
        run = store.get_run(str(entry["run_id"]))
        waiting_since = run.requeued_at or run.created_at
        if run.status != "queued" or datetime.fromisoformat(waiting_since) > cutoff:
            continue
        log.warning("run %s: still queued after %.0f seconds, failing it", run.id, timeout_seconds)
        # `message` is rendered verbatim on the run page (see `Run.result`'s
        # docstring in chronicle/api/models.py): it must stay this fixed,
        # operator-facing sentence, never exception text. A future failure
        # path that wants to explain itself puts the exception in the log and
        # a name in `error_class`; it does not put `str(exc)` here.
        finished, _ = store.finish_run(
            run.id,
            PUBLISHER_ACTOR,
            succeeded=False,
            result={
                "error_class": "publish_queue_timeout",
                "message": (
                    f"the {run.kind} run was not picked up within {timeout_seconds:.0f} seconds"
                    " (no GitHub target is configured, or the publisher is not running)"
                ),
            },
        )
        expired.append(finished)
    return expired


def _check_missing_image_refs(draft: Draft) -> None:
    """Raise ``PublishFailed`` when the body references an image that is not
    attached to the draft.

    Scans ``/images/<slug>/<file>`` references outside code spans; a file
    not found in ``draft.images`` means the publish would ship a 404.
    """
    _check_missing_image_refs_for_body(draft.body, draft)


def _check_missing_image_refs_for_body(body: str, draft: Draft) -> None:
    """Version of the missing-image check that operates on a specific body
    string rather than ``draft.body`` (issue 86 review, P2)."""
    from .lint import _FINAL_IMAGE_REF_RE, _scan_outside_code

    attached = {item.filename for item in draft.images}

    # image_dir (the pinned slug) rather than draft.slug: a custom-URL post
    # can have a slug that differs from the directory under static/images/
    # (issue 86 review, P1).
    ref_slug = draft.image_dir or draft.slug

    class _Finder:
        def __init__(self) -> None:
            self.missing: list[str] = []

        def __call__(self, seg: str) -> list[str]:
            for m in _FINAL_IMAGE_REF_RE.finditer(seg):
                ref_slug_match, full_capture = m.group(1), m.group(2)
                if ref_slug_match != ref_slug:
                    continue
                # Extract only the URL target, not trailing prose
                # (e.g. "/images/post/photo.png shown above" -> "photo.png").
                filename = re.split(r"\s|\.|\n", full_capture, maxsplit=1)[0]
                # Case-sensitive: conversion uploads the file with its original
                # casing, so only an exact match counts (issue 86 review, P2).
                if filename not in attached:
                    self.missing.append(m.group(0))
            return []

    finder = _Finder()
    _scan_outside_code(body, finder)
    if finder.missing:
        raise PublishFailed(
            "missing_image",
            f"body references {finder.missing[0]!r} which has no attached image",
        )


def write_heartbeat(store: Store) -> None:
    path = store.data_dir.joinpath(*HEARTBEAT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_loop_at": now_stamp(),
        "queue_depth": sum(
            1 for e in store.queued_entries() if e.get("kind") in PUBLISHER_RUN_KINDS
        ),
    }
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


def run_loop(
    store: Store,
    admin: AdminServices,
    poll_seconds: float,
    stop_event: threading.Event,
    queue_timeout_seconds: float = DEFAULT_PUBLISH_QUEUE_TIMEOUT_SECONDS,
) -> None:
    while not stop_event.is_set():
        try:
            write_heartbeat(store)
            claimed = tick(store, admin)
        except Exception:  # noqa: BLE001 - a bad tick must not kill the publisher thread
            log.exception("publisher tick failed")
            claimed = False
        # After the tick, and outside it: `tick` returns early when nothing is
        # configured to publish against, which is exactly when a run goes
        # unclaimed. A run the tick just took is no longer `queued`.
        try:
            expire_unclaimed_runs(store, queue_timeout_seconds)
        except Exception:  # noqa: BLE001 - a bad sweep must not kill the publisher thread
            log.exception("publisher queue-timeout sweep failed")
        if not claimed:
            stop_event.wait(poll_seconds)
