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

"""内层 git 托管的编排直测：节点用原项目 git、集成带内层历史、回滚双线回退、发布与导出。

现场是带历史的用户仓；节点在自己的工作区里真实执行 git。断言落在节点视角
（`git log` / `git status`）与外层私有仓的引用两条线上。
"""

from __future__ import annotations

import os
import shutil
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING

from workflow_controller.core.workspace.actions import (
    AbandonScope,
    IntegrateScope,
    PrepareScopeWorkspace,
    ScopeIntegrated,
    ScopeIntegrationRejected,
    ScopeWorkspaceSpec,
)
from workflow_controller.core.workspace.inner_git import (
    INNER_LINE_REF,
    PUBLISH_PENDING,
    PUBLISH_PUBLISHED,
    PUBLISH_SKIPPED,
)
from workflow_controller.core.workspace.manager import RetractTarget, WorkspaceManager
from workflow_controller.core.workspace.scope_tree import ScopeKind, ScopeState

from ._support import build_workspace, node_git, run_git

if TYPE_CHECKING:
    from workflow_controller.core.workspace.actions import ScopeWorkspacePrepared
    from workflow_controller.core.workspace.repository import WorkspaceRepository

_ROOT_SCOPE = "run-1-root"
_op_seq = count()


def _write(workspace: Path, files: dict[str, str]) -> None:
    """在工作区里写一批文件（自动建父目录）。"""
    for relative, text in files.items():
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _commit(workspace: Path, files: dict[str, str], message: str) -> str:
    """节点视角的一次提交：写文件、暂存这些文件、提交，返回提交号。"""
    _write(workspace, files)
    node_git(["add", "--", *files], workspace)
    node_git(["commit", "-qm", message], workspace)
    return node_git(["rev-parse", "HEAD"], workspace).strip()


async def _prepare(manager: WorkspaceManager, key: str) -> ScopeWorkspacePrepared:
    """在集成根下建一个节点工作区。"""
    return await manager.prepare_scope_workspace(
        PrepareScopeWorkspace(
            parent_scope_id=_ROOT_SCOPE,
            scope_key=key,
            spec=ScopeWorkspaceSpec(scope_kind=ScopeKind.MAIN_WRITER),
            client_op_id=f"prepare-{next(_op_seq)}",
        )
    )


async def _integrate(
    manager: WorkspaceManager, key: str
) -> ScopeIntegrated | ScopeIntegrationRejected:
    """先落终态（内层快照在终态捕获）再集成，回传集成结果。"""
    await manager.commit_scope_terminal(key)
    return await manager.integrate_scope(
        IntegrateScope(scope_id=key, receipt="verified", client_op_id=f"integrate-{next(_op_seq)}")
    )


async def _integrated(manager: WorkspaceManager, key: str) -> ScopeIntegrated:
    """集成并断言成功。"""
    outcome = await _integrate(manager, key)
    assert isinstance(outcome, ScopeIntegrated)
    return outcome


async def _rejection(manager: WorkspaceManager, key: str) -> ScopeIntegrationRejected:
    """集成并断言被拒，回传拒绝 payload。"""
    outcome = await _integrate(manager, key)
    assert isinstance(outcome, ScopeIntegrationRejected)
    return outcome


async def _inner_facts(repository: WorkspaceRepository) -> tuple[str | None, dict[str, str]]:
    """内层侧的事实：内层线头与全部根引用（零改动断言用）。"""
    return await repository.resolve_ref(INNER_LINE_REF), {
        name: ref.object for name, ref in (await repository.inner.root_refs()).items()
    }


def inner_point_of(outer_head: str) -> str:
    """外层线头对应的线点快照引用名。"""
    return f"refs/inner-git/line/points/{outer_head}"


def _subjects(workspace: Path, limit: int = 6) -> list[str]:
    """节点视角最近若干条提交的标题（按拓扑序，并行历史的次序稳定）。"""
    return node_git(["log", "--topo-order", f"-{limit}", "--format=%s"], workspace).splitlines()


