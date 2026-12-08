"""GitHubRepoOps.delete_ref against a real httpx.MockTransport (issue 60).

GitHub answers a delete of a ref that no longer exists with 422 and message
"Reference does not exist", not 404, so `delete_ref` must treat that specific
422 as success the same way it already treats 404, while any other 422
(a real conflict) still raises `delete_ref_failed`.
"""

from __future__ import annotations

import httpx

from chronicle.api.github_client import AppRepoOps, GitHubApiError, TestRepoOps


def _ops(transport: httpx.MockTransport) -> TestRepoOps:
    return TestRepoOps(
        owner="o",
        repo="r",
        api_base="https://api.github.com",
        transport=transport,
        static_token="tok",
    )


def test_delete_ref_treats_reference_does_not_exist_422_as_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "Reference does not exist"})

    ops = _ops(httpx.MockTransport(handler))

    ops.delete_ref("heads/post/some-slug")  # must not raise


def test_delete_ref_treats_404_as_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    ops = _ops(httpx.MockTransport(handler))

    ops.delete_ref("heads/post/some-slug")  # must not raise


def test_delete_ref_raises_on_a_different_422() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "Reference update failed"})

    ops = _ops(httpx.MockTransport(handler))

    try:
        ops.delete_ref("heads/post/some-slug")
    except GitHubApiError as exc:
        assert exc.error_class == "delete_ref_failed"
    else:
        raise AssertionError("expected delete_ref to raise on an unrelated 422")


def test_delete_ref_treats_a_non_json_422_body_as_a_real_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, content=b"not json")

    ops = _ops(httpx.MockTransport(handler))

    try:
        ops.delete_ref("heads/post/some-slug")
    except GitHubApiError as exc:
        assert exc.error_class == "delete_ref_failed"
    else:
        raise AssertionError("expected delete_ref to raise on a non-JSON 422 body")


def test_close_pull_patches_state_closed_for_both_repo_ops() -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        return httpx.Response(200, json={"number": 42, "state": "closed", "merged": False})

    transport = httpx.MockTransport(handler)
    test_ops = _ops(transport)
    app_ops = AppRepoOps(
        owner="o",
        repo="r",
        api_base="https://api.github.com",
        transport=transport,
        token_provider=lambda: "app-tok",
    )

    assert test_ops.close_pull(42)["state"] == "closed"
    assert app_ops.close_pull(42)["state"] == "closed"
    assert len(seen) == 2
    for method, path, body in seen:
        assert method == "PATCH"
        assert path == "/repos/o/r/pulls/42"
        assert b'"closed"' in body


def test_close_pull_raises_close_pull_failed_on_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "Pull request is already merged"})

    ops = _ops(httpx.MockTransport(handler))
    try:
        ops.close_pull(42)
    except GitHubApiError as exc:
        assert exc.error_class == "close_pull_failed"
    else:
        raise AssertionError("expected close_pull to raise on 422")
