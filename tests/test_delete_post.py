"""Delete and restore lifecycle for posts (issue #96).

Covers every branch of Delete: non-live statuses, built previews and async
builder teardown (including the restore-and-rebuild race and teardown failure
on /admin), open publish PRs (close + branch delete, GitHub unreachable, and
already-merged PR), live posts (published and revised non-published statuses,
ordinary unpublish PR already open, closed/failed unpublish PR recovery),
frozen state enforcement while `delete_pending` or `deleted`, reconciliation
quietness, board/API filtering, confirmation prompts, and restore-to-republish
keeping the original slug and URL.
"""

from __future__ import annotations

import http.server
import stat
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from chronicle.api import gitrepo, publisher, reconcile, watcher
from chronicle.api.admin_deps import AdminServices
from chronicle.api.deps import Services
from chronicle.api.errors import ApiError
from chronicle.api.models import Post
from chronicle.api.store import Store
from chronicle.builder import runner as builder_runner
from chronicle.builder.leases import LeaseDirectory
from chronicle.builder.settings import BuilderSettings
from chronicle.preview.main import make_handler
from tests.conftest import auth, png_bytes
from tests.fakes import FakeRepoOps
from tests.test_builder import FAKE_HUGO
from tests.test_ui import make_draft


def _target(
    default_branch: str = "main", *, strict_tree: bool = False
) -> tuple[publisher.RepoTarget, FakeRepoOps]:
    ops = FakeRepoOps(default_branch=default_branch, strict_tree=strict_tree)
    target = publisher.RepoTarget(
        ops=ops, owner="o", repo="r", default_branch=default_branch, token_provider=lambda: "tok"
    )
    return target, ops