# ── 节点用原项目 git ────────────────────────────────────────────


async def test_node_sees_user_history_with_baseline_consistent_status(tmp_path: Path) -> None:
    """节点工作区里原项目历史可用，git status 与用户仓基线一致：未跟踪的仍未跟踪。"""
    root, _repository, manager = build_workspace(tmp_path, inner_git=True)
    baseline_status = node_git(["status", "--porcelain"], root).splitlines()
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    workspace = Path((await _prepare(manager, "node-a")).workspace_path)

    assert node_git(["log", "--format=%H %an %s"], workspace) == node_git(
        ["log", "--format=%H %an %s"], root
    )
    assert node_git(["branch", "--format=%(refname:short)"], workspace).split() == [
        "feature",
        "main",
    ]
    assert (
        node_git(
            ["for-each-ref", "refs/tags/v1", "--format=%(objecttype) %(contents:subject)"],
            workspace,
        ).strip()
        == "tag release 1"
    )
    assert "summary c1: design" in node_git(
        ["blame", "--line-porcelain", "design/base.md"], workspace
    )
    # 未跟踪的仍未跟踪；用户仓在运行期间零修改
    assert node_git(["status", "--porcelain"], workspace).splitlines() == baseline_status


async def test_node_commit_reaches_downstream_and_tracking_set_is_preserved(
    tmp_path: Path,
) -> None:
    """节点提交保留作者与信息，下游 git log 见原提交与集成提交；保跟踪集不改变未跟踪状态。"""
    _root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    workspace = Path((await _prepare(manager, "node-dev")).workspace_path)
    node_git(["checkout", "-q", "-b", "dev"], workspace)
    dev_commit = _commit(workspace, {"design/a.md": "from-dev\n"}, "dev: add design\n\nbody")
    # 节点新建但没提交、也没被忽略的文件：随集成进内层历史
    _write(workspace, {"artifact/o": "o\n"})
    await _integrated(manager, "node-dev")

    downstream = Path((await _prepare(manager, "node-test")).workspace_path)
    merge = node_git(["log", "-1", "--format=%H|%P|%an|%s"], downstream).strip().split("|")
    dev = node_git(["log", "-1", "--format=%H|%an|%s", dev_commit], downstream).strip().split("|")
    assert dev == [dev_commit, "node-agent", "dev: add design"]
    assert merge[1].split()[1] == dev_commit  # 原提交是集成提交的第二父
    assert merge[2:] == ["workflow-controller-workspace", "integrate node-dev"]
    assert merge[0] == await repository.resolve_ref(INNER_LINE_REF)

    # 下游工作区 git status 干净；节点新建文件已跟踪；用户已跟踪的日志保持跟踪
    assert node_git(["status", "--porcelain"], downstream).splitlines() == ["?? notes.md"]
    assert node_git(["ls-files"], downstream).splitlines() == [
        ".gitignore",
        "artifact/o",
        "design/a.md",
        "design/base.md",
        "run.log",
    ]


