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

"""内层 git 托管的崩溃恢复：双头操作两条线要么都在旧头、要么都在新头，第三方值即停。

现场是真实树运行时（检查点行随动作落表）；崩溃以把某一步换成抛错模拟，
重开经树运行时的恢复路径。
"""

from __future__ import annotations

import shutil
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from workflow_controller.core.checkpoints import CheckpointStore, CheckpointTrigger
from workflow_controller.core.runs import RunStore
from workflow_controller.core.workspace import tree_runtime as tree_runtime_module
from workflow_controller.core.workspace.actions import (
    AbandonScope,
    IntegrateScope,
    PrepareScopeWorkspace,
    ScopeIntegrated,
    ScopeWorkspaceSpec,
)
from workflow_controller.core.workspace.inner_git import (
    INNER_BASELINE_REF,
    INNER_LINE_REF,
    PUBLISH_PUBLISHED,
    inner_backup_ref,
    inner_point_ref,
)
from workflow_controller.core.workspace.inner_line import InnerLineCoordinator
from workflow_controller.core.workspace.manager import RetractTarget, WorkspaceManager
from workflow_controller.core.workspace.oplog import OperationPhase, SagaOplog
from workflow_controller.core.workspace.recovery import WorkspaceRecoveryError
from workflow_controller.core.workspace.scope_tree import ScopeKind, ScopeState
from workflow_controller.core.workspace.tree_runtime import WorkspaceTreeRuntime
from workflow_controller.plugin.workspace import WorkspaceTreeConfig

from ._support import make_user_git_root, node_git, run_git

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from workflow_controller.core.workspace.actions import (
        IntegrationLineRetracted,
        ScopeAbandoned,
    )
    from workflow_controller.core.workspace.oplog import SagaOperation
    from workflow_controller.core.workspace.recovery import WorkspaceRecoveryReport

_ROOT_SCOPE = "run-1-root"
_op_seq = count()


async def _exploding(*_args: object, **_kwargs: object) -> None:
    """崩溃注入桩。"""
    raise RuntimeError("崩溃注入")


