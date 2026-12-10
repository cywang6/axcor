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

"""内层 git 托管的协调器执行桥测试：双头检查点、冲突类型透传、回滚备份事件与运行结束发布。

节点视角的 git 操作由计划函数在动作之间真实执行；断言落在回执通知、
检查点行、run 键事件与用户仓。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from workflow_controller.api.run_api import RunAPI, RunApiInvalidStateError
from workflow_controller.core.checkpoints import CheckpointStore
from workflow_controller.plugin.workspace import (
    AbandonScope,
    CommitScopeTerminal,
    IntegrateScope,
    IntegrationLineRetracted,
    PrepareScopeWorkspace,
    RetractIntegrationLine,
    RetractTarget,
    ScopeAbandoned,
    ScopeIntegrated,
    ScopeIntegrationRejected,
    ScopeTerminalCommitted,
    ScopeWorkspacePrepared,
    WorkspaceActionFailed,
    WorkspaceTreeConfig,
)

from ...workspace._support import make_user_git_root, node_git
from .test_workspace_bridge import BridgeHarness, ProbeDriver, _notes_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from workflow_controller.plugin.run_driver import RunAction

_PUBLISH_EVENT = "workspace.inner_git_publish"
_ROLLBACK_EVENT = "workspace.inner_git_rollback"


def _inner_git_root(tmp_path: Path) -> Path:
    """带历史的用户仓作为工作区树根目录（内层 git 托管的前置形态）。"""
    work_root = tmp_path / "root"
    work_root.mkdir()
    make_user_git_root(work_root)
    return work_root


def _config(work_root: Path) -> WorkspaceTreeConfig:
    """内层 git 托管的树配置。"""
    return WorkspaceTreeConfig(root_dir=str(work_root), inner_git="checkpointed")


def _commit_as_node(workspace: Path, relative: str, text: str, message: str) -> str:
    """节点在自己的工作区里提交一个文件，返回提交号。"""
    target = workspace / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    node_git(["add", "--", relative], workspace)
    node_git(["commit", "-qm", message], workspace)
    return node_git(["rev-parse", "HEAD"], workspace).strip()


def _commit_then_integrate_plan(
    work_root: Path, seen: dict[str, Any], *, after_integration: Callable[[], None] | None = None
) -> Callable[[ProbeDriver], list[RunAction] | None]:
    """建区 → 节点提交 → 终态 → 集成 →（可选的集成后动作）→ 结束。"""

    def plan(driver: ProbeDriver) -> list[RunAction] | None:
        if _notes_of(driver, ScopeIntegrated):
            if after_integration is not None and "after" not in seen:
                seen["after"] = True
                after_integration()
            return None
        prepared = _notes_of(driver, ScopeWorkspacePrepared)
        if not prepared:
            return [
                PrepareScopeWorkspace(
                    config=_config(work_root),
                    scope_key="node-dev",
                    client_op_id="op-1",
                    context="node=dev",
                )
            ]
        if not _notes_of(driver, ScopeTerminalCommitted):
            seen["commit"] = _commit_as_node(
                Path(prepared[0].workspace_path), "design/a.md", "from-dev\n", "dev: add design"
            )
            return [
                CommitScopeTerminal(scope_id="node-dev", client_op_id="op-2", context="node=dev")
            ]
        return [IntegrateScope(scope_id="node-dev", client_op_id="op-3", context="node=dev")]

    return plan


async def test_lifecycle_checkpoints_are_dual_headed_and_run_end_publishes(
    tmp_path: Path,
) -> None:
    """scope_start / terminal / integration 行都带内层快照；Run 完成时托管历史发布到用户仓。"""
    work_root = tmp_path / "root"
    work_root.mkdir()
    make_user_git_root(work_root)
    user_head_before = node_git(["rev-parse", "HEAD"], work_root).strip()
    seen: dict[str, Any] = {}
    h = BridgeHarness(tmp_path, _commit_then_integrate_plan(work_root, seen))

    run_id = await h.start_and_finish(work_dir=work_root)

    assert not _notes_of(h.driver, WorkspaceActionFailed)
    checkpoints = CheckpointStore(h.store.db_path)
    rows = await checkpoints.list_for_tree(f"{run_id}-root")
    checkpoints.close()
    by_trigger: dict[str, list[Any]] = {}
    for row in rows:
        by_trigger.setdefault(row.trigger.value, []).append(row)
    # 根作用域建树即有带内层基线快照的 scope_start 行
    assert [(r.scope_id, len(r.inner_git_commit or "")) for r in by_trigger["scope_start"]] == [
        (f"{run_id}-root", 40),
        ("node-dev", 40),
    ]
    assert len(by_trigger["terminal"][0].inner_git_commit or "") == 40
    [integration] = by_trigger["integration"]
    assert integration.scope_id == f"{run_id}-root"
    assert integration.workspace_commit == integration.integration_commit
    assert len(integration.inner_git_commit or "") == 40

    record = await h.store.get(run_id)
    assert record.status == "completed"
    user_head = node_git(["rev-parse", "HEAD"], work_root).strip()
    assert user_head not in (None, user_head_before)
    assert node_git(["log", "--topo-order", "-2", "--format=%s"], work_root).splitlines() == [
        "integrate node-dev",
        "dev: add design",
    ]
    assert seen["commit"] in node_git(["log", "--format=%H"], work_root)
    [event] = h.run_events(run_id, _PUBLISH_EVENT)
    assert (event["status"], event["target_head"]) == ("published", user_head)
    # 终态后显式发布同目标幂等：直接返回已发布结果，不重复写用户仓
    explicit = await RunAPI(h.coord).publish_run_inner_git(run_id)
    assert (explicit.status, explicit.target_head) == ("published", user_head)
    assert [event["status"] for event in h.run_events(run_id, _PUBLISH_EVENT)] == [
        "published",
        "published",
    ]


async def test_run_end_publish_is_pending_when_user_committed_during_run(
    tmp_path: Path,
) -> None:
    """运行期间用户自己提交：发布置 pending、Run 照常完成，事件列出漂移引用。"""
    work_root = _inner_git_root(tmp_path)

    def user_commits() -> None:
        node_git(["commit", "-q", "--allow-empty", "-m", "user work"], work_root)

    h = BridgeHarness(
        tmp_path, _commit_then_integrate_plan(work_root, {}, after_integration=user_commits)
    )

    run_id = await h.start_and_finish(work_dir=work_root)

    assert (await h.store.get(run_id)).status == "completed"
    assert node_git(["log", "-1", "--format=%s"], work_root).strip() == "user work"
    [event] = h.run_events(run_id, _PUBLISH_EVENT)
    assert event["status"] == "pending"
    assert event["conflict_refs"] == ["HEAD", "refs/heads/main"]
    # 发布没写用户仓，但根检出文件照常随集成同步
    assert (work_root / "design" / "a.md").read_text(encoding="utf-8") == "from-dev\n"


async def test_inner_conflict_kind_and_refs_reach_rejection_and_event(tmp_path: Path) -> None:
    """内层冲突以 conflict_kind / conflict_refs 透传到拒绝通知与 fault 事件。"""
    work_root = _inner_git_root(tmp_path)

    def plan(driver: ProbeDriver) -> list[RunAction] | None:
        if _notes_of(driver, ScopeIntegrationRejected):
            return None
        prepared = _notes_of(driver, ScopeWorkspacePrepared)
        if not prepared:
            return [
                PrepareScopeWorkspace(
                    config=_config(work_root),
                    scope_key="node-tagger",
                    client_op_id="op-1",
                    context="node=tagger",
                )
            ]
        if not _notes_of(driver, ScopeTerminalCommitted):
            workspace = Path(prepared[0].workspace_path)
            _commit_as_node(workspace, "design/t.md", "from-t\n", "t")
            node_git(["tag", "-f", "-a", "v1", "-m", "moved"], workspace)
            return [
                CommitScopeTerminal(
                    scope_id="node-tagger", client_op_id="op-2", context="node=tagger"
                )
            ]
        return [IntegrateScope(scope_id="node-tagger", client_op_id="op-3", context="node=tagger")]

    h = BridgeHarness(tmp_path, plan)
    run_id = await h.start_and_finish(work_dir=work_root)

    [rejected] = _notes_of(h.driver, ScopeIntegrationRejected)
    assert rejected.conflict_kind == "inner_git_refs"
    assert rejected.conflict_paths == ()
    assert rejected.conflict_refs == ("refs/tags/v1",)
    [event] = h.run_events(run_id, "fault.workspace_conflict")
    assert (event["conflict_kind"], event["conflict_refs"]) == ("inner_git_refs", ["refs/tags/v1"])


async def test_abandon_reports_inner_backup_and_emits_rollback_event(tmp_path: Path) -> None:
    """未合并回滚的废弃：回执与 workspace.inner_git_rollback 事件带出内层与文件备份引用。"""
    work_root = _inner_git_root(tmp_path)

    def plan(driver: ProbeDriver) -> list[RunAction] | None:
        if _notes_of(driver, ScopeAbandoned):
            return None
        prepared = _notes_of(driver, ScopeWorkspacePrepared)
        if not prepared:
            return [
                PrepareScopeWorkspace(
                    config=_config(work_root),
                    scope_key="node-a",
                    client_op_id="op-1",
                    context="node=a",
                )
            ]
        _commit_as_node(Path(prepared[0].workspace_path), "design/a.md", "from-a\n", "a")
        return [
            AbandonScope(
                scope_id="node-a",
                expected_scope_epoch=prepared[0].scope_epoch,
                client_op_id="rb-abandon-1",
                context="node=a",
            )
        ]

    h = BridgeHarness(tmp_path, plan)
    run_id = await h.start_and_finish(work_dir=work_root)

    [abandoned] = _notes_of(h.driver, ScopeAbandoned)
    [backup] = abandoned.inner_git_backups
    assert (backup.scope_id, backup.scope_epoch) == ("node-a", 2)
    assert backup.backup_ref.startswith("refs/inner-git/backups/")
    assert backup.workspace_backup_ref.startswith("refs/backups/workspace/")
    assert h.run_events(run_id, _ROLLBACK_EVENT) == [
        {
            "scope_id": "node-a",
            "scope_epoch": 2,
            "backup_ref": backup.backup_ref,
            "workspace_backup_ref": backup.workspace_backup_ref,
        }
    ]


async def test_retraction_reports_line_and_scope_backups_with_events(tmp_path: Path) -> None:
    """已合并回滚：回执带线段备份与失效作用域备份，逐条落 workspace.inner_git_rollback 事件。"""
    work_root = _inner_git_root(tmp_path)
    # 保留配置：集成后工作区留在盘上，回退废弃它时才有一份作用域备份
    config = WorkspaceTreeConfig(
        root_dir=str(work_root), inner_git="checkpointed", retain_after_merge=True
    )

    def plan(driver: ProbeDriver) -> list[RunAction] | None:
        if _notes_of(driver, IntegrationLineRetracted) or _notes_of(driver, WorkspaceActionFailed):
            return None
        if _notes_of(driver, ScopeIntegrated):
            return [
                RetractIntegrationLine(
                    targets=(RetractTarget("node-a", "node-a:scope_start:e1"),),
                    expected_root_epoch=1,
                    client_op_id="rb-retract-1",
                    context="node=a",
                )
            ]
        prepared = _notes_of(driver, ScopeWorkspacePrepared)
        if prepared and not _notes_of(driver, ScopeTerminalCommitted):
            (Path(prepared[0].workspace_path) / "design" / "a.md").write_text(
                "from-a\n", encoding="utf-8"
            )
            return [CommitScopeTerminal(scope_id="node-a", client_op_id="op-2", context="node=a")]
        if _notes_of(driver, ScopeTerminalCommitted):
            return [IntegrateScope(scope_id="node-a", client_op_id="op-3", context="node=a")]
        return [
            PrepareScopeWorkspace(
                config=config,
                scope_key="node-a",
                client_op_id="op-1",
                context="node=a",
            )
        ]

    h = BridgeHarness(tmp_path, plan)
    run_id = await h.start_and_finish(work_dir=work_root)

    [retracted] = _notes_of(h.driver, IntegrationLineRetracted)
    assert {backup.scope_id for backup in retracted.inner_git_backups} == {
        f"{run_id}-root",
        "node-a",
    }
    events = h.run_events(run_id, _ROLLBACK_EVENT)
    assert {event["scope_id"] for event in events} == {f"{run_id}-root", "node-a"}
    assert {event["backup_ref"] for event in events} == {
        backup.backup_ref for backup in retracted.inner_git_backups
    }


async def _wait_until(predicate: Callable[[], Awaitable[bool]], message: str) -> None:
    """限时等待条件成立（run 平面异步推进）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 30.0
    while loop.time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(message)