async def test_parallel_commits_on_root_head_branch_are_merged(tmp_path: Path) -> None:
    """并行节点都在根 HEAD 所在分支上提交：两个原提交都保留，内层线以集成合并提交收束。"""
    root, repository, manager = build_workspace(tmp_path, inner_git=True)
    user_head = node_git(["rev-parse", "HEAD"], root).strip()
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    baseline_refs = (await _inner_facts(repository))[1]
    ws_a = Path((await _prepare(manager, "node-a")).workspace_path)
    ws_b = Path((await _prepare(manager, "node-b")).workspace_path)
    a_commit = _commit(ws_a, {"design/a.md": "from-a\n"}, "a")
    b_commit = _commit(ws_b, {"design/b.md": "from-b\n"}, "b")

    await _integrated(manager, "node-a")
    line_after_a = await repository.resolve_ref(INNER_LINE_REF)
    await _integrated(manager, "node-b")

    downstream = Path((await _prepare(manager, "node-c")).workspace_path)
    # --topo-order 不交错并列的历史：先是后集成者一侧，再是先集成者一侧
    assert _subjects(downstream, 4) == ["integrate node-b", "b", "integrate node-a", "a"]
    line = node_git(["rev-parse", "HEAD"], downstream).strip()
    assert line == await repository.resolve_ref(INNER_LINE_REF)
    assert node_git(["rev-parse", "HEAD^1", "HEAD^2"], downstream).split() == [
        line_after_a,
        b_commit,
    ]
    assert node_git(["rev-parse", "HEAD^1^1", "HEAD^1^2"], downstream).split() == [
        user_head,
        a_commit,
    ]
    assert node_git(["status", "--porcelain"], downstream).splitlines() == ["?? notes.md"]
    # 根引用：HEAD 所在分支推进到线头，其余引用原样（并行的两次提交没有造出新分支）
    assert (await _inner_facts(repository))[1] == {**baseline_refs, "refs/heads/main": line}
    assert node_git(["rev-parse", "HEAD^1^1"], downstream).strip() == user_head


async def test_uncommitted_changes_enter_inner_history_and_empty_integration_keeps_line(
    tmp_path: Path,
) -> None:
    """文件变了但节点没提交：集成提交把它带进内层历史；外层线不动的集成内层线也不动。"""
    _root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    baseline_line = await repository.resolve_ref(INNER_LINE_REF)

    ws_a = Path((await _prepare(manager, "node-a")).workspace_path)
    _write(ws_a, {"design/a.md": "from-a\n"})
    await _integrated(manager, "node-a")
    line = await repository.resolve_ref(INNER_LINE_REF)
    assert run_git(["log", "-1", "--format=%P|%s", line], repository.repo_dir).strip().split(
        "|"
    ) == [
        baseline_line,
        "integrate node-a",
    ]
    assert "design/a.md" in run_git(["ls-tree", "-r", "--name-only", line], repository.repo_dir)

    # 空集成：只改自建路径，外层线不动，内层线与根引用都不动
    ws_b = Path((await _prepare(manager, "node-b")).workspace_path)
    _write(ws_b, {"run.log": "writer-log\n"})
    outer_head = await manager.current_integration_head()
    facts = await _inner_facts(repository)
    await _integrated(manager, "node-b")
    assert await manager.current_integration_head() == outer_head
    assert await _inner_facts(repository) == facts


async def test_scope_commits_use_their_own_index_and_leave_root_index_untouched(
    tmp_path: Path,
) -> None:
    """作用域的外层提交走独立索引：根检出的共享索引不被触碰，并行作用域不争抢同一份索引。"""
    _root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws_a = Path((await _prepare(manager, "node-a")).workspace_path)
    scope_index = repository.scope_index_file_for(ws_a)
    root_index = repository.repo_dir / "index"
    assert scope_index.is_file()
    root_index_before = root_index.read_bytes()

    _commit(ws_a, {"design/a.md": "from-a\n"}, "a")
    _write(ws_a, {"design/uncommitted.txt": "dirty\n"})
    await manager.commit_scope_terminal("node-a")

    assert root_index.read_bytes() == root_index_before
    outer_env = {
        **os.environ,
        "GIT_DIR": str(repository.repo_dir),
        "GIT_INDEX_FILE": str(scope_index),
    }
    assert (
        "design/uncommitted.txt"
        in run_git(["ls-files", "--", "design"], repository.repo_dir, env=outer_env).splitlines()
    )


# ── 内层冲突零改动 ──────────────────────────────────────────────


