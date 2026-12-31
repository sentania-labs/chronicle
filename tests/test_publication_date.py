"""Issue 98, ADR 028: routing is pinned with the slug, `date` is when the post
was published unless somebody set one."""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path

import pytest
import yaml

from chronicle.api import convert, publisher, watcher
from chronicle.api.models import Run
from chronicle.api.store import Store
from tests.conftest import requires_hugo
from tests.fakes import FakeRepoOps

PINNED = "2025-11-30T10:00:00-06:00"
# 05:30 UTC on New Year's Day is still December 31 in Chicago.
PUBLISH_RUN_AT = "2026-01-01T05:30:00+00:00"
PUBLISHED = "2025-12-31T23:30:00-06:00"
POST_PATH = "content/posts/2025-11-30-my-post.md"
URL = "/2025/11/my-post/"
EXPLICIT = "2024-03-03T09:00:00-06:00"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(convert, "stamp_publish_date", lambda: PINNED)
    monkeypatch.setattr(watcher, "refresh_from_target", lambda *a, **k: None)


def _target() -> tuple[publisher.RepoTarget, FakeRepoOps]:
    ops = FakeRepoOps(default_branch="main")
    target = publisher.RepoTarget(
        ops=ops, owner="o", repo="r", default_branch="main", token_provider=lambda: "tok"
    )
    return target, ops


def _previewed(store: Store, **frontmatter: str) -> str:
    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "My Post", **frontmatter}, "Body.\n")
    store.act_on_draft(draft.id, "preview", "scott", True)
    return draft.id


def _approve(store: Store, draft_id: str, run_at: str = PUBLISH_RUN_AT) -> Run:
    store.act_on_draft(draft_id, "submit", "scott", True)
    _, run = store.act_on_draft(draft_id, "approve", "scott", True)
    assert run is not None
    run.created_at = run_at
    store._write_json(store._run_path(run.id), run.model_dump(mode="json"))
    return run


def _committed(ops: FakeRepoOps) -> dict:
    texts = [base64.b64decode(blob).decode("utf-8") for blob in ops.blobs.values()]
    return yaml.safe_load(texts[-1].split("---\n")[1])


def _publish(
    store: Store, target: publisher.RepoTarget, draft_id: str, run_at: str = PUBLISH_RUN_AT
) -> dict:
    run = publisher.run_one(store, target, _approve(store, draft_id, run_at))
    assert run.status == "succeeded", run.result
    published = store.get_draft(draft_id).published
    assert published is not None
    return published


def _merge(store: Store, target: publisher.RepoTarget, ops: FakeRepoOps, draft_id: str) -> None:
    watch = store.get_watch(draft_id)
    assert watch is not None
    ops.merge(watch.pr_number)
    assert watcher.check_one(store, target, watch) == "merged"


def _revise(store: Store, draft_id: str, **extra: str) -> None:
    draft = store.get_draft(draft_id)
    frontmatter = {**draft.frontmatter, **extra}
    store.save_draft(draft_id, "scott", draft.version_no, frontmatter, "Revised.\n")


def test_undated_post_is_dated_at_publication_and_routed_at_its_pin(store: Store) -> None:
    draft_id = _previewed(store)
    target, ops = _target()

    published = _publish(store, target, draft_id)

    assert _committed(ops)["date"] == PUBLISHED
    assert _committed(ops)["url"] == URL
    assert "lastmod" not in _committed(ops)
    assert (published["date"], published["post_path"], published["url"]) == (
        PUBLISHED,
        POST_PATH,
        URL,
    )
    assert "date" not in store.get_draft(draft_id).frontmatter


def test_explicit_date_is_published_as_set(store: Store) -> None:
    draft_id = _previewed(store, date=EXPLICIT)
    target, ops = _target()

    published = _publish(store, target, draft_id)

    assert _committed(ops)["date"] == EXPLICIT
    assert published["url"] == "/2024/03/my-post/"