async def test_run_api_publishes_and_exports_inner_git(tmp_path: Path) -> None:
    """RunAPI：运行中只可导出；停止后的 run 经盘上配置临时建树，显式发布与导出可用。"""
    work_root = _inner_git_root(tmp_path)
    hold = {"open": True}
    base_plan = _commit_then_integrate_plan(work_root, {})

    def plan(driver: ProbeDriver) -> list[RunAction] | None:
        if hold["open"] and _notes_of(driver, ScopeIntegrated):
            return []  # 集成完成后保持运行，供运行中查询
        return base_plan(driver)

    h = BridgeHarness(tmp_path, plan)
    run_id = await h.start(work_dir=work_root)
    api = RunAPI(h.coord)

    async def integrated() -> bool:
        return bool(_notes_of(h.driver, ScopeIntegrated))

    await _wait_until(integrated, "集成未在限期内完成")

    # 运行中：导出可用（只读），显式发布拒绝
    assert Path(await api.export_run_inner_git_bundle(run_id)).is_file()
    with pytest.raises(RunApiInvalidStateError, match="尚未终态"):
        await api.publish_run_inner_git(run_id)

    # 停止的 run 不自动发布；终态后显式发布受理（run 已无运行时，按盘上树配置临时建树）
    hold["open"] = False
    await h.coord.stop_run(run_id)
    assert (await h.store.get(run_id)).status == "stopped"
    assert h.run_events(run_id, _PUBLISH_EVENT) == []
    assert (await api.publish_run_inner_git(run_id)).status == "published"
    target = tmp_path / "export" / "x.bundle"
    assert await api.export_run_inner_git_bundle(run_id, output_path=target) == target
    assert target.is_file()
    assert [event["status"] for event in h.run_events(run_id, _PUBLISH_EVENT)] == ["published"]


async def test_run_api_rejects_inner_git_entry_points_for_unmanaged_run(tmp_path: Path) -> None:
    """未开启内层 git 托管（或未开启隔离）的 run：发布与导出入口明确拒绝。"""
    work_root = tmp_path / "root"
    work_root.mkdir()

    def plan(driver: ProbeDriver) -> list[RunAction] | None:
        if _notes_of(driver, ScopeWorkspacePrepared):
            return None
        return [
            PrepareScopeWorkspace(
                config=WorkspaceTreeConfig(root_dir=str(work_root)),
                scope_key="node-a",
                client_op_id="op-1",
            )
        ]

    h = BridgeHarness(tmp_path, plan)
    run_id = await h.start_and_finish(work_dir=work_root)
    api = RunAPI(h.coord)

    with pytest.raises(RunApiInvalidStateError, match="未开启内层 git 托管"):
        await api.export_run_inner_git_bundle(run_id)
    with pytest.raises(RunApiInvalidStateError, match="未开启内层 git 托管"):
        await api.publish_run_inner_git(run_id)