async def test_history_without_common_ancestor_is_rejected_without_changes(
    tmp_path: Path,
) -> None:
    """节点丢弃原历史另起炉灶：与托管内层线无共同祖先，拒绝且两条线零变化。"""
    _root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws_a = Path((await _prepare(manager, "node-a")).workspace_path)
    ws_b = Path((await _prepare(manager, "node-b")).workspace_path)
    _commit(ws_a, {"design/a.md": "from-a\n"}, "a")
    shutil.rmtree(ws_b / ".git")
    node_git(["init", "-q", "-b", "main"], ws_b)
    _commit(ws_b, {"design/b.md": "from-b\n"}, "b: unrelated history")

    await _integrated(manager, "node-a")
    before = (await manager.current_integration_head(), *(await _inner_facts(repository)))
    rejected = await _rejection(manager, "node-b")

    assert rejected.conflict.conflict_kind == "inner_git_history"
    assert rejected.conflict.conflict_refs == ()
    assert (await manager.current_integration_head(), *(await _inner_facts(repository))) == before
    assert (await manager.get_scope("node-b")).state is ScopeState.CONFLICTED  # type: ignore[union-attr]


async def test_same_named_branch_must_be_fast_forward(tmp_path: Path) -> None:
    """同名分支分叉拒绝（inner_git_refs）；基于新线头建区的后续写者 fast-forward 放行。"""
    _root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws_a = Path((await _prepare(manager, "node-a")).workspace_path)
    ws_b = Path((await _prepare(manager, "node-b")).workspace_path)
    for ws in (ws_a, ws_b):
        node_git(["checkout", "-q", "feature"], ws)
    _commit(ws_a, {"design/a.md": "from-a\n"}, "a")
    _commit(ws_b, {"design/b.md": "from-b\n"}, "b")

    await _integrated(manager, "node-a")
    before = (
        await manager.current_integration_head(),
        *(await _inner_facts(repository)),
    )
    rejected = await _rejection(manager, "node-b")
    assert rejected.conflict.conflict_kind == "inner_git_refs"
    assert rejected.conflict.conflict_refs == ("refs/heads/feature",)
    assert (await manager.current_integration_head(), *(await _inner_facts(repository))) == before

    # 新线头建区的写者在 feature 上接着提交：是根引用的后代，fast-forward 放行
    ws_c = Path((await _prepare(manager, "node-c")).workspace_path)
    node_git(["checkout", "-q", "feature"], ws_c)
    c_commit = _commit(ws_c, {"design/c.md": "from-c\n"}, "c")
    await _integrated(manager, "node-c")
    assert (await _inner_facts(repository))[1]["refs/heads/feature"] == c_commit


async def test_moved_tag_is_rejected_without_changes(tmp_path: Path) -> None:
    """节点移动已有注释标签：tag 不可移动，拒绝且两条线零变化。"""
    _root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws = Path((await _prepare(manager, "node-tagger")).workspace_path)
    _commit(ws, {"design/t.md": "from-t\n"}, "t")
    node_git(["tag", "-f", "-a", "v1", "-m", "moved", "HEAD"], ws)
    before = await _inner_facts(repository)
    outer_head = await manager.current_integration_head()

    rejected = await _rejection(manager, "node-tagger")

    assert rejected.conflict.conflict_kind == "inner_git_refs"
    assert rejected.conflict.conflict_refs == ("refs/tags/v1",)
    assert await _inner_facts(repository) == before
    assert await manager.current_integration_head() == outer_head


async def test_unmerged_index_is_rejected(tmp_path: Path) -> None:
    """节点留下未解决的合并冲突：暂存区有未合并条目，拒绝集成。"""
    _root, _repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws = Path((await _prepare(manager, "node-merge")).workspace_path)
    node_git(["checkout", "-q", "-b", "side"], ws)
    _commit(ws, {"design/base.md": "side\n"}, "side")
    node_git(["checkout", "-q", "main"], ws)
    _commit(ws, {"design/base.md": "mainline\n"}, "mainline")
    node_git(["merge", "side"], ws, check=False)  # 冲突：index 留下 stage 1/2/3

    rejected = await _rejection(manager, "node-merge")

    assert rejected.conflict.conflict_kind == "inner_git_index"