def _builder_settings(data_dir: Path, tmp_path: Path) -> BuilderSettings:
    script = tmp_path / "fake-hugo"
    script.write_text(FAKE_HUGO, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    (data_dir / "site").mkdir(parents=True, exist_ok=True)
    (data_dir / "site" / "config.yaml").write_text("baseURL: /\n", encoding="utf-8")
    return BuilderSettings(
        data_dir=data_dir,
        external_url="http://localhost:8080",
        builder_id="test-builder",
        poll_seconds=0.01,
        lease_seconds=60,
        work_dir=data_dir / "builder-work",
        hugo_bin=str(script),
        build_timeout_seconds=10,
        once=True,
    )


def _publish_and_merge(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    *,
    title: str = "Live Post",
    url: str | None = None,
    with_image: bool = False,
) -> tuple[str, publisher.RepoTarget, FakeRepoOps]:
    monkeypatch.setattr(watcher, "refresh_from_target", lambda *a, **k: None)
    draft, _ = store.create_draft("scott")
    fm: dict[str, Any] = {"title": title, "date": "2026-08-15"}
    if url:
        fm["url"] = url
    body = "Live body.\n"
    if with_image:
        img, _ = store.put_image(png_bytes(), "hero.png")
        store.attach_image(draft.id, img.image_id, "inline", "scott")
        body = "![hero](hero.png)\n\nLive body.\n"
    store.save_draft(draft.id, "scott", 0, fm, body)
    store.act_on_draft(draft.id, "submit", "scott", True)
    draft, run = store.act_on_draft(draft.id, "approve", "scott", True)
    assert run is not None
    target, ops = _target()
    publisher.run_one(store, target, run)
    watch = store.get_watch(draft.id)
    assert watch is not None
    ops.merge(watch.pr_number)
    watcher.check_one(store, target, watch)
    published = store.get_draft(draft.id)
    assert published.status == "published"
    assert published.slug is not None
    assert published.published is not None
    store.apply_digest(
        "test",
        [
            Post(
                slug=published.slug,
                path=published.published["post_path"],
                title=title,
                date="2026-08-15",
                sha=published.published["post_blob_sha"],
            )
        ],
    )
    return draft.id, target, ops


# --- Non-live delete, permissions, preservation, submission untouched -------


@pytest.mark.parametrize(
    "status",
    ["drafting", "in_review", "revision_requested", "rejected", "unpublished", "approved"],
)
def test_non_live_statuses_move_straight_to_deleted_and_preserve_data(
    store: Store, status: str
) -> None:
    sub = store.create_submission("agent", "a pitch", [], [])
    store.act_on_submission(sub.id, "claim", "scott")
    draft, _ = store.create_draft("scott", from_submission=sub.id)
    img, _ = store.put_image(png_bytes(), "pic.png")
    store.attach_image(draft.id, img.image_id, "inline", "scott")
    store.save_draft(
        draft.id,
        "scott",
        0,
        {"title": f"Post {status}", "tags": ["lab"]},
        "Keep this body.\n",
    )
    # Move to the target status cleanly (no open PR, not live on main).
    if status == "in_review":
        store.act_on_draft(draft.id, "submit", "scott", True)
    elif status == "revision_requested":
        store.act_on_draft(draft.id, "submit", "scott", True)
        store.act_on_draft(draft.id, "request_revision", "scott", True, feedback="please tighten")
    elif status == "rejected":
        store.act_on_draft(draft.id, "submit", "scott", True)
        store.act_on_draft(draft.id, "reject", "scott", True, feedback="not this one")
    elif status == "unpublished":
        loaded = store.get_draft(draft.id)
        loaded.status = "unpublished"
        loaded.slug = f"post-{status}"
        store._write_json(store._draft_path(draft.id), loaded.model_dump(mode="json"))
        store.index.upsert_draft(loaded)
    elif status == "approved":
        loaded = store.get_draft(draft.id)
        loaded.status = "approved"
        loaded.slug = f"post-{status}"
        store._write_json(store._draft_path(draft.id), loaded.model_dump(mode="json"))
        store.index.upsert_draft(loaded)

    before_versions = store.list_versions(draft.id)
    before_feedback = store.list_feedback(draft.id)

    deleted, run = store.act_on_draft(draft.id, "delete", "editor", actor_is_ui=True)
    assert deleted.status == "deleted"
    assert deleted.delete_pending is False
    assert run is None
    assert deleted.body == "Keep this body.\n"
    assert deleted.frontmatter["tags"] == ["lab"]
    assert [i.image_id for i in deleted.images] == [img.image_id]
    assert len(store.list_versions(draft.id)) == len(before_versions)
    assert len(store.list_feedback(draft.id)) == len(before_feedback)

    # Submission stays untouched.
    assert store.get_submission(sub.id).status == "drafted"
    assert store.get_submission(sub.id).draft_id == draft.id

    # Event recorded.
    events, _ = store.events_since(0)
    assert any(
        e.draft_id == draft.id
        and e.type == "draft.delete"
        and e.from_status == status
        and e.to_status == "deleted"
        for e in events
    )


def test_delete_and_restore_are_reserved_for_ui_token(
    client: TestClient, services: Services, agent_token: str, ui_token: str
) -> None:
    draft, _ = services.store.create_draft("agent")
    services.store.save_draft(draft.id, "agent", 0, {"title": "Reserved"}, "Body.\n")

    denied = client.post(f"/v1/drafts/{draft.id}/actions/delete", headers=auth(agent_token))
    assert denied.status_code == 403
    assert denied.json()["error"] == "action_reserved"
    assert denied.json()["action"] == "delete"

    allowed = client.post(f"/v1/drafts/{draft.id}/actions/delete", headers=auth(ui_token))
    assert allowed.status_code == 200
    assert allowed.json()["draft"]["status"] == "deleted"

    restore_denied = client.post(
        f"/v1/drafts/{draft.id}/actions/restore", headers=auth(agent_token)
    )
    assert restore_denied.status_code == 403
    assert restore_denied.json()["error"] == "action_reserved"
    assert restore_denied.json()["action"] == "restore"

    restore_ok = client.post(f"/v1/drafts/{draft.id}/actions/restore", headers=auth(ui_token))
    assert restore_ok.status_code == 200
    assert restore_ok.json()["draft"]["status"] == "drafting"
    events, _ = services.store.events_since(0)
    assert any(
        e.draft_id == draft.id
        and e.type == "draft.restore"
        and e.from_status == "deleted"
        and e.to_status == "drafting"
        for e in events
    )


# --- Frozen checks for deleted and delete_pending ---------------------------


def test_deleted_post_is_frozen_for_api_and_ui_until_restored(
    client: TestClient, services: Services, agent_token: str, ui_token: str
) -> None:
    draft, _ = services.store.create_draft("scott")
    img, _ = services.store.put_image(png_bytes(), "a.png")
    img2, _ = services.store.put_image(png_bytes((200, 10, 10)), "b.png")
    services.store.attach_image(draft.id, img.image_id, "inline", "scott")
    services.store.save_draft(draft.id, "scott", 0, {"title": "Freeze Me"}, "![a](a.png)\n")
    services.store.act_on_draft(draft.id, "delete", "editor", True)

    for token in (agent_token, ui_token):
        hdrs = auth(token)
        assert (
            client.put(
                f"/v1/drafts/{draft.id}",
                json={"base_version": 1, "frontmatter": {"title": "Freeze Me"}, "body": "x"},
                headers=hdrs,
            ).status_code
            == 409
        )
        assert (
            client.put(
                f"/v1/drafts/{draft.id}/images/{img2.image_id}",
                json={"role": "inline"},
                headers=hdrs,
            ).status_code
            == 409
        )
        assert (
            client.delete(
                f"/v1/drafts/{draft.id}/images/{img.image_id}",
                headers=hdrs,
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/v1/drafts/{draft.id}/images/{img.image_id}/rename",
                json={"filename": "renamed.png"},
                headers=hdrs,
            ).status_code
            == 409
        )
        assert (
            client.post(f"/v1/drafts/{draft.id}/actions/preview", headers=hdrs).status_code == 409
        )

    # UI routes also refuse with 409.
    assert (
        client.post(
            f"/content/drafts/{draft.id}/save",
            data={"base_version": "1", "title": "Freeze Me", "body": "edited"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/content/drafts/{draft.id}/images",
            files={"file": ("c.png", png_bytes((1, 2, 3)), "image/png")},
            data={"role": "inline"},
            headers={"Accept": "application/json"},
        ).status_code
        == 409
    )
    assert (
        client.post(f"/content/drafts/{draft.id}/images/{img.image_id}/detach").status_code == 409
    )
    assert (
        client.post(
            f"/content/drafts/{draft.id}/images/{img.image_id}/rename",
            data={"filename": "renamed.png"},
        ).status_code
        == 409
    )
    assert client.post(f"/content/drafts/{draft.id}/actions/preview").status_code == 409
    assert client.post(f"/content/drafts/{draft.id}/actions/delete").status_code == 409

    # Restore unlocks editing again.
    services.store.act_on_draft(draft.id, "restore", "editor", True)
    saved = client.put(
        f"/v1/drafts/{draft.id}",
        json={"base_version": 1, "frontmatter": {"title": "Freeze Me"}, "body": "unlocked\n"},
        headers=auth(agent_token),
    )
    assert saved.status_code == 200


def test_delete_pending_refuses_saves_images_and_all_actions(
    client: TestClient,
    services: Services,
    agent_token: str,
    ui_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft_id, target, ops = _publish_and_merge(services.store, monkeypatch, with_image=True)
    draft = services.store.get_draft(draft_id)
    img_id = draft.images[0].image_id
    extra_img, _ = services.store.put_image(png_bytes((5, 6, 7)), "extra.png")

    # Click delete -> unpublish run queued -> run opens unpublish PR
    # (now no run in flight, only delete_pending=True + watch).
    _, run = services.store.act_on_draft(draft_id, "delete", "editor", True)
    assert run is not None and run.kind == "unpublish"
    publisher.run_one(services.store, target, run)
    assert services.store.get_draft(draft_id).delete_pending is True
    assert services.store.get_draft(draft_id).status == "published"

    # API exposes delete_pending on draft and status endpoints.
    got = client.get(f"/v1/drafts/{draft_id}", headers=auth(agent_token)).json()
    assert got["delete_pending"] is True
    assert got["status"] == "published"
    st = client.get(f"/v1/drafts/{draft_id}/status", headers=auth(agent_token)).json()
    assert st["delete_pending"] is True

    # Saves and image mutations refused with 409.
    assert (
        client.put(
            f"/v1/drafts/{draft_id}",
            json={"base_version": draft.version_no, "frontmatter": draft.frontmatter, "body": "x"},
            headers=auth(agent_token),
        ).status_code
        == 409
    )
    assert (
        client.put(
            f"/v1/drafts/{draft_id}/images/{extra_img.image_id}",
            json={"role": "inline"},
            headers=auth(agent_token),
        ).status_code
        == 409
    )
    assert (
        client.delete(
            f"/v1/drafts/{draft_id}/images/{img_id}",
            headers=auth(agent_token),
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/v1/drafts/{draft_id}/images/{img_id}/rename",
            json={"filename": "other.png"},
            headers=auth(agent_token),
        ).status_code
        == 409
    )

    # All draft actions refused with 409 (using ui_token so reserved actions pass 403).
    for action in (
        "delete",
        "preview",
        "submit",
        "approve",
        "unpublish",
        "reject",
        "request_revision",
    ):
        resp = client.post(
            f"/v1/drafts/{draft_id}/actions/{action}",
            json={"feedback": "text"},
            headers=auth(ui_token),
        )
        assert resp.status_code == 409, (action, resp.status_code, resp.text)

    # UI shows "Delete pending" on board card and editor, and refuses saves/actions.
    board = client.get("/content/drafts?status=published").text
    assert "Delete pending" in board
    editor = client.get(f"/content/drafts/{draft_id}").text
    assert "Delete pending" in editor
    assert f"/content/drafts/{draft_id}/actions/delete" not in editor
    assert (
        client.post(
            f"/content/drafts/{draft_id}/save",
            data={"base_version": str(draft.version_no), "title": "Live Post", "body": "edit"},
        ).status_code
        == 409
    )


# --- In-flight runs refuse delete; preview_teardown does NOT block restore --


def test_in_flight_runs_refuse_delete_with_409(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Preview run in flight.
    d1, _ = store.create_draft("scott")
    store.save_draft(d1.id, "scott", 0, {"title": "Previewing"}, "Body.\n")
    _, p_run = store.act_on_draft(d1.id, "preview", "scott", True)
    assert p_run is not None
    with pytest.raises(ApiError) as exc_p:
        store.act_on_draft(d1.id, "delete", "editor", True)
    assert exc_p.value.status_code == 409
    assert "preview" in exc_p.value.message

    # Publish run in flight.
    d2, _ = store.create_draft("scott")
    store.save_draft(d2.id, "scott", 0, {"title": "Publishing"}, "Body.\n")
    store.act_on_draft(d2.id, "submit", "scott", True)
    _, pub_run = store.act_on_draft(d2.id, "approve", "scott", True)
    assert pub_run is not None
    with pytest.raises(ApiError) as exc_pub:
        store.act_on_draft(d2.id, "delete", "editor", True)
    assert exc_pub.value.status_code == 409
    assert "publish" in exc_pub.value.message

    # Unpublish run in flight.
    d3_id, _, _ = _publish_and_merge(store, monkeypatch, title="Unpublishing")
    _, unpub_run = store.act_on_draft(d3_id, "unpublish", "scott", True)
    assert unpub_run is not None
    with pytest.raises(ApiError) as exc_unpub:
        store.act_on_draft(d3_id, "delete", "editor", True)
    assert exc_unpub.value.status_code == 409
    assert "unpublish" in exc_unpub.value.message


# --- Filtering and board delete ---------------------------------------------


def test_default_listings_omit_deleted_and_deleted_filter_shows_them(
    client: TestClient, services: Services, agent_token: str
) -> None:
    keep_id = make_draft(services, "drafting", title="Keep Me")
    pub_id = make_draft(services, "published", title="Live One", with_publish=True)
    del_id = make_draft(services, "drafting", title="Trash Me")

    # Delete from board card (with next=/content/drafts).
    resp = client.post(
        f"/content/drafts/{del_id}/actions/delete",
        data={"next": "/content/drafts"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/content/drafts"

    # Default board omits deleted from both In flight and Published archive.
    board = client.get("/content/drafts").text
    assert "Keep Me" in board
    assert "Live One" in board
    assert "Trash Me" not in board

    # Deleted filter finds it and offers Restore.
    deleted_board = client.get("/content/drafts?status=deleted").text
    assert "Trash Me" in deleted_board
    assert "Keep Me" not in deleted_board
    assert f"/content/drafts/{del_id}/actions/restore" in deleted_board

    # API default listing omits deleted; ?status=deleted lists it.
    api_all = client.get("/v1/drafts", headers=auth(agent_token)).json()["drafts"]
    assert {d["id"] for d in api_all} == {keep_id, pub_id}
    api_del = client.get("/v1/drafts?status=deleted", headers=auth(agent_token)).json()["drafts"]
    assert [d["id"] for d in api_del] == [del_id]


# --- Preview teardown, preview server 404, restore race, failure on /admin --


def _fetch_preview(port: int, path: str) -> int:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def test_delete_with_preview_tears_down_via_builder_and_clears_preview_surfaces(
    client: TestClient, services: Services, agent_token: str, tmp_path: Path
) -> None:
    store = services.store
    settings = _builder_settings(store.data_dir, tmp_path)
    leases = LeaseDirectory(settings.leases_dir, settings.lease_seconds)

    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "Previewed Post"}, "Hello.\n")
    _, preview_run = store.act_on_draft(draft.id, "preview", "scott", True)
    assert preview_run is not None
    assert builder_runner.tick(store, settings, leases) is True
    slug = store.get_draft(draft.id).slug
    assert slug is not None

    # Start real preview server against store.preview_dir.
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store.preview_dir))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert _fetch_preview(port, f"/preview/{slug}/") == 200
        assert (
            client.get(f"/v1/drafts/{draft.id}/status", headers=auth(agent_token)).json()[
                "has_current_preview"
            ]
            is True
        )
        assert slug in client.get("/content/previews").text

        # Delete queues preview_teardown and moves draft to deleted immediately.
        deleted, teardown_run = store.act_on_draft(draft.id, "delete", "editor", True)
        assert deleted.status == "deleted"
        assert teardown_run is not None and teardown_run.kind == "preview_teardown"
        # Publisher ignores preview_teardown.
        assert publisher.claim_next(store) is None

        # Builder runs teardown job.
        assert builder_runner.tick(store, settings, leases) is True
        finished = store.get_run(teardown_run.id)
        assert finished.status == "succeeded"
        assert _fetch_preview(port, f"/preview/{slug}/") == 404

        # Every preview surface stops reporting the torn-down preview.
        st = client.get(f"/v1/drafts/{draft.id}/status", headers=auth(agent_token)).json()
        assert st["preview_url"] is None
        assert st["post_url"] is None
        assert st["has_current_preview"] is False
        pv = client.get(f"/v1/drafts/{draft.id}/preview", headers=auth(agent_token)).json()
        assert pv["preview_url"] is None
        assert pv["post_url"] is None
        assert "Previewed Post" not in client.get("/content/previews").text

        # After Restore, editor requires rebuilding preview ("Preview first").
        store.act_on_draft(draft.id, "restore", "editor", True)
        editor_html = client.get(f"/content/drafts/{draft.id}").text
        assert "Preview first" in editor_html
        assert f"/content/drafts/{draft.id}/actions/approve" not in editor_html
    finally:
        server.shutdown()
        server.server_close()


def test_restore_and_rebuild_before_queued_teardown_keeps_new_preview_serving(
    services: Services, tmp_path: Path
) -> None:
    """Spec-check acceptance test: if Scott restores a post and builds a new
    preview before its queued teardown finishes, the teardown removes only
    the old build and the new preview still serves."""
    store = services.store
    settings = _builder_settings(store.data_dir, tmp_path)
    leases = LeaseDirectory(settings.leases_dir, settings.lease_seconds)

    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "Fast Restore"}, "v1.\n")
    _, old_preview = store.act_on_draft(draft.id, "preview", "scott", True)
    assert old_preview is not None
    assert builder_runner.tick(store, settings, leases) is True
    slug = store.get_draft(draft.id).slug
    assert slug is not None
    old_build_dir = builder_runner.output_path(store, old_preview.id)
    assert old_build_dir.exists()

    # Delete queues teardown T1 (not executed yet!).
    _, teardown_run = store.act_on_draft(draft.id, "delete", "editor", True)
    assert teardown_run is not None and teardown_run.kind == "preview_teardown"

    # Queued teardown must NOT block restore or save!
    store.act_on_draft(draft.id, "restore", "editor", True)
    store.save_draft(draft.id, "editor", 1, {"title": "Fast Restore"}, "v2.\n")
    _, new_preview = store.act_on_draft(draft.id, "preview", "editor", True)
    assert new_preview is not None

    # Build the new preview FIRST (simulating teardown landing after rebuild).
    lease_new = leases.claim(new_preview.id, settings.builder_id)
    assert lease_new is not None
    builder_runner.build_one(store, settings, new_preview, leases, lease_new)
    leases.release(new_preview.id, settings.builder_id)
    new_build_dir = builder_runner.output_path(store, new_preview.id)
    assert (store.preview_dir / slug).resolve() == new_build_dir.resolve()

    # Now the delayed teardown runs.
    lease_td = leases.claim(teardown_run.id, settings.builder_id)
    assert lease_td is not None
    builder_runner.teardown_one(store, settings, teardown_run, leases, lease_td)
    leases.release(teardown_run.id, settings.builder_id)

    assert store.get_run(teardown_run.id).status == "succeeded"
    assert not old_build_dir.exists()
    assert new_build_dir.exists()
    assert (store.preview_dir / slug).is_symlink()
    assert (store.preview_dir / slug).resolve() == new_build_dir.resolve()
    assert (store.preview_dir / slug / "index.html").exists()

    # New preview is still reported as current!
    latest = store.last_run(draft.id, kind="preview")
    assert latest is not None and latest.id == new_preview.id
    assert not (latest.result or {}).get("torn_down")
    assert store.resolve_run_post_url(latest, store.get_draft(draft.id)) is not None