class _ManagedTree:
    """内层 git 托管的工作区树现场：真实树运行时，重开经恢复路径。"""

    def __init__(self, tmp_path: Path) -> None:
        """铺用户仓与库文件并装配树运行时（尚未 initialize）。"""
        self.root = tmp_path / "root"
        self.root.mkdir()
        make_user_git_root(self.root)
        self.db_path = tmp_path / "events.db"
        self.config = WorkspaceTreeConfig(root_dir=str(self.root), inner_git="checkpointed")
        self.runtime = self._open()
        self.bases: dict[str, str] = {}
        self.report: WorkspaceRecoveryReport | None = None

    @property
    def manager(self) -> WorkspaceManager:
        """当前树运行时的工作区管理器。"""
        return self.runtime.manager

    async def build(self) -> None:
        """迁移铺表后全新建树。"""
        await RunStore(self.db_path).list_runs()
        await self.runtime.initialize()

    def _open(self) -> WorkspaceTreeRuntime:
        return WorkspaceTreeRuntime(self.config, "run-1", CheckpointStore(self.db_path))

    async def reopen(self) -> None:
        """关掉当前树运行时后重开（对应重启后的再生），记下恢复结论。"""
        self.runtime.close()
        self.runtime = self._open()
        original = tree_runtime_module.rebuild_workspace_tree

        async def spy(**kwargs: object) -> WorkspaceRecoveryReport:
            self.report = await original(**kwargs)  # type: ignore[arg-type]
            return self.report

        with patch.object(tree_runtime_module, "rebuild_workspace_tree", spy):
            await self.runtime.initialize()

    async def prepare(self, key: str) -> Path:
        """建区并落 scope_start 检查点行（同协调器的持久化顺序），返回工作区路径。"""
        prepared = await self.manager.prepare_scope_workspace(
            PrepareScopeWorkspace(
                parent_scope_id=_ROOT_SCOPE,
                scope_key=key,
                spec=ScopeWorkspaceSpec(scope_kind=ScopeKind.MAIN_WRITER),
                client_op_id=f"prepare-{next(_op_seq)}",
            )
        )
        self.bases[key] = prepared.integration_base_commit
        scope = await self.manager.get_scope(prepared.scope_id)
        await self.runtime.record_lifecycle_checkpoint(
            scope=scope,  # type: ignore[arg-type]
            trigger=CheckpointTrigger.SCOPE_START,
            workspace_commit=prepared.base_commit,
            integration_commit=prepared.integration_base_commit,
            orchestration_state_ref="driver-snapshot:1",
            inner_git_commit=prepared.inner_snapshot,
        )
        return Path(prepared.workspace_path)

    async def integrate(self, key: str, *, terminal: bool = True) -> ScopeIntegrated:
        """落终态后集成，返回成功回执（失败即断言）；终态已落的只做集成。"""
        if terminal:
            await self.manager.commit_scope_terminal(key)
        outcome = await self.manager.integrate_scope(
            IntegrateScope(
                scope_id=key, receipt="verified", client_op_id=f"integrate-{next(_op_seq)}"
            )
        )
        assert isinstance(outcome, ScopeIntegrated)
        return outcome

    async def commit(self, key: str, files: dict[str, str], message: str) -> str:
        """节点在自己的工作区里提交一批文件，返回提交号。"""
        workspace = self.workspace_of(key)
        for relative, text in files.items():
            target = workspace / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        node_git(["add", "--", *files], workspace)
        node_git(["commit", "-qm", message], workspace)
        return node_git(["rev-parse", "HEAD"], workspace).strip()

    async def retract(self, key: str, op_id: str, *, epoch: int = 1) -> IntegrationLineRetracted:
        """以 key 的建区基线为目标回退集成线；epoch 是受理时携带的根代次。"""
        return await self.manager.retract_integration_line(
            targets=(RetractTarget(scope_id=key, base_commit=self.bases[key]),),
            expected_root_epoch=epoch,
            client_op_id=op_id,
        )

    async def abandon(self, key: str, op_id: str, *, epoch: int = 1) -> ScopeAbandoned:
        """废弃作用域；epoch 是请求携带的作用域代次（重放携带受理时的值）。"""
        return await self.manager.abandon_scope(
            AbandonScope(scope_id=key, expected_scope_epoch=epoch, client_op_id=op_id)
        )

    async def crash_during(
        self,
        monkeypatch: pytest.MonkeyPatch,
        target: object,
        step: str,
        action: Callable[[], Awaitable[object]],
    ) -> None:
        """把指定步骤换成抛错来模拟进程崩溃。"""
        monkeypatch.setattr(target, step, _exploding)
        with pytest.raises(RuntimeError, match="崩溃注入"):
            await action()
        monkeypatch.undo()

    async def crash_at(
        self,
        monkeypatch: pytest.MonkeyPatch,
        target: object,
        step: str,
        action: Callable[[], Awaitable[object]],
    ) -> SagaOperation:
        """崩溃注入后返回唯一挂起的操作。"""
        await self.crash_during(monkeypatch, target, step, action)
        pending = await SagaOplog(self.runtime.repository.tree_dir).pending_operations()
        assert len(pending) == 1, [op.client_op_id for op in pending]
        return pending[0]

    def workspace_of(self, key: str) -> Path:
        """作用域工作区的落点。"""
        return self.runtime.repository.workspaces_dir / key

    async def state_of(self, key: str) -> ScopeState:
        """作用域当前状态。"""
        record = await self.manager.get_scope(key)
        assert record is not None
        return record.state

    async def integration_row_ids(self) -> list[str]:
        """集成点检查点行的标识（按落账序）。"""
        rows = await self.runtime.checkpoints.list_for_tree(_ROOT_SCOPE)
        return [row.checkpoint_id for row in rows if row.trigger is CheckpointTrigger.INTEGRATION]

    def completed(self) -> list[str]:
        """最近一次恢复补账收尾的操作号。"""
        assert self.report is not None
        return self.report.completed_op_ids


def _integration_row(outer_head: str) -> str:
    """外层线头对应的集成点检查点行标识。"""
    return f"{_ROOT_SCOPE}:integration:{outer_head}"


# ── 集成 ────────────────────────────────────────────────────────


