# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""内层 git 规则与快照仓储测试：manifest、引用三方合并、保跟踪集、config 规范化与前置校验。"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from workflow_controller.core.workspace.inner_git import (
    ConflictKind,
    InnerGitConflictError,
    InnerGitState,
    InnerHead,
    InnerRef,
    canonical_inner_config,
    decode_manifest,
    encode_manifest,
    index_fingerprint,
    merge_inner_refs,
    tracked_removals,
)
from workflow_controller.core.workspace.repository import (
    WorkspaceRepository,
    WorkspaceRepositoryError,
    purge_git_locator_env,
)

from ._support import make_user_root, node_git

if TYPE_CHECKING:
    from pathlib import Path

# ── 纯规则 ──────────────────────────────────────────────────────


def test_manifest_roundtrip_and_version_check() -> None:
    state = InnerGitState(
        head=InnerHead(symref="refs/heads/main", commit="aaa"),
        refs=(
            InnerRef(name="refs/heads/main", object="aaa"),
            InnerRef(name="refs/tags/v1", object="tag1", peeled="aaa"),
        ),
        index_tree="tree1",
        unmerged=False,
    )
    assert decode_manifest(encode_manifest(state)) == state
    with pytest.raises(ValueError, match="不支持的内层快照 manifest 版本"):
        decode_manifest('{"version": 99, "head": {}, "refs": [], "index": {}}')


def test_merge_inner_refs_follows_the_rule_table() -> None:
    c1, c2, c3, c4 = "c1", "c2", "c3", "c4"
    base = {
        "refs/heads/main": InnerRef("refs/heads/main", c1),
        "refs/heads/keep": InnerRef("refs/heads/keep", c1),
        "refs/heads/drop": InnerRef("refs/heads/drop", c1),
        "refs/heads/ff": InnerRef("refs/heads/ff", c1),
        "refs/stash": InnerRef("refs/stash", "s1"),
    }
    root = {
        "refs/heads/main": InnerRef("refs/heads/main", c2),
        "refs/heads/keep": InnerRef("refs/heads/keep", c2),
        "refs/heads/drop": InnerRef("refs/heads/drop", c1),
        "refs/heads/ff": InnerRef("refs/heads/ff", c2),
        "refs/stash": InnerRef("refs/stash", "s1"),
    }
    writer = {
        "refs/heads/main": InnerRef("refs/heads/main", c1),  # 写者未改：跳过
        "refs/heads/keep": InnerRef("refs/heads/keep", c2),  # 等于 root：已包含
        "refs/heads/ff": InnerRef("refs/heads/ff", c3),  # 待核验祖先关系的 fast-forward 候选
        "refs/heads/new": InnerRef("refs/heads/new", c4),  # 双方都没有：新增
        "refs/stash": InnerRef("refs/stash", "s2"),  # 不跨作用域集成
    }
    merged = merge_inner_refs(base, root, writer)
    assert merged.updates == (InnerRef("refs/heads/new", c4),)
    assert merged.deletions == ("refs/heads/drop",)
    assert merged.ff_checks == (("refs/heads/ff", c2, c3),)


def test_merge_inner_refs_rejects_tag_moves_and_type_swaps() -> None:
    tag = "refs/tags/v1"
    with pytest.raises(InnerGitConflictError) as exc_moved:
        merge_inner_refs(
            {tag: InnerRef(tag, "t1", peeled="c1")},
            {tag: InnerRef(tag, "t1", peeled="c1")},
            {tag: InnerRef(tag, "t2", peeled="c2")},
        )
    assert exc_moved.value.kind is ConflictKind.INNER_REFS
    assert exc_moved.value.conflict_refs == (tag,)
    with pytest.raises(InnerGitConflictError) as exc_swapped:
        merge_inner_refs(
            {tag: InnerRef(tag, "c1")},
            {tag: InnerRef(tag, "c1")},
            {tag: InnerRef(tag, "t1", peeled="c1")},
        )
    assert exc_swapped.value.conflict_refs == (tag,)


def test_merge_inner_refs_rejects_deleting_a_ref_another_writer_moved() -> None:
    with pytest.raises(InnerGitConflictError) as exc:
        merge_inner_refs(
            {"refs/heads/dev": InnerRef("refs/heads/dev", "c1")},
            {"refs/heads/dev": InnerRef("refs/heads/dev", "c2")},
            {},
        )
    assert exc.value.conflict_refs == ("refs/heads/dev",)
    # 双方各自新建同名分支、指向不同提交同样冲突
    with pytest.raises(InnerGitConflictError) as exc_both:
        merge_inner_refs(
            {},
            {"refs/heads/feat": InnerRef("refs/heads/feat", "c1")},
            {"refs/heads/feat": InnerRef("refs/heads/feat", "c2")},
        )
    assert exc_both.value.conflict_refs == ("refs/heads/feat",)


def test_tracked_removals_keeps_untracked_paths_out_of_inner_tree() -> None:
    assert tracked_removals(["a.txt", "notes.md", "ignored.log"], ["a.txt"]) == frozenset(
        {"notes.md", "ignored.log"}
    )


def test_canonical_inner_config_drops_location_keys_and_credentials() -> None:
    cred_url = "https://" + "alice" + ":" + "secret" + "@example.com/repo.git"
    cfg = canonical_inner_config(
        [
            ("core.bare", "true"),
            ("core.worktree", "/elsewhere"),
            ("remote.origin.url", cred_url),
            ("user.name", "Alice"),
        ]
    )
    assert "bare" not in cfg
    assert "worktree" not in cfg
    assert "secret" not in cfg
    assert "https://example.com/repo.git" in cfg
    assert "name = Alice" in cfg
    assert "auto = 0" in cfg
    assert "autodetach = false" in cfg