def test_failed_preview_teardown_keeps_post_deleted_and_shows_on_admin_status(
    admin_client: TestClient,
    services: Services,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = services.store
    settings = _builder_settings(store.data_dir, tmp_path)
    leases = LeaseDirectory(settings.leases_dir, settings.lease_seconds)

    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "Stuck Preview"}, "Body.\n")
    _, preview_run = store.act_on_draft(draft.id, "preview", "scott", True)
    assert preview_run is not None
    assert builder_runner.tick(store, settings, leases) is True

    _, teardown_run = store.act_on_draft(draft.id, "delete", "editor", True)
    assert teardown_run is not None

    real_unlink = Path.unlink

    def _boom(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.is_relative_to(store.preview_dir):
            raise OSError("permission denied")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _boom)
    lease = leases.claim(teardown_run.id, settings.builder_id)
    assert lease is not None
    builder_runner.teardown_one(store, settings, teardown_run, leases, lease)
    monkeypatch.undo()
    leases.release(teardown_run.id, settings.builder_id)

    assert store.get_run(teardown_run.id).status == "failed"
    assert store.get_draft(draft.id).status == "deleted"

    status_json = admin_client.get("/admin/api/status").json()
    failures = status_json["preview_teardown_failures"]
    assert len(failures) == 1
    assert failures[0]["run_id"] == teardown_run.id
    assert failures[0]["error_class"] == "preview_teardown_failed"

    admin_html = admin_client.get("/admin").text
    assert "Preview teardown failures" in admin_html
    assert teardown_run.id in admin_html