async def test_integration_crash_before_publish_abandons_intent_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """集成崩溃在引用事务之前：两条线都在旧头，意图当场放弃，重试集成成功。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    await site.prepare("node-a")
    await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    await site.manager.commit_scope_terminal("node-a")
    repository = site.runtime.repository
    outer_before = await site.manager.current_integration_head()
    inner_before = await repository.resolve_ref(INNER_LINE_REF)

    async def raw_integrate() -> ScopeIntegrated:
        return await site.manager.integrate_scope(
            IntegrateScope(scope_id="node-a", receipt="verified", client_op_id="i-crash")
        )

    await site.crash_during(monkeypatch, InnerLineCoordinator, "publish_integration", raw_integrate)
    operation = await SagaOplog(repository.tree_dir).get("i-crash")
    assert operation is not None and operation.phase is OperationPhase.ABANDONED  # 事务整体未落
    assert await site.manager.current_integration_head() == outer_before
    assert await repository.resolve_ref(INNER_LINE_REF) == inner_before

    await site.reopen()

    assert site.completed() == []
    assert await site.state_of("node-a") is ScopeState.AWAITING_INTEGRATION
    await site.integrate("node-a", terminal=False)
    outer_after = await site.manager.current_integration_head()
    assert outer_after != outer_before
    assert (site.root / "design" / "a.md").read_text(encoding="utf-8") == "from-a\n"
    assert (await site.integration_row_ids())[-1] == _integration_row(outer_after)


async def test_integration_crash_after_publish_completes_ledger_on_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """集成崩溃在引用事务之后、新头落账之前：按判据补记新头并补账，两条线都在新头。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    await site.prepare("node-a")
    a_commit = await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    await site.manager.commit_scope_terminal("node-a")
    repository = site.runtime.repository

    async def raw_integrate() -> ScopeIntegrated:
        return await site.manager.integrate_scope(
            IntegrateScope(scope_id="node-a", receipt="verified", client_op_id="i-after")
        )

    operation = await site.crash_at(monkeypatch, SagaOplog, "record_new_head", raw_integrate)
    assert operation.phase is OperationPhase.PREPARED
    outer_head = await site.manager.current_integration_head()
    inner_head = await repository.resolve_ref(INNER_LINE_REF)
    assert outer_head != operation.expected_old_head
    # 崩溃现场：作用域仍在待集成、根检出未同步、没有集成点检查点行
    assert await site.state_of("node-a") is ScopeState.AWAITING_INTEGRATION
    assert not (site.root / "design" / "a.md").exists()
    assert await site.integration_row_ids() == []

    await site.reopen()

    assert site.completed() == [operation.client_op_id]
    assert await site.state_of("node-a") is ScopeState.INTEGRATED
    assert await site.manager.current_integration_head() == outer_head
    assert await repository.resolve_ref(INNER_LINE_REF) == inner_head
    assert (site.root / "design" / "a.md").read_text(encoding="utf-8") == "from-a\n"
    assert await site.integration_row_ids() == [_integration_row(outer_head)]
    downstream = await site.prepare("node-b")
    assert node_git(["log", "--topo-order", "-2", "--format=%s"], downstream).splitlines() == [
        "integrate node-a",
        "a",
    ]
    assert a_commit in node_git(["log", "--format=%H"], downstream)