async def test_nested_repository_created_by_node_is_rejected(tmp_path: Path) -> None:
    """节点在工作区里新建嵌套仓并提交：外层索引落成 gitlink，拒绝并点名路径。"""
    _root, _repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws = Path((await _prepare(manager, "node-nest")).workspace_path)
    nested = ws / "nested"
    nested.mkdir()
    node_git(["init", "-q", "-b", "main"], nested)
    (nested / "f").write_text("f\n", encoding="utf-8")
    node_git(["add", "f"], nested)
    node_git(["commit", "-qm", "nested"], nested)
    node_git(["add", "nested"], ws)
    node_git(["commit", "-qm", "add nested"], ws)

    rejected = await _rejection(manager, "node-nest")

    assert rejected.conflict.conflict_kind == "inner_git_nested"
    assert rejected.conflict.conflict_paths == ("nested",)


# ── 回滚 ────────────────────────────────────────────────────────


async def test_unmerged_rollback_backups_inner_state_and_rebuilds_on_latest_head(
    tmp_path: Path,
) -> None:
    """未合并回滚：被撤销的提交在备份引用下可找回，新 attempt 的内层仓与兄弟集成后的基线一致。"""
    _root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws_a = Path((await _prepare(manager, "node-a")).workspace_path)
    ws_sib = Path((await _prepare(manager, "node-sib")).workspace_path)
    a_commit = _commit(ws_a, {"design/a.md": "from-a\n"}, "a: to be revoked")
    _commit(ws_sib, {"design/sib.md": "from-sib\n"}, "sib")
    await _integrated(manager, "node-sib")

    abandoned = await manager.abandon_scope(
        AbandonScope(scope_id="node-a", expected_scope_epoch=1, client_op_id="rb-abandon-1")
    )

    [backup] = abandoned.inner_git_backups
    assert (backup.scope_id, backup.scope_epoch) == ("node-a", 2)
    assert abandoned.new_scope_epoch == 2
    snapshot = await repository.resolve_ref(backup.backup_ref)
    assert snapshot is not None
    assert (await repository.inner.manifest(snapshot)).head.commit == a_commit
    assert run_git(["cat-file", "-t", a_commit], repository.repo_dir).strip() == "commit"
    assert await repository.resolve_ref(backup.workspace_backup_ref) is not None
    assert not ws_a.exists()

    rebuilt = Path((await _prepare(manager, "node-a")).workspace_path)
    assert _subjects(rebuilt, 3) == ["integrate node-sib", "sib", "c2: track run.log"]
    assert a_commit not in node_git(["log", "--format=%H"], rebuilt)
    assert node_git(["status", "--porcelain"], rebuilt).splitlines() == ["?? notes.md"]


