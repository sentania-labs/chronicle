"""A fake `GitHubRepoOps`: in-memory state, records every call in order.

Used by the publisher, watcher, and reconciliation tests so the git data
API call sequence, PR idempotency, and merge/close handling can all be
asserted without an httpx transport or a real repository.
"""

from __future__ import annotations

from typing import Any


class FakeRepoOps:
    def __init__(self, default_branch: str = "main", *, strict_tree: bool = False) -> None:
        self.default_branch = default_branch
        self.strict_tree = strict_tree
        self.calls: list[str] = []
        self._counter = 0
        self.refs: dict[str, str] = {f"heads/{default_branch}": "base-commit-1"}
        self.commits: dict[str, dict[str, Any]] = {
            "base-commit-1": {"tree": {"sha": "base-tree-1"}}
        }
        self.trees: dict[str, list[dict[str, Any]]] = {"base-tree-1": []}
        self.blobs: dict[str, str] = {}
        # Paths currently present on `default_branch`, updated when `merge()`
        # lands a PR. When `strict_tree=True`, `create_tree` rejects any delete
        # entry (`sha=None`) whose path is not in `main_files`, matching the
        # GitHub git data API's 422 response.
        self.main_files: set[str] = set()
        # Test-only: what `get_contents` returns, keyed by path: a string is
        # a file's base64 `content`, a dict is returned as is (a submodule
        # entry, `{"type": "submodule", "sha": ...}`).
        self.contents: dict[str, Any] = {}
        self.pulls: dict[int, dict[str, Any]] = {}
        self._next_pr = 1
        # Test-only: name a call that should raise instead of succeeding,
        # so a publish run failure can be simulated without a real network.
        self.fail_on: str | None = None

    def _maybe_fail(self, call: str) -> None:
        if self.fail_on == call:
            from chronicle.api.github_client import GitHubApiError

            raise GitHubApiError("simulated_failure", f"simulated failure at {call}")

    def _sha(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    def get_ref(self, ref: str) -> dict[str, Any] | None:
        self.calls.append("get_ref")
        sha = self.refs.get(ref)
        return {"ref": f"refs/{ref}", "object": {"sha": sha}} if sha else None

    def create_ref(self, ref: str, sha: str) -> None:
        self.calls.append("create_ref")
        self.refs[ref] = sha

    def update_ref(self, ref: str, sha: str, force: bool = True) -> None:
        self.calls.append("update_ref")
        self.refs[ref] = sha

    def delete_ref(self, ref: str) -> None:
        self._maybe_fail("delete_ref")
        self.calls.append("delete_ref")
        self.refs.pop(ref, None)

    def get_commit(self, sha: str) -> dict[str, Any]:
        self.calls.append("get_commit")
        return self.commits[sha]

    def get_contents(self, path: str, ref: str) -> dict[str, Any] | None:
        self.calls.append("get_contents")
        found = self.contents.get(path)
        if isinstance(found, dict):
            return found
        if found is not None:
            return {"path": path, "content": found, "encoding": "base64"}
        return None

    def create_blob(self, content_b64: str) -> str:
        self._maybe_fail("create_blob")
        self.calls.append("create_blob")
        sha = self._sha("blob")
        self.blobs[sha] = content_b64
        return sha

    def create_tree(self, base_tree: str, entries: list[dict[str, Any]]) -> str:
        self._maybe_fail("create_tree")
        self.calls.append("create_tree")
        if self.strict_tree:
            for entry in entries:
                if entry.get("sha") is None and entry["path"] not in self.main_files:
                    from chronicle.api.github_client import GitHubApiError

                    raise GitHubApiError(
                        "create_tree_failed",
                        f"path {entry['path']!r} is not in base tree {base_tree}",
                    )
        sha = self._sha("tree")
        self.trees[sha] = entries
        return sha

    def create_commit(self, message: str, tree_sha: str, parents: list[str]) -> str:
        self.calls.append("create_commit")
        sha = self._sha("commit")
        self.commits[sha] = {"tree": {"sha": tree_sha}, "message": message, "parents": parents}
        return sha

    def create_pull(self, title: str, head: str, base: str, body: str) -> dict[str, Any]:
        self.calls.append("create_pull")
        number = self._next_pr
        self._next_pr += 1
        pr = {
            "number": number,
            "html_url": f"https://github.com/o/r/pull/{number}",
            "title": title,
            "head": {"ref": head},
            "base": {"ref": base},
            "body": body,
            "state": "open",
            "merged": False,
        }
        self.pulls[number] = pr
        return pr

    def get_pull(self, number: int) -> dict[str, Any]:
        self._maybe_fail("get_pull")
        self.calls.append("get_pull")
        return self.pulls[number]

    def list_open_pulls_by_head(self, head: str) -> list[dict[str, Any]]:
        self.calls.append("list_open_pulls_by_head")
        return [
            pr for pr in self.pulls.values() if pr["state"] == "open" and pr["head"]["ref"] == head
        ]

    def update_pull_body(self, number: int, body: str) -> dict[str, Any]:
        self.calls.append("update_pull_body")
        self.pulls[number]["body"] = body
        return self.pulls[number]

    def close_pull(self, number: int) -> dict[str, Any]:
        self._maybe_fail("close_pull")
        self.calls.append("close_pull")
        pr = self.pulls[number]
        if pr.get("merged"):
            from chronicle.api.github_client import GitHubApiError

            raise GitHubApiError("close_pull_failed", f"PR #{number} is already merged")
        pr["state"] = "closed"
        return pr

    # Test-only helpers, not part of GitHubRepoOps.

    def merge(self, number: int) -> None:
        pr = self.pulls[number]
        pr["state"] = "closed"
        pr["merged"] = True
        head_ref = f"heads/{pr['head']['ref']}"
        commit_sha = self.refs.get(head_ref)
        if commit_sha and commit_sha in self.commits:
            tree_sha = self.commits[commit_sha]["tree"]["sha"]
            for entry in self.trees.get(tree_sha, []):
                if entry.get("sha") is None:
                    self.main_files.discard(entry["path"])
                else:
                    self.main_files.add(entry["path"])

    def close_unmerged(self, number: int) -> None:
        self.pulls[number]["state"] = "closed"
        self.pulls[number]["merged"] = False