# --- Approved with open publish PR (not live on main) -----------------------


def test_delete_approved_with_open_publish_pr_closes_pr_deletes_branch_and_deletes(
    store: Store, tmp_path: Path
) -> None:
    settings = _builder_settings(store.data_dir, tmp_path)
    leases = LeaseDirectory(settings.leases_dir, settings.lease_seconds)

    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "Pending Publish"}, "Body.\n")
    _, p_run = store.act_on_draft(draft.id, "preview", "scott", True)
    assert p_run is not None
    assert builder_runner.tick(store, settings, leases) is True

    store.act_on_draft(draft.id, "submit", "scott", True)
    draft, pub_run = store.act_on_draft(draft.id, "approve", "scott", True)
    assert pub_run is not None
    target, ops = _target()
    publisher.run_one(store, target, pub_run)
    watch = store.get_watch(draft.id)
    assert watch is not None and watch.kind == "publish"

    # Delete sets delete_pending, keeps approved, queues delete run for publisher.
    pending, del_run = store.act_on_draft(draft.id, "delete", "editor", True)
    assert pending.status == "approved"
    assert pending.delete_pending is True
    assert del_run is not None and del_run.kind == "delete"

    publisher.run_one(store, target, del_run)

    assert "close_pull" in ops.calls
    assert ops.pulls[watch.pr_number]["state"] == "closed"
    assert f"heads/{watch.branch}" not in ops.refs
    assert store.get_watch(draft.id) is None

    final = store.get_draft(draft.id)
    assert final.status == "deleted"
    assert final.delete_pending is False

    # Preview teardown was queued once it reached deleted.
    teardown = store.last_run(draft.id, kind="preview_teardown")
    assert teardown is not None and teardown.status == "queued"
    assert builder_runner.tick(store, settings, leases) is True
    assert store.get_run(teardown.id).status == "succeeded"


def test_delete_open_publish_pr_failure_clears_pending_and_leaves_approved(store: Store) -> None:
    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "GitHub Down"}, "Body.\n")
    store.act_on_draft(draft.id, "submit", "scott", True)
    draft, pub_run = store.act_on_draft(draft.id, "approve", "scott", True)
    assert pub_run is not None
    target, ops = _target()
    publisher.run_one(store, target, pub_run)
    watch = store.get_watch(draft.id)
    assert watch is not None

    _, del_run = store.act_on_draft(draft.id, "delete", "editor", True)
    assert del_run is not None

    # Simulate GitHub unreachable via httpx.ConnectError.
    def _boom(number: int) -> dict[str, Any]:
        raise httpx.ConnectError("connection refused")

    ops.get_pull = _boom  # type: ignore[method-assign]
    publisher.run_one(store, target, del_run)

    after = store.get_draft(draft.id)
    assert after.status == "approved"
    assert after.delete_pending is False
    assert store.get_watch(draft.id) is not None
    assert store.get_run(del_run.id).status == "failed"
    assert any(e.action == "delete_failed" for e in store.list_feedback(draft.id))


def test_delete_open_publish_pr_already_merged_fails_clears_pending_then_allows_redelete(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watcher, "refresh_from_target", lambda *a, **k: None)
    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "Merged Fast"}, "Body.\n")
    store.act_on_draft(draft.id, "submit", "scott", True)
    draft, pub_run = store.act_on_draft(draft.id, "approve", "scott", True)
    assert pub_run is not None
    target, ops = _target()
    publisher.run_one(store, target, pub_run)
    watch = store.get_watch(draft.id)
    assert watch is not None

    _, del_run = store.act_on_draft(draft.id, "delete", "editor", True)
    assert del_run is not None

    # PR merged on GitHub before publisher closed it.
    ops.merge(watch.pr_number)
    publisher.run_one(store, target, del_run)

    after = store.get_draft(draft.id)
    assert after.delete_pending is False
    assert after.status == "approved"
    assert store.get_run(del_run.id).status == "failed"
    assert (store.get_run(del_run.id).result or {})["error_class"] == "pr_already_merged"

    # Watcher observes the merge -> post becomes published -> Delete can be clicked again.
    assert watcher.check_one(store, target, watch) == "merged"
    assert store.get_draft(draft.id).status == "published"

    _, unpub_run = store.act_on_draft(draft.id, "delete", "editor", True)
    assert unpub_run is not None and unpub_run.kind == "unpublish"
    assert store.get_draft(draft.id).delete_pending is True


# --- Published post delete, merge, reconcile quietness, restore, republish --