def test_a_date_set_after_the_pin_does_not_move_the_url(store: Store) -> None:
    draft_id = _previewed(store)
    _revise(store, draft_id, date=EXPLICIT)
    target, ops = _target()

    published = _publish(store, target, draft_id)

    assert _committed(ops)["date"] == EXPLICIT
    assert (published["post_path"], published["url"]) == (POST_PATH, URL)


def test_a_requeued_run_commits_the_same_date(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id = _previewed(store)
    target, ops = _target()
    run = _approve(store, draft_id)

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("publisher died")

    with monkeypatch.context() as patched:
        patched.setattr(store, "record_publish_result", crash)
        with pytest.raises(RuntimeError):
            publisher.run_one(store, target, run)
    assert publisher.recover_stuck_runs(store) == 1

    publisher.run_one(store, target, store.get_run(run.id))

    assert store.get_run(run.id).status == "succeeded"
    assert _committed(ops)["date"] == PUBLISHED
    assert "lastmod" not in _committed(ops)


def test_an_unmerged_attempt_leaves_no_date_behind(store: Store) -> None:
    draft_id = _previewed(store)
    target, ops = _target()
    _publish(store, target, draft_id)
    watch = store.get_watch(draft_id)
    assert watch is not None
    ops.close_unmerged(watch.pr_number)
    watcher.check_one(store, target, watch)

    _, run = store.act_on_draft(draft_id, "approve", "scott", True)
    assert run is not None
    run.created_at = "2026-02-10T12:00:00-06:00"
    store._write_json(store._run_path(run.id), run.model_dump(mode="json"))
    publisher.run_one(store, target, run)

    assert _committed(ops)["date"] == "2026-02-10T12:00:00-06:00"
    assert _committed(ops)["url"] == URL
    assert "lastmod" not in _committed(ops)


def test_republish_and_republish_after_unpublish_keep_first_publication(store: Store) -> None:
    draft_id = _previewed(store)
    target, ops = _target()
    _publish(store, target, draft_id)
    _merge(store, target, ops, draft_id)

    _revise(store, draft_id)
    published = _publish(store, target, draft_id, "2026-03-01T12:00:00-06:00")
    assert _committed(ops)["date"] == PUBLISHED
    assert _committed(ops)["lastmod"] == "2026-03-01T12:00:00-06:00"
    assert published["post_path"] == POST_PATH
    _merge(store, target, ops, draft_id)

    _, run = store.act_on_draft(draft_id, "unpublish", "scott", True)
    assert run is not None
    publisher.run_one(store, target, run)
    _merge(store, target, ops, draft_id)
    assert store.get_draft(draft_id).live_published is None

    store.act_on_draft(draft_id, "restore", "scott", True)
    _revise(store, draft_id)
    published = _publish(store, target, draft_id, "2026-04-01T12:00:00-05:00")
    assert _committed(ops)["date"] == PUBLISHED
    assert published["post_path"] == POST_PATH


def _make_legacy(store: Store, draft_id: str) -> None:
    """A record pinned before ADR 028: the stamp sits in `date`, no `route_date`."""
    draft = store.get_draft(draft_id)
    draft.frontmatter = {**draft.frontmatter, "date": PINNED}
    draft.route_date = None
    store._write_json(store._draft_path(draft_id), draft.model_dump(mode="json"))


def test_a_legacy_pending_draft_keeps_its_stored_date(store: Store) -> None:
    draft_id = _previewed(store)
    _make_legacy(store, draft_id)
    target, ops = _target()

    published = _publish(store, target, draft_id)

    assert _committed(ops)["date"] == PINNED
    assert published["post_path"] == POST_PATH


def test_clearing_a_legacy_drafts_date_opts_in_without_moving_the_url(store: Store) -> None:
    draft_id = _previewed(store)
    _make_legacy(store, draft_id)
    _revise(store, draft_id, date="")
    target, ops = _target()

    published = _publish(store, target, draft_id)

    assert _committed(ops)["date"] == PUBLISHED
    assert (published["post_path"], published["url"]) == (POST_PATH, URL)


def _make_undated_legacy(store: Store, draft_id: str) -> None:
    """A slug pinned with neither a `route_date` nor a `date`."""
    draft = store.get_draft(draft_id)
    draft.route_date = None
    store._write_json(store._draft_path(draft_id), draft.model_dump(mode="json"))


@pytest.mark.parametrize("action", ["preview", "approve"])
def test_a_legacy_slug_gets_its_routing_date_before_preview_or_approval(
    store: Store, action: str
) -> None:
    draft_id = _previewed(store)
    _make_undated_legacy(store, draft_id)
    if action == "preview":
        store.act_on_draft(draft_id, "preview", "scott", True)
        assert store.get_draft(draft_id).route_date == PINNED
    target, ops = _target()

    published = _publish(store, target, draft_id)

    assert store.get_draft(draft_id).route_date == PINNED
    assert (published["post_path"], published["url"]) == (POST_PATH, URL)
    assert _committed(ops)["date"] == PUBLISHED


def test_a_body_edit_on_main_leaves_the_date_unset(store: Store) -> None:
    draft_id = _previewed(store)
    target, ops = _target()
    _publish(store, target, draft_id)
    _merge(store, target, ops, draft_id)
    on_main = _committed(ops)

    store.record_github_version(draft_id, on_main, "Edited on main.\n", "drift")

    draft = store.get_draft(draft_id)
    assert "date" not in draft.frontmatter
    assert "date" not in store.get_version(draft_id, draft.version_no).frontmatter


def test_a_date_edited_on_main_is_editorial(store: Store) -> None:
    draft_id = _previewed(store)
    target, ops = _target()
    _publish(store, target, draft_id)
    _merge(store, target, ops, draft_id)

    store.record_github_version(draft_id, {**_committed(ops), "date": EXPLICIT}, "B.\n", "drift")

    draft = store.get_draft(draft_id)
    assert draft.frontmatter["date"] == EXPLICIT
    assert draft.first_published_date == PUBLISHED


def test_omitting_date_keeps_it_on_an_unpinned_draft(store: Store) -> None:
    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "T", "date": EXPLICIT}, "a")

    kept = store.save_draft(draft.id, "scott", 1, {"title": "T"}, "b")
    assert kept.frontmatter["date"] == EXPLICIT
    cleared = store.save_draft(draft.id, "scott", 2, {"title": "T", "date": ""}, "c")
    assert "date" not in cleared.frontmatter