async def test_integration_crash_inside_settlement_is_resumed_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """集成崩溃在收尾中途（根检出已同步、检查点行未落）：恢复幂等补齐收尾。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    await site.prepare("node-a")
    await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    await site.manager.commit_scope_terminal("node-a")

    async def raw_integrate() -> ScopeIntegrated:
        return await site.manager.integrate_scope(
            IntegrateScope(scope_id="node-a", receipt="verified", client_op_id="i-settle")
        )

    operation = await site.crash_at(
        monkeypatch, site.runtime.manager, "_integration_recorder", raw_integrate
    )
    assert operation.phase is OperationPhase.GIT_WRITTEN
    assert await site.state_of("node-a") is ScopeState.AWAITING_INTEGRATION
    assert await site.integration_row_ids() == []

    await site.reopen()

    assert site.completed() == [operation.client_op_id]
    assert await site.state_of("node-a") is ScopeState.INTEGRATED
    assert await site.integration_row_ids() == [_integration_row(str(operation.actual_new_head))]


async def test_recovery_reports_fork_when_inner_line_has_third_party_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外层已在新头而内层线头被改成第三方值：停止并报告分叉，不补账。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    await site.prepare("node-a")
    await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    await site.manager.commit_scope_terminal("node-a")

    async def raw_integrate() -> ScopeIntegrated:
        return await site.manager.integrate_scope(
            IntegrateScope(scope_id="node-a", receipt="verified", client_op_id="i-fork")
        )

    await site.crash_at(monkeypatch, SagaOplog, "record_new_head", raw_integrate)
    repository = site.runtime.repository
    run_git(
        ["update-ref", INNER_LINE_REF, node_git(["rev-parse", "HEAD"], site.root).strip()],
        repository.repo_dir,
    )

    with pytest.raises(WorkspaceRecoveryError, match="内层线头与记录对不上账"):
        await site.reopen()


# ── 集成线回退 ──────────────────────────────────────────────────


async def test_retraction_crash_before_publish_rolls_both_lines_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回退崩溃在引用事务之前：新头已记，恢复把两条线前滚到已记新头并补账。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    await site.prepare("node-a")
    a_commit = await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    await site.integrate("node-a")
    repository = site.runtime.repository
    line_before = await repository.resolve_ref(INNER_LINE_REF)

    async def do() -> IntegrationLineRetracted:
        return await site.retract("node-a", "rb-retract-crash")

    operation = await site.crash_at(monkeypatch, InnerLineCoordinator, "publish_retraction", do)
    assert operation.phase is OperationPhase.GIT_WRITTEN
    assert await site.manager.current_integration_head() != operation.actual_new_head
    assert await repository.resolve_ref(INNER_LINE_REF) == line_before

    await site.reopen()

    assert site.completed() == [operation.client_op_id]
    assert await site.manager.current_integration_head() == operation.actual_new_head
    assert (
        await repository.resolve_ref(INNER_LINE_REF)
        == node_git(["rev-parse", "HEAD"], site.root).strip()
    )
    assert not (site.root / "design" / "a.md").exists()
    assert await site.state_of("node-a") is ScopeState.DISCARDED
    assert not site.workspace_of("node-a").exists()
    assert site.runtime.scope_tree.current_root_epoch == 2
    assert a_commit not in node_git(["log", "--format=%H"], await site.prepare("node-b"))
    # 同操作号重放命中已落定缓存：回执带上线段与失效作用域的备份引用
    replay = await site.retract("node-a", "rb-retract-crash")
    assert {backup.scope_id for backup in replay.inner_git_backups} == {_ROOT_SCOPE, "node-a"}


async def test_retraction_crash_after_publish_completes_ledger_on_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回退崩溃在引用事务之后、收尾中途：两条线已在新头，恢复补齐检查点行、代次与失效废弃。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    await site.prepare("node-a")
    await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    await site.integrate("node-a")

    async def do() -> IntegrationLineRetracted:
        return await site.retract("node-a", "rb-retract-after")

    operation = await site.crash_at(monkeypatch, site.runtime.manager, "_integration_recorder", do)
    assert operation.phase is OperationPhase.GIT_WRITTEN
    assert await site.manager.current_integration_head() == operation.actual_new_head
    assert await site.state_of("node-a") is ScopeState.INTEGRATED

    await site.reopen()

    assert site.completed() == [operation.client_op_id]
    assert await site.state_of("node-a") is ScopeState.DISCARDED
    assert site.runtime.scope_tree.current_root_epoch == 2
    # 原集成点一行、回退点一行（status=retracted）
    assert await site.integration_row_ids() == [
        _integration_row(str(operation.expected_old_head)),
        _integration_row(str(operation.actual_new_head)),
    ]
    replay = await site.retract("node-a", "rb-retract-after")
    assert replay.new_root_epoch == 2
    assert {backup.scope_id for backup in replay.inner_git_backups} == {_ROOT_SCOPE, "node-a"}


# ── 废弃 ────────────────────────────────────────────────────────


async def test_abandon_crash_before_removal_keeps_backup_and_prunes_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """废弃崩溃在记录落表后、工作区移除前：备份已在，恢复按账移除工作区。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    ws = await site.prepare("node-a")
    await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    repository = site.runtime.repository
    backup_ref = inner_backup_ref("node-a", 2, "rb-abandon-1")

    async def do() -> ScopeAbandoned:
        return await site.abandon("node-a", "rb-abandon-1")

    await site.crash_during(monkeypatch, WorkspaceManager, "_release_workspace_if_present", do)
    assert await site.state_of("node-a") is ScopeState.DISCARDED
    assert ws.exists()
    assert await repository.resolve_ref(backup_ref) is not None

    await site.reopen()

    assert not ws.exists()
    assert await repository.resolve_ref(backup_ref) is not None
    # 同操作号重放按原结果回执，并带回备份引用
    replay = await site.abandon("node-a", "rb-abandon-1")
    assert [(b.scope_id, b.scope_epoch, b.backup_ref) for b in replay.inner_git_backups] == [
        ("node-a", 2, backup_ref)
    ]