def test_index_fingerprint_ignores_stat_cache_but_keeps_flags() -> None:
    def listing(ctime: str, flags: str) -> str:
        return (
            "100644 deadbeef 0\ta.txt\x00"
            f"  ctime: {ctime}\n  mtime: 1:1\n  dev: 1\tino: 1\n  uid: 1\tgid: 1\n"
            f"  size: 10\tflags: {flags}\n"
        )

    fresh = listing("1:1", "0")
    refreshed_by_status = listing("9:9", "0")
    assert index_fingerprint(fresh) == index_fingerprint(refreshed_by_status)
    entries, marked = index_fingerprint(listing("1:1", "8000"))
    assert entries == (("100644", "deadbeef", 0, "a.txt"),)
    assert marked == (("a.txt", True, False, False),)


def test_purge_git_locator_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_DIR", "/tmp/other")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/wt")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "KeepMe")
    removed = purge_git_locator_env()
    assert "GIT_DIR" in removed
    assert "GIT_WORK_TREE" in removed
    assert "GIT_DIR" not in os.environ
    assert os.environ["GIT_AUTHOR_NAME"] == "KeepMe"


# ── 前置校验与快照仓储 ──────────────────────────────────────────


def _committed_repo(root: Path) -> str:
    """带一次提交的用户仓，返回提交号。"""
    make_user_root(root)
    node_git(["init", "-q", "-b", "main"], root)
    node_git(["add", "-A"], root)
    node_git(["commit", "-qm", "initial"], root)
    return node_git(["rev-parse", "HEAD"], root).strip()


@pytest.mark.parametrize(
    ("shape", "reason"),
    [
        ("git-file", "linked worktree"),
        ("bare", "裸仓"),
        ("shallow", "浅克隆"),
        ("lfs", "LFS"),
        ("tracked-managed-path", "已跟踪"),
    ],
)
async def test_precheck_rejects_unsupported_repository_shapes(
    tmp_path: Path, shape: str, reason: str
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    if shape == "git-file":
        (root / ".git").write_text("gitdir: /somewhere\n", encoding="utf-8")
    elif shape == "bare":
        node_git(["init", "-q", "--bare", str(root / ".git")], root)
    else:
        _committed_repo(root)
        if shape == "shallow":
            (root / ".git" / "shallow").write_text("0" * 40 + "\n", encoding="utf-8")
        elif shape == "lfs":
            (root / ".git" / "lfs").mkdir()
        else:
            (root / ".workflow-controller").mkdir()
            (root / ".workflow-controller" / "x.txt").write_text("hi\n", encoding="utf-8")
            node_git(["add", "-f", ".workflow-controller/x.txt"], root)
            node_git(["commit", "-qm", "track managed path"], root)
    with pytest.raises(WorkspaceRepositoryError, match=reason):
        await WorkspaceRepository(root, "run1").inner.precheck()


async def test_inner_store_roundtrips_history_refs_hooks_and_index(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    c1 = _committed_repo(root)
    node_git(["branch", "feature"], root)
    node_git(["tag", "-a", "v1", "-m", "release 1"], root)
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)

    repository = WorkspaceRepository(root, "run1")
    await repository.inner.precheck()
    refs = await repository.import_baseline(writer_local_pathspecs=(), mirror_inner_git=False)
    baseline = await repository.inner.import_baseline(integration_head=refs.integration_head)
    workspace = await repository.create_scope_workspace(
        "node-a", base_commit=refs.integration_head, inner_snapshot=baseline
    )

    # 恢复出的节点仓带原历史、分支、注释标签与可执行 hook
    assert node_git(["rev-parse", "HEAD"], workspace.path).strip() == c1
    assert node_git(["branch", "--format=%(refname:short)"], workspace.path).split() == [
        "feature",
        "main",
    ]
    assert node_git(["rev-parse", "v1^{commit}"], workspace.path).strip() == c1
    assert (workspace.path / ".git" / "hooks" / "pre-commit").stat().st_mode & 0o111

    # 节点提交后捕获的快照记下新 HEAD；基线快照仍是原 HEAD
    (workspace.path / "dev.txt").write_text("from dev\n", encoding="utf-8")
    node_git(["add", "dev.txt"], workspace.path)
    node_git(["commit", "-qm", "dev work"], workspace.path)
    snapshot = await repository.inner.capture(
        workspace.path / ".git", work_tree=workspace.path, label="node-a terminal"
    )
    assert (await repository.inner.manifest(snapshot)).head == InnerHead(
        symref="refs/heads/main", commit=node_git(["rev-parse", "HEAD"], workspace.path).strip()
    )
    assert (await repository.inner.manifest(baseline)).head.commit == c1


async def test_inner_store_handles_absent_and_detached_baseline_head(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    make_user_root(plain)
    repository = WorkspaceRepository(plain, "run1")
    await repository.inner.precheck()
    refs = await repository.import_baseline(writer_local_pathspecs=(), mirror_inner_git=False)
    baseline = await repository.inner.import_baseline(integration_head=refs.integration_head)
    assert (await repository.inner.manifest(baseline)).head == InnerHead(symref=None, commit=None)

    detached = tmp_path / "detached"
    detached.mkdir()
    c1 = _committed_repo(detached)
    node_git(["checkout", "-q", "--detach", c1], detached)
    repository = WorkspaceRepository(detached, "run1")
    refs = await repository.import_baseline(writer_local_pathspecs=(), mirror_inner_git=False)
    baseline = await repository.inner.import_baseline(integration_head=refs.integration_head)
    assert (await repository.inner.manifest(baseline)).head == InnerHead(symref=None, commit=c1)
    assert await repository.resolve_ref("refs/inner-git/line/head") == c1