@pytest.mark.parametrize("path", ["merge", "reconcile"])
def test_the_previous_live_date_is_captured_before_it_is_replaced(store: Store, path: str) -> None:
    draft_id = _previewed(store)
    target, ops = _target()
    _publish(store, target, draft_id)
    _merge(store, target, ops, draft_id)
    draft = store.get_draft(draft_id)
    draft.first_published_date = None
    store._write_json(store._draft_path(draft_id), draft.model_dump(mode="json"))

    if path == "merge":
        _revise(store, draft_id, date=EXPLICIT)
        _publish(store, target, draft_id, "2026-03-01T12:00:00-06:00")
        draft = store.get_draft(draft_id)
        draft.first_published_date = None
        store._write_json(store._draft_path(draft_id), draft.model_dump(mode="json"))
        _merge(store, target, ops, draft_id)
    else:
        store.record_github_version(draft_id, {**_committed(ops), "date": EXPLICIT}, "B.\n", "d")

    assert store.get_draft(draft_id).first_published_date == PUBLISHED


def _legacy_unpublished(store: Store, target: publisher.RepoTarget, ops: FakeRepoOps) -> str:
    """Published then unpublished, on a record with neither new date field."""
    draft_id = _previewed(store)
    _publish(store, target, draft_id)
    _merge(store, target, ops, draft_id)
    _, run = store.act_on_draft(draft_id, "unpublish", "scott", True)
    assert run is not None
    publisher.run_one(store, target, run)
    _merge(store, target, ops, draft_id)
    draft = store.get_draft(draft_id)
    draft.first_published_date = None
    draft.live_published = None
    store._write_json(store._draft_path(draft_id), draft.model_dump(mode="json"))
    return draft_id