async def test_merged_rollback_retracts_both_lines_and_replays_preserved_writer(
    tmp_path: Path,
) -> None:
    """已合并回滚：外层与内层线头同时回退，保留者原提交不变并被重放，被失效线段可从备份找回。"""
    root, repository, manager = build_workspace(tmp_path, inner_git=True)
    user_head = node_git(["rev-parse", "HEAD"], root).strip()
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    prepared_a = await _prepare(manager, "node-a")
    ws_a = Path(prepared_a.workspace_path)
    ws_b = Path((await _prepare(manager, "node-b")).workspace_path)
    a_commit = _commit(ws_a, {"design/a.md": "from-a\n"}, "a")
    b_commit = _commit(ws_b, {"design/b.md": "from-b\n"}, "b")
    await _integrated(manager, "node-a")
    await _integrated(manager, "node-b")
    ws_c = Path((await _prepare(manager, "node-c")).workspace_path)
    c_commit = _commit(ws_c, {"design/c.md": "from-c\n"}, "c")
    await _integrated(manager, "node-c")
    line_before = await repository.resolve_ref(INNER_LINE_REF)

    retracted = await manager.retract_integration_line(
        targets=(RetractTarget(scope_id="node-a", base_commit=prepared_a.integration_base_commit),),
        expected_root_epoch=1,
        client_op_id="rb-retract-1",
    )

    # 失效集 = 目标 + 基线谱系含目标的下游；兄弟基线不含目标，保留并按原集成序重放
    assert retracted.invalidated == (("node-a", 2), ("node-c", 2))
    assert retracted.preserved == ("node-b",)
    assert retracted.new_root_epoch == 2
    outer_head = await manager.current_integration_head()
    assert run_git(["log", "-1", "--format=%s", outer_head], repository.repo_dir).strip() == (
        "integrate node-b"
    )
    # 内层线头随之回退到重放 b 的集成提交：父集合 = 回退点的线头 + b 的原提交
    inner_head = await repository.resolve_ref(INNER_LINE_REF)
    assert run_git(["log", "-1", "--format=%P", inner_head], repository.repo_dir).split() == [
        user_head,
        b_commit,
    ]
    assert inner_head != line_before
    line_backup = retracted.inner_git_backups[0]
    assert line_backup.scope_id == _ROOT_SCOPE
    backed_up = await repository.resolve_ref(line_backup.backup_ref)
    assert (await repository.inner.manifest(backed_up)).head.commit == line_before  # type: ignore[arg-type]
    assert await repository.resolve_ref(line_backup.workspace_backup_ref) is not None

    # 重建的目标作用域：历史里有 b、没有 a 与 c；工作区干净
    rebuilt = Path((await _prepare(manager, "node-a")).workspace_path)
    assert _subjects(rebuilt, 4) == ["integrate node-b", "b", "c2: track run.log", "c1: design"]
    for revoked in (a_commit, c_commit):
        assert revoked not in node_git(["log", "--format=%H"], rebuilt)
    assert node_git(["status", "--porcelain"], rebuilt).splitlines() == ["?? notes.md"]


async def test_merged_rollback_without_preserved_writers_returns_to_baseline_point(
    tmp_path: Path,
) -> None:
    """没有保留者的已合并回滚：两条线都回到建区基线的线点，根内层引用回到基线。"""
    root, repository, manager = build_workspace(tmp_path, inner_git=True)
    user_head = node_git(["rev-parse", "HEAD"], root).strip()
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    baseline_facts = await _inner_facts(repository)
    prepared_a = await _prepare(manager, "node-a")
    ws_a = Path(prepared_a.workspace_path)
    a_commit = _commit(ws_a, {"design/a.md": "from-a\n"}, "a")
    node_git(["branch", "a-side", "HEAD"], ws_a)  # 节点新建的分支随集成进入根引用
    await _integrated(manager, "node-a")
    assert (await _inner_facts(repository))[1]["refs/heads/a-side"] == a_commit

    retracted = await manager.retract_integration_line(
        targets=(RetractTarget(scope_id="node-a", base_commit=prepared_a.integration_base_commit),),
        expected_root_epoch=1,
        client_op_id="rb-retract-2",
    )

    assert retracted.invalidated == (("node-a", 2),)
    assert retracted.preserved == ()
    assert retracted.new_root_head == prepared_a.integration_base_commit
    assert retracted.new_root_epoch == 2
    assert await _inner_facts(repository) == baseline_facts
    assert (
        await repository.resolve_ref(inner_point_of(prepared_a.integration_base_commit)) is not None
    )
    backed_up = await repository.resolve_ref(retracted.inner_git_backups[0].backup_ref)
    assert (await repository.inner.manifest(backed_up)).head.commit != user_head  # type: ignore[arg-type]
    rebuilt = Path((await _prepare(manager, "node-a")).workspace_path)
    assert node_git(["rev-parse", "HEAD"], rebuilt).strip() == user_head
    assert a_commit not in node_git(["log", "--format=%H"], rebuilt)


