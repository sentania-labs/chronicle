"""Content and preview tabs: server-rendered HTML at the root path (ADR 014).

Every mutating route here calls the same `Store` methods the `/v1` routes
call, through a `Consumer` built from the ui token the same way a real bearer
call would be (`require_ui_consumer`), so every version, event, and commit
this surface produces is authored `editor` (ADR 014's amendment; records
written before that change still say `scott`). Nothing here touches the
admin session cookie or `/admin`; nothing under `/admin` is reachable from
here either. When OIDC sign-in is configured (ADR 027) the router carries a
session gate and the signed-in person's name becomes the actor the records
show, through the same `Consumer`; the credential is still the ui token.
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime
from itertools import zip_longest
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from .. import ui_templates as tpl
from ..deps import Consumer, Services
from ..editor_lease import Lease
from ..errors import ApiError
from ..images import MAX_IMAGE_BYTES, alt_text_for, safe_upload_filename
from ..models import ANNOUNCEMENT_CHANNELS, Draft, Material, Submission
from ..pagination import Page, paginate
from ..store import Store, preview_is_current
from ..tokens import UI_COMMIT_AUTHOR as UI_ACTOR_NAME
from ..ui_actions import staged_refusal
from ..ui_deps import (
    check_same_origin,
    get_services,
    page_chrome,
    require_ui_consumer,
    require_ui_session,
    ui_actor,
)
from ..ui_status import came_back_from_review, parse_status_filter
from ..ui_time import sort_key

# ADR 027: when OIDC is configured every route here needs a session, as a
# dependency on the whole router (the shape `/v1` uses for its consumer
# token) so a new route cannot forget it. With OIDC unset the dependency is a
# no-op and the surface is exactly ADR 014's.
router = APIRouter(tags=["ui"], dependencies=[Depends(require_ui_session)])

_READ_CHUNK_BYTES = 64 * 1024


def _read_capped(file: UploadFile) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = file.file.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_IMAGE_BYTES:
            raise ApiError(
                413, "image_too_large", f"image exceeds the {MAX_IMAGE_BYTES} byte ceiling"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _dump(model: Any) -> dict[str, Any]:
    result: dict[str, Any] = model.model_dump(mode="json")
    return result


def _preview_url(run: Any) -> str | None:
    if run is None or run.status != "succeeded":
        return None
    result = run.result or {}
    if result.get("torn_down"):
        return None
    url = result.get("preview_url")
    return url if isinstance(url, str) else None


def _has_current_preview(run: Any, draft: Draft) -> bool:
    """A preview of the draft's current text exists: the last preview run
    succeeded and built the frontmatter and body the draft has now
    (`store.preview_is_current`). A text save makes it stale, which is what
    keeps Publish behind "Preview first" after an edit to a previewed
    draft, where a save leaves the status alone; an announcement-only save
    (issue #69) does not."""
    if _preview_url(run) is None:
        return False
    return preview_is_current(run, draft)


# `create_draft` reports dropped frontmatter keys and failed image imports
# as warnings rather than a 422, because the import itself still succeeded
# (AGENTS.md: "Store.create_draft returns (Draft, warnings), not a bare
# Draft"). A redirect can't carry the response body that came back from the
# store, so the warnings ride one flash query parameter instead, joined on a
# separator no warning message produces (they are built from f-strings over
# key/filename reprs, never a raw unit separator byte) and read back once by
# the editor GET that follows.
_WARNING_SEP = "\x1f"


def _redirect_to_draft(draft_id: str, warnings: list[str]) -> RedirectResponse:
    if not warnings:
        return RedirectResponse(f"/content/drafts/{draft_id}", status_code=303)
    query = urlencode({"warnings": _WARNING_SEP.join(warnings)})
    return RedirectResponse(f"/content/drafts/{draft_id}?{query}", status_code=303)


@router.get("/", response_class=HTMLResponse)
def home() -> RedirectResponse:
    return RedirectResponse("/content/drafts", status_code=303)


# --- Submissions ------------------------------------------------------------

# The statuses the Submissions list shows by default: still waiting on a draft.
OPEN_SUBMISSIONS = ("new", "claimed")


@router.get("/content/submissions", response_class=HTMLResponse)
def submissions_list(
    request: Request,
    page: int = Query(1, ge=1),
    show: str = Query("open"),
    services: Services = Depends(get_services),
) -> HTMLResponse:
    # The default view is the "needs writing" inbox (issue #65): only `new`
    # and `claimed`. `?show=all` brings back drafted and discarded ones so
    # history stays findable; any other value reads as the default.
    show_all = show == "all"
    everything = services.store.list_submissions()
    shown = everything if show_all else [s for s in everything if s.status in OPEN_SUBMISSIONS]
    pg = paginate([_dump(s) for s in shown], page)
    return HTMLResponse(
        tpl.submissions_list_page(
            pg,
            **page_chrome(request),
            show_all=show_all,
            hidden=len(everything) - len(shown),
        )
    )


def _submission_response(
    services: Services,
    submission_id: str,
    request: Request,
    *,
    notice: str | None = None,
    notice_kind: str | None = None,
    status_code: int = 200,
    conflict_diff: str | None = None,
    attempted: dict[str, Any] | None = None,
    submission: Submission | None = None,
) -> HTMLResponse:
    # A caller that already read the record passes it in, so the page renders
    # the same snapshot it computed anything else from.
    if submission is None:
        submission = services.store.get_submission(submission_id)
    found, missing = services.store.submission_images(submission.image_ids)
    images = [_dump(image) for image in found]
    dumped = _dump(submission)
    if missing:
        # A record from before create checked its image ids. The page renders
        # what exists, names what does not, and hands the edit form only real
        # ids, so saving it drops the dead ones (issue 23).
        dumped["image_ids"] = [image.image_id for image in found]
        editable = submission.status in ("new", "claimed")
        note = f"Not in the image store, so not shown: {', '.join(missing)}." + (
            " Saving this submission removes them." if editable else ""
        )
        notice = f"{notice} {note}" if notice else note
        notice_kind = notice_kind or "error"
    html = tpl.submission_detail_page(
        dumped,
        images,
        **page_chrome(request),
        missing_image_ids=missing,
        notice=notice,
        notice_kind=notice_kind,
        conflict_diff=conflict_diff,
        attempted=attempted,
    )
    return HTMLResponse(html, status_code=status_code)


@router.get("/content/submissions/{submission_id}", response_class=HTMLResponse)
def submission_detail(
    submission_id: str, request: Request, services: Services = Depends(get_services)
) -> HTMLResponse:
    return _submission_response(services, submission_id, request)


def _crlf_to_lf(value: str) -> str:
    # A browser submits every textarea line break as CRLF. Left alone, that
    # would rewrite every line of a pasted post in the submission's diff and
    # stop a `---` frontmatter fence from matching when the draft is seeded.
    # The draft editor's save uses it too: without it every UI save rewrote
    # every line ending in the body and a version diff showed every line changed.
    return value.replace("\r\n", "\n")


@router.post("/content/submissions/{submission_id}/edit", response_class=HTMLResponse)
async def submission_edit(
    submission_id: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> HTMLResponse:
    form = await request.form()
    try:
        base_version = int(str(form.get("base_version", "0")) or "0")
    except ValueError:
        return _submission_response(
            services,
            submission_id,
            request,
            notice="base_version must be a whole number",
            notice_kind="error",
            status_code=422,
        )
    # A browser always sends every field (an emptied one arrives as ""); a
    # request that omits one is not the edit form, and defaulting it would
    # write an empty brief or clear every material. The API route refuses the
    # same omission.
    missing = [
        field
        for field in ("brief", "material_name", "material_url", "material_text")
        if field not in form
    ]
    if missing:
        return _submission_response(
            services,
            submission_id,
            request,
            notice=f"missing form fields: {', '.join(missing)}",
            notice_kind="error",
            status_code=422,
        )
    brief = _crlf_to_lf(str(form.get("brief", "")))
    materials: list[Material] = []
    rows = zip_longest(
        form.getlist("material_name"),
        form.getlist("material_url"),
        form.getlist("material_text"),
        fillvalue="",
    )
    for number, (raw_name, raw_url, raw_text) in enumerate(rows, start=1):
        name, url, text = (
            str(raw_name).strip(),
            str(raw_url).strip(),
            _crlf_to_lf(str(raw_text)),
        )
        if not (name or url or text.strip()):
            continue
        materials.append(
            Material(name=name or f"material {number}", url=url or None, text=text or None)
        )
    image_ids = [str(value) for value in form.getlist("image_id")]
    attempted = {"brief": brief, "materials": [m.model_dump() for m in materials]}
    try:
        services.store.revise_submission(
            submission_id, consumer.name, base_version, brief, materials, image_ids
        )
    except ApiError as exc:
        if exc.code != "stale_base_version":
            # Carried here too: a submission that turned frozen underneath
            # the visitor (drafted or discarded in another tab) must not eat
            # what they typed.
            return _submission_response(
                services,
                submission_id,
                request,
                notice=exc.message,
                notice_kind="error",
                status_code=exc.status_code,
                attempted=attempted,
            )
        # Recomputed against the record's actual current version, not
        # `exc.extra`: a save landing between the conflict and this handler
        # would leave that summary describing an older version (the same
        # reasoning as `draft_save`). The record is read once and both the
        # diff and the rendered form come from that snapshot, so a revision
        # landing mid-handler cannot leave the form newer than the diff.
        current = services.store.get_submission(submission_id)
        return _submission_response(
            services,
            submission_id,
            request,
            notice=exc.message,
            notice_kind="conflict",
            status_code=409,
            conflict_diff=services.store.submission_diff(current, base_version),
            attempted=attempted,
            submission=current,
        )
    return _submission_response(services, submission_id, request, notice="saved", notice_kind="ok")


@router.post("/content/submissions/{submission_id}/draft")
def submission_to_draft(
    submission_id: str,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> RedirectResponse:
    submission = services.store.get_submission(submission_id)
    if submission.status == "new":
        # `create_draft`'s own transition check only allows a "claimed"
        # submission through; the button on the detail page offers both
        # "new" and "claimed" submissions, so claiming here is the one step
        # that makes that button work without a second click.
        services.store.act_on_submission(submission_id, "claim", consumer.name)
    draft, warnings = services.store.create_draft(consumer.name, from_submission=submission_id)
    return _redirect_to_draft(draft.id, warnings)


@router.post("/content/submissions/{submission_id}/discard")
def submission_discard(
    submission_id: str,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> RedirectResponse:
    services.store.act_on_submission(submission_id, "discard", consumer.name)
    return RedirectResponse("/content/submissions", status_code=303)


# --- Drafts board -------------------------------------------------------


@router.post("/content/drafts/new")
def draft_new(
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> RedirectResponse:
    """Start a post from nothing. POST only: a GET on this path is the
    editor route with `new` as a draft id, which 404s and creates nothing."""
    draft, warnings = services.store.create_draft(consumer.name)
    return _redirect_to_draft(draft.id, warnings)


def _board_row(
    services: Services,
    draft: Draft,
    flags_by_draft: dict[str, list[dict[str, Any]]],
    seqs_by_draft: dict[str, tuple[int | None, int | None]],
    live_ids: set[str],
) -> dict[str, Any]:
    store = services.store
    versions = store.list_versions(draft.id)
    last_author = versions[-1].author if versions else "-"
    last_preview = store.last_run(draft.id, kind="preview")
    run_info = (
        {
            "preview_url": _preview_url(last_preview),
            "post_url": store.resolve_run_post_url(last_preview, draft),
        }
        if last_preview
        else None
    )
    watch = store.get_watch(draft.id)
    request_seq, answered_seq = seqs_by_draft.get(draft.id, (None, None))
    return {
        "draft": _dump(draft),
        "last_author": last_author,
        "run_info": run_info,
        "flags": flags_by_draft.get(draft.id, []),
        # A reviewer's request outlives the status that first carried it, so
        # this reads the event stream (`ui_status`, `Index.revision_answer_seqs`)
        # rather than the draft's current status alone.
        "came_back": came_back_from_review(
            draft.status, request_seq=request_seq, answered_seq=answered_seq
        ),
        "editing": _editing(services, draft.id),
        "live_on_main": draft.id in live_ids,
        "publish_pr_open": watch is not None and watch.kind == "publish",
        "run_in_flight": store.active_draft_run(draft.id) is not None,
    }


def _archive_sort_key(draft: Draft) -> tuple[datetime, datetime]:
    post_date = (draft.published or {}).get("date")
    return (sort_key(post_date or draft.updated_at), sort_key(draft.updated_at))


@router.get("/content/drafts", response_class=HTMLResponse)
def drafts_board(
    request: Request,
    status: str | None = None,
    q: str = "",
    page: int = Query(1, ge=1),
    services: Services = Depends(get_services),
) -> HTMLResponse:
    store = services.store
    flags_by_draft: dict[str, list[dict[str, Any]]] = {}
    for flag in store.list_flags(resolved=False):
        if flag.draft_id:
            flags_by_draft.setdefault(flag.draft_id, []).append(_dump(flag))

    # `?status=` is one raw status, as it always was, or a comma list: the
    # board's filter offers four words, and a word covers several statuses.
    wanted = parse_status_filter(status)
    drafts = (
        [d for one in wanted for d in store.list_drafts(one)] if wanted else store.list_drafts(None)
    )
    needle = q.strip().lower()
    if needle:
        drafts = [
            d
            for d in drafts
            if needle in (d.title or "").lower() or needle in (d.slug or "").lower()
        ]
    # Newest first, here and not in `Index.draft_ids`: that ordering is the
    # API's own list contract (oldest first) and must not move under it.
    drafts.sort(key=lambda d: sort_key(d.updated_at), reverse=True)
    active = [d for d in drafts if d.status != "published"]
    archive = [d for d in drafts if d.status == "published"]
    # The archive is ordered by the date the post itself carries, not by when
    # its record was last touched: a digest stamps hundreds of records within
    # seconds of each other, so `updated_at` alone left a freshly loaded
    # archive in processing order (2026, 2026, then 2011 ascending). Found in
    # the live pass. A record with no post date falls back to `updated_at`.
    archive.sort(key=_archive_sort_key, reverse=True)
    # Only the archive is paged, and its rows (versions, last preview run) are
    # only loaded for the visible page: after a digest the archive is hundreds
    # of records and the board should not read every one to show fifty.
    visible = paginate(archive, page)
    # One query for every draft id the page will render, not one per card:
    # `events` carries no index on its JSON fields, so this is a single scan
    # of the table rather than a scan per row.
    page_drafts = [*active, *visible.items]
    page_draft_ids = [d.id for d in page_drafts]
    seqs_by_draft = store.index.revision_answer_seqs(page_draft_ids)
    live_ids = store.live_on_main_ids(page_drafts)
    active_rows = [_board_row(services, d, flags_by_draft, seqs_by_draft, live_ids) for d in active]
    archive_pg = Page(
        items=[
            _board_row(services, d, flags_by_draft, seqs_by_draft, live_ids) for d in visible.items
        ],
        page=visible.page,
        page_size=visible.page_size,
        total=visible.total,
    )
    return HTMLResponse(
        tpl.drafts_board_page(
            active_rows, archive_pg, status_filter=status, q=q, **page_chrome(request)
        )
    )


def _offer_state(store: Store, draft: Draft, preview_run: Any) -> dict[str, bool]:
    """What `ui_actions.offers_for` needs beyond the draft's status. The editor
    page renders its buttons from this and the action route refuses a staged
    click from it (`ui_actions.staged_refusal`), so both read one computation."""
    watch = store.get_watch(draft.id)
    return {
        "has_preview": _has_current_preview(preview_run, draft),
        "publish_pr_open": watch is not None and watch.kind == "publish",
        "unpublish_pr_open": watch is not None and watch.kind == "unpublish",
        # `Store.act_on_draft` separately refuses a re-approve while a
        # publish run is still queued or building (409
        # publish_run_in_progress), the gap between "approved" and a watch
        # entry existing (the watch is only created once the publisher has
        # actually opened a PR). The transition table and the
        # publish_pr_open check above can't see a run with no PR yet, so a
        # round C5 review found this button rendering and 409ing on every
        # click for exactly that window.
        "publish_run_active": store.active_publish_run(draft.id) is not None,
        "delete_pending": draft.delete_pending,
        "run_in_flight": store.active_draft_run(draft.id) is not None,
        "live_on_main": store.is_live_on_main(draft),
    }


_PAGE_TOKEN = re.compile(r"[A-Za-z0-9]{8,64}")  # editor.js and secrets.token_hex both fit


def _editing(services: Services, draft_id: str) -> str | None:
    """Who has the draft open in the editor right now, for the board."""
    lease = services.leases.current(draft_id)
    return lease.holder if lease else None


def _editor_response(
    services: Services,
    draft_id: str,
    *,
    banner: bool,
    signed_in: str | None = None,
    viewer: str = UI_ACTOR_NAME,
    notice: str | None = None,
    notice_kind: str = "error",
    status_code: int = 200,
    request: Request | None = None,
) -> HTMLResponse:
    """`viewer` is the identity the lease is taken and compared under: the
    signed-in person's name under OIDC, else `editor` (`ui_deps.ui_actor`)."""
    store = services.store
    draft = store.get_draft(draft_id)
    # The page's lease token, minted here so the render's own hold and the
    # page's heartbeats and release are the same hold (issue #64).
    page_token = secrets.token_hex(12)
    lease: Lease | None
    if request is not None and _opens_the_page(request):
        # A top-level, same-origin load of the page is opening it: take the
        # lease now, so the editor is protected before (or without) script.
        lease = services.leases.touch(draft_id, viewer, page_token)
    else:
        lease = services.leases.current(draft_id)
    # Another identity's live lease makes the page read-only.
    locked_by = lease if lease is not None and lease.holder != viewer else None
    versions = [_dump(v) for v in store.list_versions(draft_id)]
    feedback = [_dump(f) for f in store.list_feedback(draft_id)]
    last_run = store.last_run(draft_id)
    preview_run = store.last_run(draft_id, kind="preview")
    preview_url = _preview_url(preview_run)
    post_url = store.resolve_run_post_url(preview_run, draft)
    request_seq, answered_seq = store.index.revision_answer_seqs([draft_id]).get(
        draft_id, (None, None)
    )
    came_back = came_back_from_review(
        draft.status, request_seq=request_seq, answered_seq=answered_seq
    )
    html = tpl.editor_page(
        _dump(draft),
        versions,
        feedback,
        _dump(last_run) if last_run else None,
        preview_url,
        post_url,
        banner=banner,
        signed_in=signed_in,
        came_back=came_back,
        **_offer_state(store, draft, preview_run),
        locked_by=locked_by.holder if locked_by else None,
        lease_page=page_token,
        locked_since=locked_by.since.isoformat() if locked_by else None,
        notice=notice,
        notice_kind=notice_kind,
    )
    return HTMLResponse(html, status_code=status_code)


def _opens_the_page(request: Request) -> bool:
    """Whether this request is a person opening the edit page, per the
    browser's own Fetch Metadata: a top-level document load from this site or
    typed in. A cross-site `<img>` or link preview, a prefetch, or the
    editor's own background fetch of the page never takes a lease (pre-PR
    review); a client that sends no metadata at all counts as opening it."""
    headers = request.headers
    if "prefetch" in (headers.get("sec-purpose", "") + headers.get("purpose", "")).lower():
        return False
    dest = headers.get("sec-fetch-dest")
    if dest is not None and dest != "document":
        return False
    site = headers.get("sec-fetch-site")
    return site is None or site in ("same-origin", "none")


def _page_token(request: Request) -> str:
    """The open page's own lease token (`?page=`), minted by `editor.js`.
    Anything that is not a short token counts as the page-less hold."""
    token = request.query_params.get("page", "")
    return token if _PAGE_TOKEN.fullmatch(token) else ""


@router.post("/content/drafts/{draft_id}/lease")
def draft_lease_heartbeat(
    draft_id: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> JSONResponse:
    """The open edit page's heartbeat (every `HEARTBEAT_SECONDS`). Renews this
    viewer's lease, or reports whose it is; `mine` turning true is the page's
    cue to reload out of read-only."""
    services.store.get_draft(draft_id)  # 404 for a draft that does not exist
    lease = services.leases.touch(draft_id, consumer.name, _page_token(request))
    return JSONResponse({"mine": lease.holder == consumer.name, **lease.as_dict()})


@router.post("/content/drafts/{draft_id}/lease/release")
def draft_lease_release(
    draft_id: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> JSONResponse:
    """Best-effort release when the page closes (`sendBeacon`); a lease the
    page never releases simply lapses."""
    services.leases.release(draft_id, consumer.name, _page_token(request))
    return JSONResponse({"released": True})


@router.get("/content/drafts/{draft_id}", response_class=HTMLResponse)
def draft_editor(
    draft_id: str, request: Request, services: Services = Depends(get_services)
) -> HTMLResponse:
    raw_warnings = request.query_params.get("warnings")
    notice = None
    notice_kind = "error"
    if raw_warnings:
        notice = "Import warnings: " + "; ".join(raw_warnings.split(_WARNING_SEP))
        notice_kind = "warning"
    return _editor_response(
        services,
        draft_id,
        **page_chrome(request),
        viewer=ui_actor(request),
        notice=notice,
        notice_kind=notice_kind,
        request=request,
    )


def _apply_summary_or_description(
    frontmatter: dict[str, Any], existing: dict[str, Any], value: str
) -> None:
    # The editor shows one field labelled "summary or description"
    # (`val("summary") or val("description")`), but they are two separate
    # allowed Hugo frontmatter keys, and an imported or API-authored draft
    # can carry either or both. A round C5 review found this used to always
    # write "summary" and unconditionally drop "description", so saving an
    # unrelated edit silently deleted a `description` an unchanged form
    # never touched. Writing back to whichever key(s) the draft originally
    # had (both, if both existed) preserves that shape instead of collapsing
    # it to one key chosen by the UI.
    present = [key for key in ("summary", "description") if key in existing]
    keys = present or ["summary"]
    for key in keys:
        if value:
            frontmatter[key] = value
        else:
            frontmatter.pop(key, None)


def _build_frontmatter(
    existing: dict[str, Any], form: dict[str, str], pinned_slug: str | None
) -> dict[str, Any]:
    frontmatter = dict(existing)
    frontmatter["title"] = form.get("title", "").strip()
    value = form.get("date", "").strip()
    if value:
        frontmatter["date"] = value
    else:
        frontmatter.pop("date", None)
    _apply_summary_or_description(frontmatter, existing, form.get("summary", "").strip())
    if pinned_slug:
        # The url field is readonly once a slug is pinned (`draft.slug`,
        # not any `slug` key in frontmatter): the form's own value is a
        # convenience echo, never the source of truth, so a request that
        # omits it (or sends it blank) must not erase the stored url. Never
        # write `pinned_slug` into frontmatter here: a `github`-authored
        # save (`Store.record_github_version`) can legitimately carry a
        # different `slug` key than `draft.slug`, and overwriting it would
        # silently revert content the editor wrote on GitHub, which is exactly
        # what reconciliation exists to flag, not correct automatically.
        if existing.get("url"):
            frontmatter["url"] = existing["url"]
    else:
        value = form.get("url", "").strip()
        if value:
            frontmatter["url"] = value
        else:
            frontmatter.pop("url", None)
    for key in ("categories", "tags"):
        raw = form.get(key, "").strip()
        items = [item.strip() for item in raw.split(",") if item.strip()]
        if items:
            frontmatter[key] = items
        else:
            frontmatter.pop(key, None)
    feature = form.get("featureImage", "").strip()
    if feature:
        # shareImage is not an editable field on this page (it is a
        # dashboard-set passthrough key), so it drifts from a post's actual
        # feature image the moment this form changes it. Writing the same
        # value to both keeps them in step without exposing a second control.
        frontmatter["featureImage"] = feature
        frontmatter["shareImage"] = feature
    else:
        frontmatter.pop("featureImage", None)
        frontmatter.pop("shareImage", None)
    return frontmatter


def _build_announcements(form: dict[str, str]) -> dict[str, str]:
    """The three announcement textareas as a mapping (ADR 021).

    The edit page always submits all three fields, so the result always
    replaces the draft's mapping in full: a channel whose textarea is blank
    or whitespace is absent from it rather than stored as an empty string.
    The keep-what-is-there behaviour of an omitted `announcements` belongs to
    the raw `PUT /v1/drafts/{id}` payload, not to this form.
    """
    out = {}
    for channel in ANNOUNCEMENT_CHANNELS:
        text = _crlf_to_lf(form.get(f"announcement_{channel}", "")).strip()
        if text:
            out[channel] = text
    return out


@router.post("/content/drafts/{draft_id}/save", response_class=HTMLResponse)
async def draft_save(
    draft_id: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> HTMLResponse:
    form_data = await request.form()
    form = {key: str(value) for key, value in form_data.items()}
    base_version = int(form.get("base_version", "0") or "0")
    draft = services.store.get_draft(draft_id)
    frontmatter = _build_frontmatter(draft.frontmatter, form, draft.slug)
    body_text = _crlf_to_lf(form.get("body", ""))
    announcements = _build_announcements(form)
    try:
        with services.leases.writing(draft_id, consumer.name):
            services.store.save_draft(
                draft_id,
                consumer.name,
                base_version,
                frontmatter,
                body_text,
                announcements=announcements,
            )
    except ApiError as exc:
        # Only a stale base_version is the conflict this view exists for; a
        # draft with an open publish PR also saves as a 409
        # ("publish_pr_open", chronicle/api/store.py's save_draft), and a
        # round C5 review found that rendering the conflict page for that
        # case showed an empty diff summary against wording that claims
        # something changed underneath the visitor, which it did not.
        if exc.code != "stale_base_version":
            return _editor_response(
                services,
                draft_id,
                **page_chrome(request),
                viewer=consumer.name,
                notice=exc.message,
                notice_kind="error",
                status_code=exc.status_code,
            )
        current = services.store.get_draft(draft_id)
        # Recomputed fresh against the draft's actual current version rather
        # than trusting `exc.extra["diff_summary"]`: that value was computed
        # inside `save_draft`'s lock at the moment of the conflict, and a
        # review found that a second save landing between then and this
        # handler running could leave it describing an older version than
        # the one `current` (and the reloaded form) now shows.
        try:
            diff_summary = services.store.diff_between(draft_id, base_version, current.version_no)
        except ApiError:
            # base_version named no real version to begin with (0, or ahead
            # of everything): save_draft's own best-effort summary already
            # covers that case without raising.
            diff_summary = str(exc.extra.get("diff_summary", ""))
        attempted = {
            "frontmatter": frontmatter,
            "body": body_text,
            "base_version": base_version,
            # The raw values as posted (title, tags, summary...), which is what
            # `editor.js` keeps a backup's `fields` in, so a later Restore
            # brings them back as well as the body.
            "fields": {
                name: value
                for name, value in form.items()
                if name not in ("body", "base_version") and isinstance(value, str)
            },
        }
        html = tpl.conflict_page(_dump(current), attempted, diff_summary, **page_chrome(request))
        return HTMLResponse(html, status_code=409)
    return _editor_response(
        services,
        draft_id,
        **page_chrome(request),
        viewer=consumer.name,
        notice="saved",
        notice_kind="ok",
    )


@router.post("/content/drafts/{draft_id}/actions/{action}", response_class=HTMLResponse)
async def draft_action(
    draft_id: str,
    action: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> Any:
    form_data = await request.form()
    feedback = str(form_data.get("feedback") or "") or None
    try:
        # Staged: the editor offers Preview on a published post and Publish
        # on a draft with a current preview, and the store runs the steps
        # `transitions.plan_action` says make that legal (nothing decided here).
        # The click is held to the offer the page rendered for it, and that
        # check runs inside the store's lock (`guard`), on the draft as it is
        # then: `ui_actions.staged_refusal` reads the same state the page does.
        def guard(draft: Draft) -> str | None:
            return staged_refusal(
                draft.status,
                action,
                consumer.is_ui,
                republish=bool(draft.published),
                **_offer_state(
                    services.store, draft, services.store.last_run(draft.id, kind="preview")
                ),
            )

        services.store.act_on_draft_staged(
            draft_id, action, consumer.name, consumer.is_ui, feedback, guard=guard
        )
    except ApiError as exc:
        return _editor_response(
            services,
            draft_id,
            **page_chrome(request),
            viewer=consumer.name,
            notice=exc.message,
            notice_kind="error",
            status_code=exc.status_code,
        )
    raw_next = str(form_data.get("next") or "")
    target = (
        raw_next
        if raw_next.startswith("/content/drafts")
        and not raw_next.startswith("//")
        and "\r" not in raw_next
        and "\n" not in raw_next
        and "\\" not in raw_next
        else f"/content/drafts/{draft_id}"
    )
    return RedirectResponse(target, status_code=303)


@router.get("/content/drafts/{draft_id}/diff", response_class=HTMLResponse)
def draft_diff(
    draft_id: str,
    request: Request,
    from_: int = Query(0, alias="from"),
    to: int = 0,
    services: Services = Depends(get_services),
) -> HTMLResponse:
    diff_text = services.store.diff_between(draft_id, from_, to)
    return HTMLResponse(tpl.diff_page(draft_id, from_, to, diff_text, **page_chrome(request)))


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


@router.post("/content/drafts/{draft_id}/images", response_class=HTMLResponse)
async def draft_image_upload(
    draft_id: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
    file: UploadFile = File(...),
    role: str = Form("inline"),
) -> Any:
    """Upload and attach an image.

    A plain form post gets the editor page back, as ever. `editor.js` asks for
    `Accept: application/json` instead and gets what it needs to put the
    reference in the body without re-rendering anything: the attached image's
    stored `filename` (the reference is by filename, and a dedup can keep an
    earlier upload's name), the `markdown` to insert at the cursor (None for a
    `feature` image, which the body does not reference), and the `url` the live
    render loads the bytes from.
    """
    try:
        raw = _read_capped(file)
        record, created = services.store.put_and_attach_image(
            draft_id, raw, safe_upload_filename(file.filename or "upload", raw), role, consumer.name
        )
    except ApiError as exc:
        if _wants_json(request):
            return JSONResponse(
                {"ok": False, "code": exc.code, "message": exc.message},
                status_code=exc.status_code,
            )
        return _editor_response(
            services,
            draft_id,
            **page_chrome(request),
            viewer=consumer.name,
            notice=exc.message,
            notice_kind="error",
            status_code=exc.status_code,
        )
    if _wants_json(request):
        return JSONResponse(
            {
                "ok": True,
                "image_id": record.image_id,
                "filename": record.filename,
                "role": role,
                "created": created,
                "markdown": (
                    f"![{alt_text_for(record.filename)}]({record.filename})"
                    if role == "inline"
                    else None
                ),
                "url": tpl.image_url(draft_id, record.image_id),
            }
        )
    return _editor_response(services, draft_id, **page_chrome(request), viewer=consumer.name)


@router.get("/content/drafts/{draft_id}/images/{image_id}/file")
def draft_image_file(
    draft_id: str, image_id: str, services: Services = Depends(get_services)
) -> FileResponse:
    """The bytes of an image attached to this draft, for the editor's live
    render (the body refers to it by bare filename, which no page can load).
    Only an image the draft has attached, and only the four decoded types the
    store ever keeps (no SVG), served inline with no sniffing. `image_id` is
    the content's own sha256, so the bytes behind a given URL never change:
    the response is cacheable for the life of the browser session without a
    revalidation round trip."""
    draft = services.store.get_draft(draft_id)
    if not any(item.image_id == image_id for item in draft.images):
        raise ApiError(404, "image_not_attached", f"draft {draft_id} has no image {image_id}")
    record = services.store.get_image(image_id)
    return FileResponse(
        services.store.image_blob(image_id),
        media_type=record.mime,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "inline",
            "Cache-Control": "private, max-age=31536000, immutable",
        },
    )


@router.post("/content/drafts/{draft_id}/images/{image_id}/detach")
def draft_image_detach(
    draft_id: str,
    image_id: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> Any:
    try:
        services.store.detach_image(draft_id, image_id, consumer.name)
    except ApiError as exc:
        return _editor_response(
            services,
            draft_id,
            **page_chrome(request),
            viewer=consumer.name,
            notice=exc.message,
            notice_kind="error",
            status_code=exc.status_code,
        )
    return RedirectResponse(f"/content/drafts/{draft_id}", status_code=303)


@router.post("/content/drafts/{draft_id}/images/{image_id}/rename")
async def draft_image_rename(
    draft_id: str,
    image_id: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> Any:
    """Rename an attached image and rewrite body references.

    Returns JSON with the new filename, the rewritten body, and a URL for the
    renamed file when the client asks for ``Accept: application/json``.
    """
    from ..images import safe_upload_filename

    form = await request.form()
    raw_name = str(form.get("filename", ""))
    safe_name = safe_upload_filename(raw_name) if raw_name else ""
    if not safe_name:
        return JSONResponse(
            {"ok": False, "error": "image_rename_empty_name"},
            status_code=422,
        )
    try:
        with services.leases.writing(draft_id, consumer.name):
            draft = services.store.rename_image(draft_id, image_id, safe_name, consumer.name)
    except ApiError as exc:
        return JSONResponse(
            {"ok": False, "error": exc.code, "message": exc.message},
            status_code=exc.status_code,
        )
    return JSONResponse(
        {
            "ok": True,
            "filename": next(
                (img.filename for img in draft.images if img.image_id == image_id),
                draft.images[0].filename if draft.images else "",
            ),
            "body": draft.body,
            "image_url": tpl.image_url(draft_id, image_id),
        }
    )


# --- Draft status/lint -------------------------------------------------------


@router.get("/content/drafts/{draft_id}/lint")
def draft_lint(
    draft_id: str,
    services: Services = Depends(get_services),
) -> JSONResponse:
    """Return lint warnings for the draft, mainly dangling image references."""
    draft = services.store.get_draft(draft_id)
    warnings = services.store.lint_body_image_refs(draft_id, slug=draft.slug or "")
    return JSONResponse({"ok": True, "warnings": warnings})


# --- Preview tab ------------------------------------------------------------


def _wall_seconds(run: Any) -> float | None:
    if not run.started_at or not run.finished_at:
        return None
    started = datetime.fromisoformat(run.started_at)
    finished = datetime.fromisoformat(run.finished_at)
    return round((finished - started).total_seconds(), 2)


@router.get("/content/previews", response_class=HTMLResponse)
def preview_list(request: Request, services: Services = Depends(get_services)) -> HTMLResponse:
    store = services.store
    rows = []
    for draft in store.list_drafts():
        run = store.last_run(draft.id, kind="preview")
        if run is None or run.status != "succeeded":
            continue
        url = _preview_url(run)
        if not url:
            continue
        rows.append(
            {
                "draft_id": draft.id,
                "title": draft.title or "(untitled)",
                "preview_url": url,
                "post_url": store.resolve_run_post_url(run, draft),
                "built_at": run.finished_at,
                "wall_seconds": _wall_seconds(run),
                "toolchain_drift": run.toolchain_drift,
            }
        )
    return HTMLResponse(tpl.preview_list_page(rows, **page_chrome(request)))


@router.post("/content/previews/{draft_id}/rebuild", response_class=HTMLResponse)
def preview_rebuild(
    draft_id: str,
    request: Request,
    _origin: None = Depends(check_same_origin),
    consumer: Consumer = Depends(require_ui_consumer),
    services: Services = Depends(get_services),
) -> Any:
    try:
        services.store.act_on_draft(draft_id, "preview", consumer.name, consumer.is_ui)
    except ApiError as exc:
        # `tpl.page`'s own `notice` argument already escapes; the body here
        # must never repeat that message unescaped (a round C5 review found
        # this reflecting an unescaped draft_id straight back in the page).
        return HTMLResponse(
            tpl.page("Rebuild failed", "", **page_chrome(request), notice=exc.message),
            status_code=exc.status_code,
        )
    return RedirectResponse("/content/previews", status_code=303)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_log(
    run_id: str, request: Request, services: Services = Depends(get_services)
) -> HTMLResponse:
    run = services.store.get_run(run_id)
    log_text = services.store.run_log(run_id)
    try:
        draft = services.store.get_draft(run.draft_id)
    except ApiError:
        draft = None
    post_url = services.store.resolve_run_post_url(run, draft)
    return HTMLResponse(tpl.run_log_page(_dump(run), log_text, post_url, **page_chrome(request)))