def test_a_legacy_merged_unpublish_recovers_the_publication_date(store: Store) -> None:
    target, ops = _target()
    draft_id = _legacy_unpublished(store, target, ops)

    store.act_on_draft(draft_id, "restore", "scott", True)
    _revise(store, draft_id)
    _publish(store, target, draft_id, "2026-04-01T12:00:00-05:00")

    assert _committed(ops)["date"] == PUBLISHED
    assert _committed(ops)["lastmod"] == "2026-04-01T12:00:00-05:00"


def test_an_unmerged_record_is_not_evidence_of_publication(store: Store) -> None:
    target, ops = _target()
    draft_id = _previewed(store)
    _publish(store, target, draft_id)
    assert store.prior_publication_date(store.get_draft(draft_id)) is None

    draft = store.get_draft(draft_id)
    assert draft.published is not None
    draft.published = {**draft.published, "kind": "unpublish"}
    assert store.prior_publication_date(draft) is None


def test_a_requeued_republish_writes_an_identical_file(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id = _previewed(store)
    target, ops = _target()
    _publish(store, target, draft_id)
    _merge(store, target, ops, draft_id)
    _revise(store, draft_id)
    run = _approve(store, draft_id, "2026-03-01T12:00:00-06:00")

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("publisher died")

    with monkeypatch.context() as patched:
        patched.setattr(store, "finish_run", crash)
        with pytest.raises(RuntimeError):
            publisher.run_one(store, target, run)
    first = list(ops.blobs.values())[-1]
    assert publisher.recover_stuck_runs(store) == 1
    publisher.run_one(store, target, store.get_run(run.id))

    assert store.get_run(run.id).status == "succeeded"
    assert list(ops.blobs.values())[-1] == first
    assert _committed(ops)["lastmod"] == "2026-03-01T12:00:00-06:00"


@requires_hugo
def test_hugo_html_metadata_feed_and_route_carry_the_publication_date(
    store: Store, tmp_path: Path
) -> None:
    draft_id = _previewed(store)
    target, ops = _target()
    published = _publish(store, target, draft_id)

    site = tmp_path / "site"
    post = site / published["post_path"]
    layouts = site / "layouts" / "_default"
    post.parent.mkdir(parents=True)
    layouts.mkdir(parents=True)
    (site / "hugo.toml").write_text(
        'baseURL = "https://example.test/"\ntitle = "Fixture"\n', encoding="utf-8"
    )
    stamp = '{{ .Date.Format "2006-01-02T15:04:05-07:00" }}'
    (layouts / "single.html").write_text(
        f'<html><head><meta property="article:published_time" content="{stamp}">'
        f'<script type="application/ld+json">{{"datePublished": {{{{ .Date }}}}}}</script>'
        f"</head><body><time>{stamp}</time></body></html>",
        encoding="utf-8",
    )
    (layouts / "list.html").write_text("list", encoding="utf-8")
    text = base64.b64decode(list(ops.blobs.values())[-1]).decode("utf-8")
    post.write_text(text, encoding="utf-8")

    subprocess.run(["hugo", "--source", str(site)], check=True, capture_output=True)

    html = (site / "public" / "2025" / "11" / "my-post" / "index.html").read_text("utf-8")
    assert html.count("2025-12-31") >= 3
    assert "2025-11-30" not in html
    feed = (site / "public" / "index.xml").read_text("utf-8")
    assert "Wed, 31 Dec 2025 23:30:00 -0600" in feed
    assert f"https://example.test{URL}" in feed