async def test_merged_rollback_of_empty_integration_leaves_both_lines_in_place(
    tmp_path: Path,
) -> None:
    """通过但没改文件的作用域回退：线不动、根代次不推进，只废弃换代。"""
    _root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    prepared = await _prepare(manager, "node-empty")
    await _integrated(manager, "node-empty")
    before = (await manager.current_integration_head(), *(await _inner_facts(repository)))

    retracted = await manager.retract_integration_line(
        targets=(
            RetractTarget(scope_id="node-empty", base_commit=prepared.integration_base_commit),
        ),
        expected_root_epoch=1,
        client_op_id="rb-retract-3",
    )

    assert retracted.invalidated == (("node-empty", 2),)
    assert retracted.new_root_epoch == 1
    # 线没动：没有线段备份，只有失效作用域自己的备份
    assert [backup.scope_id for backup in retracted.inner_git_backups] == ["node-empty"]
    assert (await manager.current_integration_head(), *(await _inner_facts(repository))) == before


# ── 运行结束发布与导出 ──────────────────────────────────────────


async def _run_with_dev_commit(
    tmp_path: Path,
) -> tuple[Path, WorkspaceRepository, WorkspaceManager, str]:
    """跑通「节点提交并集成」的最小现场，返回用户仓目录、私有仓、管理器与节点提交号。"""
    root, repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws = Path((await _prepare(manager, "node-dev")).workspace_path)
    commit = _commit(ws, {"design/a.md": "from-dev\n"}, "dev: add design")
    _write(ws, {"artifact/o": "o\n"})
    await _integrated(manager, "node-dev")
    return root, repository, manager, commit


async def test_publish_writes_managed_history_to_untouched_user_repo(tmp_path: Path) -> None:
    """用户仓未漂移：发布后用户 HEAD 即托管内层线头，暂存区对齐、工作区文件不动。"""
    root, repository, manager, _dev_commit = await _run_with_dev_commit(tmp_path)
    user_index_before = (root / ".git" / "index").read_bytes()
    node_git(["status"], root)  # 用户只刷新 stat 缓存：不算漂移

    outcome = await manager.publish_inner_git(reason="run_completed")

    assert outcome.status == PUBLISH_PUBLISHED
    assert outcome.published_at is not None
    line = await repository.resolve_ref(INNER_LINE_REF)
    assert outcome.target_head == line == node_git(["rev-parse", "HEAD"], root).strip()
    assert node_git(["symbolic-ref", "HEAD"], root).strip() == "refs/heads/main"
    assert node_git(["log", "--topo-order", "-2", "--format=%s"], root).splitlines() == [
        "integrate node-dev",
        "dev: add design",
    ]
    assert node_git(["ls-files"], root).splitlines() == [
        ".gitignore",
        "artifact/o",
        "design/a.md",
        "design/base.md",
        "run.log",
    ]
    assert (root / ".git" / "index").read_bytes() != user_index_before
    # 同目标重入：已发布的操作直接返回原结果，不重复写用户仓
    again = await manager.publish_inner_git(reason="run_completed")
    assert (again.status, again.published_at) == (PUBLISH_PUBLISHED, outcome.published_at)


async def test_publish_is_pending_when_user_repo_drifted(tmp_path: Path) -> None:
    """运行期间用户自己提交：发布置 pending 并点名漂移引用，用户仓原样保留。"""
    root, _repository, manager, _commit_id = await _run_with_dev_commit(tmp_path)
    node_git(["commit", "-q", "--allow-empty", "-m", "user work"], root)
    user_head = node_git(["rev-parse", "HEAD"], root).strip()

    outcome = await manager.publish_inner_git(reason="run_completed")

    assert outcome.status == PUBLISH_PENDING
    assert outcome.conflict_refs == ("HEAD", "refs/heads/main")
    assert node_git(["rev-parse", "HEAD"], root).strip() == user_head
    assert node_git(["log", "-1", "--format=%s"], root).strip() == "user work"