def test_delete_published_unpublishes_merges_to_deleted_reconciles_quiet_and_restores_same_url(
    store: Store, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id, target, ops = _publish_and_merge(
        store,
        monkeypatch,
        title="Same Address Post",
        url="/2026/08/same-address/",
        with_image=True,
    )
    original = store.get_draft(draft_id)
    original_slug = original.slug
    original_image_dir = original.image_dir
    original_date = original.first_published_date
    assert original_date

    pending, unpub_run = store.act_on_draft(draft_id, "delete", "editor", True)
    assert pending.status == "published"
    assert pending.delete_pending is True
    assert unpub_run is not None and unpub_run.kind == "unpublish"

    publisher.run_one(store, target, unpub_run)
    watch = store.get_watch(draft_id)
    assert watch is not None and watch.kind == "unpublish"

    ops.merge(watch.pr_number)
    assert watcher.check_one(store, target, watch) == "merged"

    deleted = store.get_draft(draft_id)
    assert deleted.status == "deleted"
    assert deleted.delete_pending is False
    assert store.get_watch(draft_id) is None
    assert original_slug is not None
    with pytest.raises(ApiError):
        store.get_post(original_slug)

    # Reconciliation after delete raises ZERO flags for this post.
    admin = AdminServices.build(data_dir)
    monkeypatch.setattr(reconcile, "build_repo_target", lambda a: target)
    monkeypatch.setattr(reconcile, "refresh_from_target", lambda *a, **k: None)
    gitrepo.init_repo(store.site_dir)
    (store.site_dir / "config.yaml").write_text("baseURL: /\n", encoding="utf-8")
    gitrepo.commit_all(store.site_dir, "empty site after unpublish", "test")
    summary = reconcile.run(store, admin)
    assert summary.flags_created == 0
    assert store.list_flags(resolved=False) == []

    # Restore keeps slug, image_dir, url, date, and republishes at the exact same URL!
    restored, _ = store.act_on_draft(draft_id, "restore", "editor", True)
    assert restored.status == "drafting"
    assert restored.slug == original_slug
    assert restored.image_dir == original_image_dir
    assert restored.frontmatter["url"] == "/2026/08/same-address/"
    assert restored.first_published_date == original_date

    store.act_on_draft(draft_id, "submit", "editor", True)
    _, repub_run = store.act_on_draft(draft_id, "approve", "editor", True)
    assert repub_run is not None
    publisher.run_one(store, target, repub_run)
    repub_watch = store.get_watch(draft_id)
    assert repub_watch is not None
    ops.merge(repub_watch.pr_number)
    watcher.check_one(store, target, repub_watch)

    live_again = store.get_draft(draft_id)
    assert live_again.status == "published"
    assert live_again.published is not None
    assert live_again.published["url"] == "/2026/08/same-address/"


def test_delete_published_unpublish_closed_or_failed_returns_to_published_editable(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id, target, ops = _publish_and_merge(
        store, monkeypatch, title="Survives Close", with_image=True
    )

    # 1. Unpublish run fails -> clears delete_pending, stays published, editable.
    _, run1 = store.act_on_draft(draft_id, "delete", "editor", True)
    assert run1 is not None
    ops.fail_on = "create_tree"
    publisher.run_one(store, target, run1)
    ops.fail_on = None

    after_fail = store.get_draft(draft_id)
    assert after_fail.status == "published"
    assert after_fail.delete_pending is False

    # 2. Retry delete -> PR opens -> PR closed without merging -> clears delete_pending,
    #    stays published (NOT in_review!), editable again, images still preserved for retry.
    _, run2 = store.act_on_draft(draft_id, "delete", "editor", True)
    assert run2 is not None
    publisher.run_one(store, target, run2)
    watch = store.get_watch(draft_id)
    assert watch is not None
    ops.close_unmerged(watch.pr_number)
    assert watcher.check_one(store, target, watch) == "closed"

    after_close = store.get_draft(draft_id)
    assert after_close.status == "published"
    assert after_close.delete_pending is False
    assert store.get_watch(draft_id) is None

    # Retry a third time and verify the image is still deleted from main!
    _, run3 = store.act_on_draft(draft_id, "delete", "editor", True)
    assert run3 is not None
    publisher.run_one(store, target, run3)
    watch3 = store.get_watch(draft_id)
    assert watch3 is not None
    commit = ops.commits[ops.refs[f"heads/{watch3.branch}"]]
    deleted_paths = {e["path"] for e in ops.trees[commit["tree"]["sha"]] if e["sha"] is None}
    assert any("hero.png" in p for p in deleted_paths)


def test_delete_when_ordinary_unpublish_pr_already_open_attaches_without_second_run(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id, target, ops = _publish_and_merge(store, monkeypatch, title="Already Unpublishing")
    _, unpub_run = store.act_on_draft(draft_id, "unpublish", "editor", True)
    assert unpub_run is not None
    publisher.run_one(store, target, unpub_run)
    watch = store.get_watch(draft_id)
    assert watch is not None and watch.kind == "unpublish"

    # Click Delete: sets delete_pending against existing PR, queues NO second run.
    pending, second_run = store.act_on_draft(draft_id, "delete", "editor", True)
    assert pending.status == "published"
    assert pending.delete_pending is True
    assert second_run is None
    assert publisher.claim_next(store) is None

    # When that existing unpublish PR merges -> post moves to deleted!
    ops.merge(watch.pr_number)
    assert watcher.check_one(store, target, watch) == "merged"
    assert store.get_draft(draft_id).status == "deleted"
    assert store.get_draft(draft_id).delete_pending is False


# --- Live post revised into non-published statuses --------------------------


def test_delete_revised_live_post_in_drafting_unpublishes_first_and_returns_on_close(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id, target, ops = _publish_and_merge(store, monkeypatch, title="Revised Live")
    draft = store.get_draft(draft_id)
    store.save_draft(draft_id, "editor", draft.version_no, draft.frontmatter, "Edited body.\n")
    assert store.get_draft(draft_id).status == "drafting"
    assert store.is_live_on_main(store.get_draft(draft_id)) is True

    # Delete must NOT move straight to deleted; it must queue unpublish.
    pending, run = store.act_on_draft(draft_id, "delete", "editor", True)
    assert pending.status == "drafting"
    assert pending.delete_pending is True
    assert run is not None and run.kind == "unpublish"

    publisher.run_one(store, target, run)
    watch = store.get_watch(draft_id)
    assert watch is not None and watch.kind == "unpublish"

    # Close without merge -> returns to drafting, editable!
    ops.close_unmerged(watch.pr_number)
    assert watcher.check_one(store, target, watch) == "closed"
    after_close = store.get_draft(draft_id)
    assert after_close.status == "drafting"
    assert after_close.delete_pending is False

    # Retry delete and merge -> moves to deleted!
    _, run2 = store.act_on_draft(draft_id, "delete", "editor", True)
    assert run2 is not None and run2.kind == "unpublish"
    publisher.run_one(store, target, run2)
    watch2 = store.get_watch(draft_id)
    assert watch2 is not None
    ops.merge(watch2.pr_number)
    assert watcher.check_one(store, target, watch2) == "merged"
    assert store.get_draft(draft_id).status == "deleted"
    assert store.get_draft(draft_id).delete_pending is False


def test_delete_revised_live_post_with_open_republish_pr_closes_then_unpublishes(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id, target, ops = _publish_and_merge(store, monkeypatch, title="Republishing Live")
    draft = store.get_draft(draft_id)
    store.save_draft(draft_id, "editor", draft.version_no, draft.frontmatter, "V2 body.\n")
    store.act_on_draft(draft_id, "submit", "editor", True)
    _, repub_run = store.act_on_draft(draft_id, "approve", "editor", True)
    assert repub_run is not None
    publisher.run_one(store, target, repub_run)
    repub_watch = store.get_watch(draft_id)
    assert repub_watch is not None and repub_watch.kind == "publish"
    repub_pr_number = repub_watch.pr_number

    # 1. If close fails -> unpublish is NOT attempted, delete_pending cleared,
    # republish PR still open.
    _, del_run1 = store.act_on_draft(draft_id, "delete", "editor", True)
    assert del_run1 is not None and del_run1.kind == "delete"
    ops.fail_on = "close_pull"
    publisher.run_one(store, target, del_run1)
    ops.fail_on = None
    assert store.get_draft(draft_id).delete_pending is False
    assert store.get_draft(draft_id).status == "approved"
    assert store.get_watch(draft_id) is not None
    assert ops.pulls[repub_pr_number]["state"] == "open"

    # 2. If close succeeds but unpublish fails -> stays approved with NO PR open,
    # delete_pending cleared.
    _, del_run2 = store.act_on_draft(draft_id, "delete", "editor", True)
    assert del_run2 is not None
    ops.fail_on = "create_tree"
    publisher.run_one(store, target, del_run2)
    ops.fail_on = None
    assert ops.pulls[repub_pr_number]["state"] == "closed"
    assert store.get_watch(draft_id) is None
    assert store.get_draft(draft_id).status == "approved"
    assert store.get_draft(draft_id).delete_pending is False

    # 3. Now clicking Delete again (approved, live, no PR) opens the unpublish PR
    # and merge -> deleted.
    _, unpub_run = store.act_on_draft(draft_id, "delete", "editor", True)
    assert unpub_run is not None and unpub_run.kind == "unpublish"
    publisher.run_one(store, target, unpub_run)
    unpub_watch = store.get_watch(draft_id)
    assert unpub_watch is not None and unpub_watch.kind == "unpublish"
    ops.merge(unpub_watch.pr_number)
    assert watcher.check_one(store, target, unpub_watch) == "merged"
    assert store.get_draft(draft_id).status == "deleted"


def test_delete_revised_live_post_with_open_republish_pr_happy_path(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id, target, ops = _publish_and_merge(store, monkeypatch, title="Republish Happy")
    draft = store.get_draft(draft_id)
    store.save_draft(draft_id, "editor", draft.version_no, draft.frontmatter, "V2 body.\n")
    store.act_on_draft(draft_id, "submit", "editor", True)
    _, repub_run = store.act_on_draft(draft_id, "approve", "editor", True)
    assert repub_run is not None
    publisher.run_one(store, target, repub_run)
    repub_watch = store.get_watch(draft_id)
    assert repub_watch is not None and repub_watch.kind == "publish"
    repub_pr = repub_watch.pr_number

    _, del_run = store.act_on_draft(draft_id, "delete", "editor", True)
    assert del_run is not None and del_run.kind == "delete"
    publisher.run_one(store, target, del_run)

    # Republish PR closed, unpublish PR opened, delete_pending still True.
    assert ops.pulls[repub_pr]["state"] == "closed"
    unpub_watch = store.get_watch(draft_id)
    assert unpub_watch is not None and unpub_watch.kind == "unpublish"
    assert unpub_watch.pr_number != repub_pr
    assert store.get_draft(draft_id).delete_pending is True
    assert store.get_draft(draft_id).status == "approved"

    # Merge unpublish PR -> deleted!
    ops.merge(unpub_watch.pr_number)
    assert watcher.check_one(store, target, unpub_watch) == "merged"
    assert store.get_draft(draft_id).status == "deleted"
    assert store.get_draft(draft_id).delete_pending is False


# --- Confirmation prompts on UI (board and editor) --------------------------


def test_confirmation_prompt_warns_of_live_site_removal_for_published_and_revised_live_posts(
    client: TestClient, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain_id = make_draft(services, "drafting", title="Plain Draft")
    live_id, _, _ = _publish_and_merge(services.store, monkeypatch, title="Published Post")
    revised_id, _, _ = _publish_and_merge(services.store, monkeypatch, title="Revised Live Post")
    revised = services.store.get_draft(revised_id)
    services.store.save_draft(
        revised_id, "editor", revised.version_no, revised.frontmatter, "Updated.\n"
    )
    assert services.store.get_draft(revised_id).status == "drafting"

    # Editor confirmation prompts.
    plain_editor = client.get(f"/content/drafts/{plain_id}").text
    assert 'data-confirm="' in plain_editor
    assert "taken off the live site" not in plain_editor
    assert "onclick=" not in plain_editor and "onsubmit=" not in plain_editor

    live_editor = client.get(f"/content/drafts/{live_id}").text
    assert "taken off the live site" in live_editor

    revised_editor = client.get(f"/content/drafts/{revised_id}").text
    assert "taken off the live site" in revised_editor

    # Board confirmation prompts (both active revised live post and archived published post).
    board = client.get("/content/drafts").text
    assert "taken off the live site" in board
    assert f"/content/drafts/{plain_id}/actions/delete" in board
    assert f"/content/drafts/{live_id}/actions/delete" in board
    assert f"/content/drafts/{revised_id}/actions/delete" in board
    assert "onclick=" not in board and "onsubmit=" not in board


# --- Self-review regression & security tests --------------------------------


def test_redelete_after_torn_down_latest_preview_does_not_queue_spurious_teardown(
    store: Store, tmp_path: Path
) -> None:
    """When run2 replaced run1 and run2 was torn down, restoring and deleting
    again without a rebuild must not fall back to run1."""
    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "Two Previews"}, "V1.\n")
    settings = _builder_settings(store.data_dir, tmp_path)
    leases = LeaseDirectory(store.data_dir / "state" / "builder" / "leases", 60)

    _, p1 = store.act_on_draft(draft.id, "preview", "scott", True)
    assert p1 is not None
    assert builder_runner.tick(store, settings, leases) is True

    d = store.get_draft(draft.id)
    store.save_draft(draft.id, "scott", d.version_no, d.frontmatter, "V2.\n")
    _, p2 = store.act_on_draft(draft.id, "preview", "scott", True)
    assert p2 is not None
    assert builder_runner.tick(store, settings, leases) is True

    _, td1 = store.act_on_draft(draft.id, "delete", "scott", True)
    assert td1 is not None and td1.teardown_run_id == p2.id
    assert builder_runner.tick(store, settings, leases) is True

    # Restore and delete again without rebuilding: no teardown should queue.
    store.act_on_draft(draft.id, "restore", "scott", True)
    deleted_again, td2 = store.act_on_draft(draft.id, "delete", "scott", True)
    assert deleted_again.status == "deleted"
    assert td2 is None


def test_watcher_defers_while_delete_run_is_building_on_publish_watch(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a delete run is actively closing a publish/republish PR, the watcher
    must not observe the closed PR and clear delete_pending mid-delete."""
    draft_id, target, ops = _publish_and_merge(store, monkeypatch, title="Race Guard")
    draft = store.get_draft(draft_id)
    store.save_draft(draft_id, "editor", draft.version_no, draft.frontmatter, "V2.\n")
    store.act_on_draft(draft_id, "submit", "editor", True)
    _, repub_run = store.act_on_draft(draft_id, "approve", "editor", True)
    assert repub_run is not None
    publisher.run_one(store, target, repub_run)
    watch = store.get_watch(draft_id)
    assert watch is not None and watch.kind == "publish"

    _, del_run = store.act_on_draft(draft_id, "delete", "editor", True)
    assert del_run is not None and del_run.kind == "delete"
    # Simulate publisher mid-flight: delete run is building and just closed PR.
    store.start_run(
        del_run.id, publisher.PUBLISHER_ACTOR, "", False, built_version=draft.version_no
    )
    ops.close_pull(watch.pr_number)

    assert watcher.check_one(store, target, watch) == "open"
    still = store.get_draft(draft_id)
    assert still.delete_pending is True
    assert still.status == "approved"
    assert store.get_watch(draft_id) is not None


def test_teardown_rejects_traversal_build_id_and_never_wipes_preview_root(
    store: Store, tmp_path: Path
) -> None:
    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "Safe Teardown"}, "Body.\n")
    settings = _builder_settings(store.data_dir, tmp_path)
    leases = LeaseDirectory(store.data_dir / "state" / "builder" / "leases", 60)

    _, p1 = store.act_on_draft(draft.id, "preview", "scott", True)
    assert p1 is not None
    assert builder_runner.tick(store, settings, leases) is True
    slug = store.get_draft(draft.id).slug
    assert slug is not None

    # Plant an unrelated sibling preview to verify it can never be touched.
    sibling = store.preview_dir / "other-post"
    sibling.mkdir(parents=True, exist_ok=True)
    (sibling / "index.html").write_text("keep", encoding="utf-8")

    # 1) Traversal teardown_run_id must fail cleanly without touching anything outside .builds/.
    bad_run = store._queue_run(
        draft.id, "preview_teardown", teardown_slug=slug, teardown_run_id="../other-post"
    )
    store.index.upsert_run(bad_run)
    assert builder_runner.tick(store, settings, leases) is True
    assert store.get_run(bad_run.id).status == "failed"
    assert (sibling / "index.html").exists()

    # 2) A symlink pointing to preview_root itself must unlink the symlink
    #    only and never rmtree preview_root.
    dest = store.preview_dir / slug
    dest.unlink()
    dest.symlink_to(".")
    root_run = store._queue_run(
        draft.id, "preview_teardown", teardown_slug=slug, teardown_run_id=None
    )
    store.index.upsert_run(root_run)
    assert builder_runner.tick(store, settings, leases) is True
    assert not dest.is_symlink()
    assert (sibling / "index.html").exists()


def test_legacy_non_symlink_teardown_ignores_newer_failed_preview_run(
    store: Store, tmp_path: Path
) -> None:
    draft, _ = store.create_draft("scott")
    store.save_draft(draft.id, "scott", 0, {"title": "Legacy Dir"}, "Body.\n")
    settings = _builder_settings(store.data_dir, tmp_path)
    leases = LeaseDirectory(store.data_dir / "state" / "builder" / "leases", 60)

    _, p1 = store.act_on_draft(draft.id, "preview", "scott", True)
    assert p1 is not None
    assert builder_runner.tick(store, settings, leases) is True
    slug = store.get_draft(draft.id).slug
    assert slug is not None

    # Replace the symlink with a legacy non-symlink directory.
    dest = store.preview_dir / slug
    dest.unlink()
    dest.mkdir()
    (dest / "index.html").write_text("legacy", encoding="utf-8")

    # Record a newer failed preview run.
    _, p2 = store.act_on_draft(draft.id, "preview", "scott", True)
    assert p2 is not None
    store.start_run(p2.id, "test-builder", "0.164.0", False)
    store.finish_run(p2.id, "test-builder", succeeded=False, result={"error_class": "hugo_failed"})

    # Delete and run teardown: legacy directory must still be removed.
    _, td = store.act_on_draft(draft.id, "delete", "scott", True)
    assert td is not None and td.teardown_run_id == p1.id
    assert builder_runner.tick(store, settings, leases) is True
    assert not dest.exists()


def test_run_log_hides_preview_link_after_teardown_and_ui_next_is_strict(
    client: TestClient, services: Services, tmp_path: Path
) -> None:
    draft_id = make_draft(services, "drafting", title="Log Page Check")
    settings = _builder_settings(services.store.data_dir, tmp_path)
    leases = LeaseDirectory(services.store.data_dir / "state" / "builder" / "leases", 60)

    _, preview_run = services.store.act_on_draft(draft_id, "preview", "editor", True)
    assert preview_run is not None
    assert builder_runner.tick(services.store, settings, leases) is True

    # Before teardown: run log page links to the preview URL.
    before = client.get(f"/runs/{preview_run.id}").text
    assert 'href="http://localhost:8080/preview/' in before

    # Delete via UI with a traversal-style `next` value: must ignore `next`
    # and redirect to the draft page rather than `/content/drafts/../admin`.
    resp = client.post(
        f"/content/drafts/{draft_id}/actions/delete",
        data={"next": "/content/drafts/../admin"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/content/drafts/{draft_id}"

    # Run teardown; now the old preview run log page reports removed instead of a link.
    assert builder_runner.tick(services.store, settings, leases) is True
    after = client.get(f"/runs/{preview_run.id}").text
    assert "preview: removed" in after
    assert 'href="http://localhost:8080/preview/' not in after

    # Uploading an image to a deleted draft fails with draft_deleted and leaves no blob.
    images_before = len(list(services.store.images_dir.rglob("*.json")))
    with pytest.raises(ApiError) as exc:
        services.store.put_and_attach_image(draft_id, png_bytes(), "bad.png", "inline", "editor")
    assert exc.value.status_code == 409
    assert exc.value.code == "draft_deleted"
    images_after = len(list(services.store.images_dir.rglob("*.json")))
    assert images_after == images_before


# --- Review finding regression tests ----------------------------------------


@pytest.mark.parametrize("close_before_delete", [False, True])
def test_delete_after_republish_pr_with_changed_images_unpublishes_live_set(
    store: Store, monkeypatch: pytest.MonkeyPatch, close_before_delete: bool
) -> None:
    """Finding 1: an unmerged republish PR that attached a new image and
    detached an old image overwrote `Draft.published`, but Delete must
    unpublish what is actually on main (delete old.png, never ask GitHub to
    delete unmerged new.png)."""
    monkeypatch.setattr(watcher, "refresh_from_target", lambda *a, **k: None)
    target, ops = _target(strict_tree=True)

    draft, _ = store.create_draft("scott")
    old_img, _ = store.put_image(png_bytes((10, 20, 30)), "old.png")
    store.attach_image(draft.id, old_img.image_id, "inline", "scott")
    store.save_draft(
        draft.id,
        "scott",
        0,
        {"title": "Image Churn Post", "date": "2026-08-15"},
        "![old](old.png)\n\nV1.\n",
    )
    store.act_on_draft(draft.id, "submit", "scott", True)
    _, pub_run = store.act_on_draft(draft.id, "approve", "scott", True)
    assert pub_run is not None
    publisher.run_one(store, target, pub_run)
    pub_watch = store.get_watch(draft.id)
    assert pub_watch is not None
    ops.merge(pub_watch.pr_number)
    watcher.check_one(store, target, pub_watch)

    live = store.get_draft(draft.id)
    assert live.status == "published"
    assert live.slug is not None
    assert live.published is not None
    live_post_path = live.published["post_path"]
    old_image_path = f"static/images/{live.image_dir}/old.png"
    assert ops.main_files == {live_post_path, old_image_path}

    # Revise: detach old.png, attach new.png, and open a republish PR.
    store.detach_image(draft.id, old_img.image_id, "editor")
    new_img, _ = store.put_image(png_bytes((200, 100, 50)), "new.png")
    store.attach_image(draft.id, new_img.image_id, "inline", "editor")
    store.save_draft(
        draft.id,
        "editor",
        live.version_no,
        live.frontmatter,
        "![new](new.png)\n\nV2.\n",
    )
    store.act_on_draft(draft.id, "submit", "editor", True)
    _, repub_run = store.act_on_draft(draft.id, "approve", "editor", True)
    assert repub_run is not None
    publisher.run_one(store, target, repub_run)
    repub_watch = store.get_watch(draft.id)
    assert repub_watch is not None and repub_watch.kind == "publish"

    # Draft.published now holds the unmerged republish PR's image list.
    assert [i["path"] for i in (store.get_draft(draft.id).published or {})["images"]] == [
        f"static/images/{live.image_dir}/new.png"
    ]

    if close_before_delete:
        ops.close_unmerged(repub_watch.pr_number)
        assert watcher.check_one(store, target, repub_watch) == "closed"
        assert store.get_draft(draft.id).status == "in_review"
        _, run = store.act_on_draft(draft.id, "delete", "editor", True)
        assert run is not None and run.kind == "unpublish"
    else:
        _, run = store.act_on_draft(draft.id, "delete", "editor", True)
        assert run is not None and run.kind == "delete"

    # Under strict_tree=True, asking GitHub to delete unmerged new.png raises 422.
    finished = publisher.run_one(store, target, run)
    assert finished.status == "succeeded", finished.result
    assert store.get_draft(draft.id).delete_pending is True

    unpub_watch = store.get_watch(draft.id)
    assert unpub_watch is not None and unpub_watch.kind == "unpublish"
    ops.merge(unpub_watch.pr_number)
    assert watcher.check_one(store, target, unpub_watch) == "merged"

    # Both the post and old.png were removed from main; nothing left behind.
    assert ops.main_files == set()
    final = store.get_draft(draft.id)
    assert final.status == "deleted"
    assert final.delete_pending is False
    assert final.live_published is None


@pytest.mark.parametrize("legacy_no_live_field", [False, True])
def test_delete_from_post_draft_unpublishes_warns_and_reconciles_quiet(
    client: TestClient,
    services: Services,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_no_live_field: bool,
) -> None:
    """Finding 2(1): a draft imported via `from_post` sits in `drafting` with
    `source_post` set and `published` None while its post is live on main.
    Delete must warn, unpublish it first (removing post + images from main),
    move to `deleted` on merge, and leave reconciliation clean."""
    store = services.store
    monkeypatch.setattr(watcher, "refresh_from_target", lambda *a, **k: None)

    slug = "imported-live-post"
    post_path = f"content/posts/{slug}.md"
    image_path = f"static/images/{slug}/pic.png"
    (store.site_dir / "content" / "posts").mkdir(parents=True, exist_ok=True)
    (store.site_dir / "static" / "images" / slug).mkdir(parents=True, exist_ok=True)
    (store.site_dir / post_path).write_text(
        f"---\ntitle: Imported Live\ndate: '2026-08-15'\n---\n![pic](/images/{slug}/pic.png)\n",
        encoding="utf-8",
    )
    (store.site_dir / image_path).write_bytes(png_bytes((40, 80, 120)))
    # Write Post record directly (simulating a post on main without a published draft).
    post = Post(slug=slug, path=post_path, title="Imported Live", date="2026-08-15", sha="abc123")
    store._write_json(store.posts_dir / f"{slug}.json", post.model_dump(mode="json"))
    store.index.upsert_post(post)

    draft, _ = store.create_draft("agent", from_post=slug)
    assert draft.status == "drafting"
    assert draft.published is None
    assert draft.source_post is not None

    if legacy_no_live_field:
        # Simulate a legacy record written before `live_published` existed.
        draft.live_published = None
        store._write_json(store._draft_path(draft.id), draft.model_dump(mode="json"))
        draft = store.get_draft(draft.id)

    assert store.is_live_on_main(draft) is True

    # Editor and board both warn that deleting takes the post off the live site.
    assert "taken off the live site" in client.get(f"/content/drafts/{draft.id}").text
    assert "taken off the live site" in client.get("/content/drafts").text

    # Delete must queue an unpublish run rather than moving straight to deleted.
    pending, unpub_run = store.act_on_draft(draft.id, "delete", "editor", True)
    assert pending.status == "drafting"
    assert pending.delete_pending is True
    assert unpub_run is not None and unpub_run.kind == "unpublish"

    target, ops = _target(strict_tree=True)
    ops.main_files = {post_path, image_path}

    finished = publisher.run_one(store, target, unpub_run)
    assert finished.status == "succeeded", finished.result
    watch = store.get_watch(draft.id)
    assert watch is not None and watch.kind == "unpublish"
    ops.merge(watch.pr_number)
    assert watcher.check_one(store, target, watch) == "merged"

    assert ops.main_files == set()
    deleted = store.get_draft(draft.id)
    assert deleted.status == "deleted"
    assert deleted.delete_pending is False

    # Remove the post from site_dir (matching main after merge) and reconcile:
    # must raise zero flags.
    (store.site_dir / post_path).unlink()
    gitrepo.init_repo(store.site_dir)
    (store.site_dir / "config.yaml").write_text("baseURL: /\n", encoding="utf-8")
    gitrepo.commit_all(store.site_dir, "post removed", "test")
    admin = AdminServices.build(data_dir)
    monkeypatch.setattr(reconcile, "build_repo_target", lambda a: target)
    monkeypatch.setattr(reconcile, "refresh_from_target", lambda *a, **k: None)
    summary = reconcile.run(store, admin)
    assert summary.flags_created == 0
    assert store.list_flags(resolved=False) == []


@pytest.mark.parametrize("legacy_no_live_field", [False, True])
def test_ordinary_unpublish_merged_after_save_is_no_longer_live_and_deletes_cleanly(
    client: TestClient,
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    legacy_no_live_field: bool,
) -> None:
    """Finding 2(2): a published post with an ordinary unpublish PR open can be
    saved (moving to `drafting`). When that unpublish PR merges, `draft.status`
    stays `drafting`, but the post is gone from main: `is_live_on_main` must be
    False, the UI must not warn about the live site, and Delete must move it
    straight to `deleted` without queuing a doomed unpublish run."""
    store = services.store
    draft_id, target, ops = _publish_and_merge(store, monkeypatch, title="Unpublished Mid-Edit")

    _, unpub_run = store.act_on_draft(draft_id, "unpublish", "editor", True)
    assert unpub_run is not None
    publisher.run_one(store, target, unpub_run)
    watch = store.get_watch(draft_id)
    assert watch is not None and watch.kind == "unpublish"

    # Save while the ordinary unpublish PR is open -> status moves to drafting.
    before_save = store.get_draft(draft_id)
    store.save_draft(
        draft_id, "editor", before_save.version_no, before_save.frontmatter, "Reworking.\n"
    )
    assert store.get_draft(draft_id).status == "drafting"

    if legacy_no_live_field:
        legacy = store.get_draft(draft_id)
        legacy.live_published = None
        store._write_json(store._draft_path(draft_id), legacy.model_dump(mode="json"))

    # Now the ordinary unpublish PR merges while the draft is in `drafting`.
    ops.merge(watch.pr_number)
    assert watcher.check_one(store, target, watch) == "merged"

    after_merge = store.get_draft(draft_id)
    assert after_merge.status == "drafting"
    assert after_merge.live_published is None
    assert store.is_live_on_main(after_merge) is False

    # UI confirmation prompt must NOT say the post is still on the live site.
    assert "taken off the live site" not in client.get(f"/content/drafts/{draft_id}").text
    assert "taken off the live site" not in client.get("/content/drafts").text

    # Delete moves straight to `deleted` with no unpublish run queued.
    deleted, run = store.act_on_draft(draft_id, "delete", "editor", True)
    assert deleted.status == "deleted"
    assert deleted.delete_pending is False
    assert run is None


def test_delete_after_unpublish_merged_in_drafting_and_new_publish_pr_opened_does_not_unpublish(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extension of Finding 2(2): after an ordinary unpublish PR merges while
    the draft is in `drafting`, opening a brand-new publish PR overwrites
    `draft.published` back to `kind="publish"`. Deleting while that new PR is
    open must only close the PR and move to `deleted`, never unpublish."""
    draft_id, target, ops = _publish_and_merge(store, monkeypatch, title="Unpub Then Repub")
    ops.strict_tree = True

    _, unpub_run = store.act_on_draft(draft_id, "unpublish", "editor", True)
    assert unpub_run is not None
    publisher.run_one(store, target, unpub_run)
    watch = store.get_watch(draft_id)
    assert watch is not None

    before_save = store.get_draft(draft_id)
    store.save_draft(
        draft_id, "editor", before_save.version_no, before_save.frontmatter, "Fresh take.\n"
    )
    ops.merge(watch.pr_number)
    assert watcher.check_one(store, target, watch) == "merged"
    assert ops.main_files == set()

    # Submit and approve a brand-new publish PR (not merged).
    store.act_on_draft(draft_id, "submit", "editor", True)
    _, pub2 = store.act_on_draft(draft_id, "approve", "editor", True)
    assert pub2 is not None
    publisher.run_one(store, target, pub2)
    pub2_watch = store.get_watch(draft_id)
    assert pub2_watch is not None and pub2_watch.kind == "publish"
    assert store.is_live_on_main(store.get_draft(draft_id)) is False

    # Delete closes PR #3 and goes straight to `deleted` without unpublishing.
    _, del_run = store.act_on_draft(draft_id, "delete", "editor", True)
    assert del_run is not None and del_run.kind == "delete"
    finished = publisher.run_one(store, target, del_run)
    assert finished.status == "succeeded", finished.result
    assert store.get_draft(draft_id).status == "deleted"
    assert store.get_watch(draft_id) is None