async def test_recovery_rebuilds_missing_abandon_backup_before_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已废弃作用域的备份引用缺失：恢复先补备份再移除工作区。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    ws = await site.prepare("node-a")
    await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    repository = site.runtime.repository
    backup_ref = inner_backup_ref("node-a", 2, "rb-abandon-2")

    async def do() -> ScopeAbandoned:
        return await site.abandon("node-a", "rb-abandon-2")

    await site.crash_during(monkeypatch, WorkspaceManager, "_release_workspace_if_present", do)
    run_git(["update-ref", "-d", backup_ref], repository.repo_dir)

    await site.reopen()

    assert not ws.exists()
    assert await repository.resolve_ref(backup_ref) is not None


async def test_recovery_refuses_removal_when_inner_repo_cannot_be_backed_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已废弃作用域的内层仓损坏且无可用的镜像快照：拒绝移除工作区，不丢提交。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    ws = await site.prepare("node-a")
    await site.commit("node-a", {"design/a.md": "from-a\n"}, "a")
    repository = site.runtime.repository

    async def do() -> ScopeAbandoned:
        return await site.abandon("node-a", "rb-abandon-3")

    await site.crash_during(monkeypatch, WorkspaceManager, "_release_workspace_if_present", do)
    run_git(
        ["update-ref", "-d", inner_backup_ref("node-a", 2, "rb-abandon-3")], repository.repo_dir
    )
    shutil.rmtree(ws / ".git")
    for tail in ("base", "head"):
        run_git(["update-ref", "-d", f"refs/inner-git/scopes/node-a/1/{tail}"], repository.repo_dir)

    with pytest.raises(WorkspaceRecoveryError, match="拒绝删除工作区"):
        await site.reopen()
    assert ws.exists()


# ── 发布与恢复前提 ──────────────────────────────────────────────


async def test_pending_publish_intent_does_not_block_recovery_and_republishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """发布中断留下的意图不阻塞树恢复；再次发布重入收尾。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    await site.prepare("node-dev")
    await site.commit("node-dev", {"design/a.md": "from-dev\n"}, "dev")
    await site.integrate("node-dev")
    repository = site.runtime.repository

    async def publish() -> None:
        await site.runtime.publish_inner_git(reason="run_completed")

    operation = await site.crash_at(monkeypatch, SagaOplog, "commit", publish)
    assert operation.op_kind == "publish_inner_git"
    # 崩溃现场：用户仓已写到位，操作没收尾
    assert node_git(["rev-parse", "HEAD"], site.root).strip() == (
        await repository.resolve_ref(INNER_LINE_REF)
    )

    await site.reopen()

    outcome = await site.runtime.publish_inner_git(reason="explicit_publish")
    assert outcome.status == PUBLISH_PUBLISHED
    assert (await SagaOplog(repository.tree_dir).get(operation.client_op_id)).phase is (  # type: ignore[union-attr]
        OperationPhase.COMMITTED
    )


async def test_recovery_requires_inner_snapshots_and_live_inner_repositories(
    tmp_path: Path,
) -> None:
    """线点快照或基线快照缺失即拒绝恢复；活动作用域的内层仓缺失即作用域损坏。"""
    site = _ManagedTree(tmp_path)
    await site.build()
    await site.prepare("node-a")
    repository = site.runtime.repository
    head = await site.manager.current_integration_head()
    point = inner_point_ref(head)

    run_git(["update-ref", "-d", point], repository.repo_dir)
    with pytest.raises(WorkspaceRecoveryError, match="没有对应的内层快照"):
        await site.reopen()
    run_git(
        ["update-ref", point, await repository.resolve_ref(INNER_BASELINE_REF)], repository.repo_dir
    )  # type: ignore[arg-type]

    shutil.rmtree(site.workspace_of("node-a") / ".git")
    with pytest.raises(WorkspaceRecoveryError, match="内层 git 仓或作用域索引不在盘上"):
        await site.reopen()