async def test_publish_is_pending_when_user_staged_a_file(tmp_path: Path) -> None:
    """运行期间用户改了暂存区：发布置 pending 并点名 index。"""
    root, _repository, manager, _commit_id = await _run_with_dev_commit(tmp_path)
    node_git(["add", "notes.md"], root)

    outcome = await manager.publish_inner_git(reason="run_completed")

    assert outcome.status == PUBLISH_PENDING
    assert outcome.conflict_refs == ("index",)


async def test_publish_is_pending_when_root_checkout_is_dirty(tmp_path: Path) -> None:
    """根检出有未落账的新文件：发布置 pending，不把半截现场写进用户仓。"""
    root, _repository, manager, _commit_id = await _run_with_dev_commit(tmp_path)
    (root / "design" / "late.md").write_text("late\n", encoding="utf-8")
    user_head = node_git(["rev-parse", "HEAD"], root).strip()

    outcome = await manager.publish_inner_git(reason="run_completed")

    assert (outcome.status, outcome.reason) == (PUBLISH_PENDING, "root_checkout_dirty")
    assert node_git(["rev-parse", "HEAD"], root).strip() == user_head


async def test_publish_is_skipped_when_run_never_produced_inner_history(tmp_path: Path) -> None:
    """基线没有 .git 且整轮无人提交：发布跳过，不在用户目录初始化仓库。"""
    root, _repository, manager = build_workspace(tmp_path, inner_git=True)
    shutil.rmtree(root / ".git")
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    ws = Path((await _prepare(manager, "node-a")).workspace_path)
    _write(ws, {"design/a.md": "from-a\n"})
    await _integrated(manager, "node-a")

    outcome = await manager.publish_inner_git(reason="run_completed")

    assert (outcome.status, outcome.target_head) == (PUBLISH_SKIPPED, None)
    assert not (root / ".git").exists()


async def test_export_bundle_falls_back_to_full_bundle_when_nothing_is_new(tmp_path: Path) -> None:
    """尚无新对象的托管历史导不出增量包：退回完整包，空仓也能从中取回基线历史。"""
    _root, _repository, manager = build_workspace(tmp_path, inner_git=True)
    await manager.initialize_root(scope_id=_ROOT_SCOPE)
    bundle = tmp_path / "full.bundle"

    await manager.export_inner_git_bundle(bundle)

    empty = tmp_path / "empty"
    empty.mkdir()
    node_git(["init", "-q", "-b", "main"], empty)
    node_git(["fetch", "-q", str(bundle), f"{INNER_LINE_REF}:refs/heads/recovered"], empty)
    assert node_git(["log", "-1", "--format=%s", "recovered"], empty).strip() == "c2: track run.log"


async def test_export_bundle_carries_managed_history_without_touching_user_repo(
    tmp_path: Path,
) -> None:
    """导出 bundle 不修改用户仓；用户可从基线克隆 fetch 出托管内层历史线。"""
    root, _repository, manager, dev_commit = await _run_with_dev_commit(tmp_path)
    user_head = node_git(["rev-parse", "HEAD"], root).strip()
    bundle = tmp_path / "export" / "inner-git.bundle"

    exported = await manager.export_inner_git_bundle(bundle)

    assert exported == bundle and bundle.is_file()
    assert node_git(["rev-parse", "HEAD"], root).strip() == user_head
    clone = tmp_path / "clone"
    node_git(["clone", "-q", str(root), str(clone)], tmp_path)
    node_git(["fetch", "-q", str(bundle), f"{INNER_LINE_REF}:refs/heads/recovered"], clone)
    assert node_git(
        ["log", "--topo-order", "-2", "--format=%s", "recovered"], clone
    ).splitlines() == ["integrate node-dev", "dev: add design"]
    assert node_git(["rev-parse", "recovered^2"], clone).strip() == dev_commit
