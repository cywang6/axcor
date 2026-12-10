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

"""工作区管理器：作用域工作区的生命周期编排、物化与回收。

建区经私有仓完成检出与物化、记录登记激活，全程走三阶段操作日志；
集成前先落父侧与写者侧的未提交状态，再交集成协调器按两档判定并
入父树；废弃先把换代落账、再物理移除目标及后代工作区；释放把已
集成或已废弃的工作区裁剪掉、分支保留。内层 git 托管下，建区按线点
快照恢复节点的真实内层仓、终态提交后捕获内层快照、集成与回退把外层
文件线与托管内层历史线的引用同批发布、废弃前把内层与文件状态备份到
引用。本模块不直接调 git，一切 git 操作经私有仓与集成协调器。
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from workflow_controller.core.workspace.actions import (
    AbandonScope,
    IntegrateScope,
    IntegrationLineRetracted,
    PrepareScopeWorkspace,
    ScopeAbandoned,
    ScopeIntegrated,
    ScopeIntegrationRejected,
    ScopeWorkspacePrepared,
)
from workflow_controller.core.workspace.claims import (
    ClaimRejectedError,
    ClaimsRegistry,
)
from workflow_controller.core.workspace.gate import (
    GateState,
    QuiesceOutcome,
    ScopeGate,
)
from workflow_controller.core.workspace.inner_git import (
    CONFLICT_INNER_NESTED,
    INNER_BASELINE_REF,
    INNER_LINE_REF,
    PUBLISH_OP_KIND,
    PUBLISH_PENDING,
    PUBLISH_PUBLISHED,
    PUBLISH_SKIPPED,
    InnerGitBackup,
    InnerGitConflictError,
    InnerGitPublishOutcome,
    InnerGitState,
    InnerHead,
    inner_backup_ref,
    inner_point_ref,
    inner_scope_ref,
    workspace_backup_ref,
)
from workflow_controller.core.workspace.inner_line import (
    InnerIntegrationPlan,
    InnerLineCoordinator,
    InnerReplaySource,
    RefTarget,
)
from workflow_controller.core.workspace.integration import (
    IntegrationConflict,
    IntegrationPlan,
    ReplayStep,
    WorkspaceTarget,
)
from workflow_controller.core.workspace.oplog import (
    OperationPhase,
    SagaOperation,
    operation_marker,
)
from workflow_controller.core.workspace.repository import (
    ROOT_INTEGRATION_REF,
    ROOT_SEED_REF,
    RootRefs,
)
from workflow_controller.core.workspace.scope_tree import (
    INITIAL_EPOCH,
    AbandonedScope,
    ScopeGateState,
    ScopeKind,
    ScopeState,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Sequence

    from workflow_controller.core.workspace.integration import IntegrationCoordinator
    from workflow_controller.core.workspace.manifest import WorkspaceManifest
    from workflow_controller.core.workspace.oplog import SagaOplog
    from workflow_controller.core.workspace.repository import (
        ScopeWorkspace,
        WorkspaceRepository,
    )
    from workflow_controller.core.workspace.scope_tree import ScopeRecord, ScopeTree

__all__ = [
    "RetractTarget",
    "ScopeQuiesceFailedError",
    "WorkspaceManager",
    "WorkspaceManagerError",
]

# 后台写进程排空钩子：入参为作用域标识
BackgroundDrainHook = Callable[[str], Awaitable[None]]
# 集成点检查点落账钩子：外层线头 → 内层快照的映射随引用发布写入检查点表
IntegrationRecorder = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class RetractTarget:
    """集成线回退的单个撤回目标：作用域与其建区基线提交。"""

    scope_id: str
    base_commit: str


@dataclass(frozen=True)
class _RetractionPlan:
    """一次集成线回退的失效集与保留者重放序。"""

    invalidated: list[ScopeRecord]
    preserved: list[ReplayStep]


class WorkspaceManagerError(RuntimeError):
    """工作区编排拒绝：状态、代次或能力不满足时显式失败。"""


class ScopeQuiesceFailedError(WorkspaceManagerError):
    """作用域闸门不可静止：操作未执行，按故障收尾。"""


def _backup_refs(backups: Iterable[InnerGitBackup]) -> list[list[object]]:
    """备份引用清单的落账形态（操作结果与回执之间往返）。"""
    return [
        [item.scope_id, item.scope_epoch, item.backup_ref, item.workspace_backup_ref]
        for item in backups
    ]


def _backups_of(payload: object) -> tuple[InnerGitBackup, ...]:
    """从操作结果读回备份引用清单；没有即空。"""
    return tuple(
        InnerGitBackup(str(item[0]), int(item[1]), str(item[2]), str(item[3]))
        for item in (payload if isinstance(payload, list) else [])
        if isinstance(item, list) and len(item) == 4
    )


class WorkspaceManager:
    """一棵作用域树的工作区编排入口。"""

    def __init__(
        self,
        *,
        repository: WorkspaceRepository,
        scope_tree: ScopeTree,
        oplog: SagaOplog,
        manifest: WorkspaceManifest,
        integration_coordinator: IntegrationCoordinator,
        drain_background_writers: BackgroundDrainHook | None = None,
        claims_enforce: bool = False,
        inner_git: bool = False,
    ) -> None:
        """装配编排所需的记录、日志、清单、协调器、排空钩子、claims 档位与内层 git 档位。"""
        self._repository = repository
        self._inner_git = inner_git
        self._inner_line_coordinator: InnerLineCoordinator | None = (
            InnerLineCoordinator(
                repository=repository,
                integration=integration_coordinator,
                manifest=manifest,
            )
            if inner_git
            else None
        )
        self._integration_recorder: IntegrationRecorder | None = None
        self._tree = scope_tree
        self._oplog = oplog
        self._manifest = manifest
        self._coordinator = integration_coordinator
        self._drain_hook = drain_background_writers
        self._claims = ClaimsRegistry()
        self._claims_enforce = claims_enforce
        self._gates: dict[str, ScopeGate] = {}

    @property
    def _inner_line(self) -> InnerLineCoordinator:
        """托管内层历史线协调器；只在开启内层 git 托管的分支里使用。"""
        if self._inner_line_coordinator is None:
            raise WorkspaceManagerError("内层 git 托管未开启，没有托管内层历史线")
        return self._inner_line_coordinator

    def bind_integration_recorder(self, recorder: IntegrationRecorder) -> None:
        """接入集成点检查点落账入口（树运行时装配后调用）。"""
        self._integration_recorder = recorder

    async def initialize_root(
        self,
        *,
        scope_id: str,
        owner_ref: str | None = None,
        root_workspace_dir: Path | None = None,
    ) -> RootRefs:
        """建立根作用域：导入基线、立根双引用并登记入记录。

        root_workspace_dir 显式指定根检出落点（默认根目录本身）：单会话
        树的原目录须保持基线不动，集成线检出落在树目录内的内部目录。
        """
        if self._inner_git:
            refs = await self._import_baseline_with_inner_git()
        else:
            refs = await self._repository.import_baseline(
                writer_local_pathspecs=self._manifest.git_writer_local_specs(),
            )
        await self._tree.create_root_scope(
            scope_id=scope_id,
            owner_ref=owner_ref,
            workspace_ref=(
                root_workspace_dir if root_workspace_dir is not None else self._repository.root_dir
            ).as_posix(),
            scope_base_commit=refs.seed_checkpoint,
            integration_base_commit=refs.integration_head,
        )
        return refs

    async def _import_baseline_with_inner_git(self) -> RootRefs:
        """文件基线之外单独导入内层基线；任一步失败都在根作用域记录落表之前，清树目录后上抛。"""
        try:
            refs = await self._repository.import_baseline(
                writer_local_pathspecs=self._manifest.git_writer_local_specs(),
                mirror_inner_git=False,
            )
            baseline = await self._repository.inner.import_baseline(
                integration_head=refs.integration_head
            )
        except Exception:
            await asyncio.to_thread(shutil.rmtree, self._repository.tree_dir, ignore_errors=True)
            raise
        return RootRefs(
            seed_checkpoint=refs.seed_checkpoint,
            integration_head=refs.integration_head,
            inner_baseline=baseline,
        )

    async def prepare_scope_workspace(
        self, request: PrepareScopeWorkspace
    ) -> ScopeWorkspacePrepared:
        """建子工作区：父闸门内自父当前头检出、按策略物化并登记激活。"""
        parent = await self._require_scope(request.parent_scope_id)
        if request.spec.inherit_from is not None:
            raise WorkspaceManagerError("继承绑定建区尚未开放：先经检查点记录解析")
        if request.spec.scope_kind is ScopeKind.ROOT:
            raise WorkspaceManagerError("根作用域须经初始化建立")
        if self._inner_git and parent.scope_kind is not ScopeKind.ROOT:
            raise WorkspaceManagerError(
                f"内层 git 托管本期只支持集成根下的节点作用域，不能在 {parent.scope_id} 下建区"
            )
        if parent.state is not ScopeState.ACTIVE:
            raise WorkspaceManagerError(
                f"父作用域非活动态不能建子：{parent.scope_id}（{parent.state.value}）"
            )
        existing = await self._tree.get_scope(request.scope_key)
        if existing is not None and existing.state is not ScopeState.DISCARDED:
            raise WorkspaceManagerError(f"作用域标识已被占用：{request.scope_key}")
        epoch = existing.scope_epoch if existing is not None else INITIAL_EPOCH
        workspace_scope_key = f"{request.scope_key}-e{epoch}" if epoch > 1 else request.scope_key

        claims = tuple(request.spec.claims)
        if claims and self._claims_enforce:
            conflicts = self._claims.conflicts_for(request.scope_key, claims)
            if conflicts:
                raise ClaimRejectedError(request.scope_key, claims, conflicts)

        inner_base: str | None = None
        async with self._quiesced(parent.scope_id):
            if parent.scope_kind is ScopeKind.ROOT:
                base = await self._repository.resolve_ref(ROOT_INTEGRATION_REF)
                materialize_from = await self._repository.resolve_ref(ROOT_SEED_REF)
                materialize_specs = self._manifest.git_materialize_specs()
                if self._inner_git:
                    inner_base = await self._repository.resolve_ref(inner_point_ref(base))
                    if inner_base is None:
                        raise WorkspaceManagerError(f"建区基线缺少内层 git 快照：{base}")
            else:
                base = await self._coordinator.commit_pending_state(
                    self._target_for(parent),
                    exclude_pathspecs=self._manifest.git_scope_commit_exclude_specs(),
                    message=f"parent state before preparing {request.scope_key}",
                )
                materialize_from = None
                materialize_specs = ()
            await self._oplog.begin(
                client_op_id=request.client_op_id,
                op_kind="prepare_scope_workspace",
                expected_old_head=base,
                scope_epoch=parent.scope_epoch,
                root_epoch=parent.root_epoch,
                metadata={
                    "scope_id": request.scope_key,
                    "parent_scope_id": parent.scope_id,
                    "branch": self._repository.scope_branch_for(workspace_scope_key),
                    **({"inner_snapshot": inner_base} if inner_base is not None else {}),
                },
            )
            workspace = await self._create_workspace_guarded(
                workspace_scope_key=workspace_scope_key,
                base=base,
                materialize_from=materialize_from,
                materialize_specs=materialize_specs,
                client_op_id=request.client_op_id,
                workspace_dir=request.workspace_dir,
                inner_base=inner_base,
            )
            await self._oplog.record_new_head(request.client_op_id, workspace.base_commit)
            if inner_base is not None:
                await self._repository.inner.update_refs(
                    [
                        f"update {self._scope_mirror_ref(request.scope_key, epoch, 'base')} {inner_base}"
                    ]
                )
            workspace_ref = self._format_workspace_ref(workspace)
            if existing is not None:
                await self._tree.begin_attempt(
                    request.scope_key,
                    workspace_ref=workspace_ref,
                    scope_base_commit=workspace.base_commit,
                    integration_base_commit=base,
                )
                record = await self._tree.activate_scope(
                    request.scope_key,
                    workspace_ref=workspace_ref,
                    scope_base_commit=workspace.base_commit,
                )
            else:
                await self._tree.create_child_scope(
                    scope_id=request.scope_key,
                    parent_scope_id=parent.scope_id,
                    scope_kind=request.spec.scope_kind,
                    integration_base_commit=base,
                    owner_ref=request.spec.owner_ref,
                )
                record = await self._tree.activate_scope(
                    request.scope_key,
                    workspace_ref=workspace_ref,
                    scope_base_commit=workspace.base_commit,
                )
            await self._oplog.commit(
                request.client_op_id,
                result={"scope_base_commit": workspace.base_commit, "branch": workspace.branch},
            )
        self._claims.register(request.scope_key, claims)
        return ScopeWorkspacePrepared(
            scope_id=record.scope_id,
            scope_epoch=record.scope_epoch,
            base_commit=workspace.base_commit,
            integration_base_commit=base,
            workspace_path=workspace.path.as_posix(),
            inner_snapshot=inner_base,
        )

    async def integrate_scope(
        self, request: IntegrateScope
    ) -> ScopeIntegrated | ScopeIntegrationRejected:
        """串行集成：双侧闸门内先落各自未提交状态，再按两档判定并入父树。"""
        record = await self._require_scope(request.scope_id)
        if record.state is ScopeState.ACTIVE:
            record = await self._tree.set_state(record.scope_id, ScopeState.AWAITING_INTEGRATION)
        if record.state is not ScopeState.AWAITING_INTEGRATION:
            raise WorkspaceManagerError(
                f"作用域不在待集成态：{record.scope_id}（{record.state.value}）"
            )
        if record.parent_scope_id is None or record.integration_base_commit is None:
            raise WorkspaceManagerError(f"作用域缺少父引用或集成基线：{record.scope_id}")
        parent = await self._require_scope(record.parent_scope_id)
        await self._tree.require_baseline_current(record.scope_id)
        integration_base_commit = record.integration_base_commit
        writer_target = self._target_for(record)
        parent_target = self._target_for(parent)
        if self._inner_git:
            return await self._integrate_with_inner_git(
                request=request,
                record=record,
                parent=parent,
                integration_base_commit=integration_base_commit,
                writer_target=writer_target,
                parent_target=parent_target,
            )

        async with (
            self._quiesced(record.scope_id),
            self._quiesced(parent.scope_id),
        ):
            writer_head = await self._coordinator.commit_pending_state(
                writer_target,
                exclude_pathspecs=self._manifest.git_scope_commit_exclude_specs(),
                message=f"scope {record.scope_id} terminal state",
            )
            parent_head = await self._coordinator.commit_pending_state(
                parent_target,
                exclude_pathspecs=self._parent_state_exclude_pathspecs(parent),
                message=f"parent state before integrating {record.scope_id}",
            )
            await self._oplog.begin(
                client_op_id=request.client_op_id,
                op_kind="integrate_scope",
                expected_old_head=parent_head,
                scope_epoch=record.scope_epoch,
                root_epoch=record.root_epoch,
                metadata={
                    "scope_id": record.scope_id,
                    "parent_scope_id": parent.scope_id,
                    "writer_head": writer_head,
                    "integration_base_commit": integration_base_commit,
                },
            )
            outcome = await self._coordinator.integrate_writer(
                writer_scope_id=record.scope_id,
                parent_scope_id=parent.scope_id,
                base_commit=integration_base_commit,
                writer_head=writer_head,
                parent_head=parent_head,
                parent_target=parent_target,
                merge_pathspecs=self._manifest.git_diff_restriction_specs(),
                commit_message=(
                    f"integrate {record.scope_id}\n\n{operation_marker(request.client_op_id)}"
                ),
            )
            if isinstance(outcome, IntegrationConflict):
                await self._tree.set_state(record.scope_id, ScopeState.CONFLICTED)
                await self._oplog.abandon(request.client_op_id)
                self._claims.release(record.scope_id)
                return ScopeIntegrationRejected(
                    scope_id=record.scope_id,
                    parent_scope_id=parent.scope_id,
                    conflict=outcome,
                )
            await self._oplog.record_new_head(request.client_op_id, outcome.new_head)
            await self._tree.set_state(record.scope_id, ScopeState.INTEGRATED)
            self._claims.release(record.scope_id)
            await self._oplog.commit(
                request.client_op_id,
                result={
                    "new_parent_head": outcome.new_head,
                    "integrated_paths": list(outcome.integrated_paths),
                },
            )
            return ScopeIntegrated(
                scope_id=record.scope_id,
                parent_scope_id=parent.scope_id,
                new_parent_head=outcome.new_head,
                integrated_paths=outcome.integrated_paths,
            )

    async def retract_integration_line(
        self,
        *,
        targets: Sequence[RetractTarget],
        expected_root_epoch: int,
        client_op_id: str,
    ) -> IntegrationLineRetracted:
        """已合并回滚的集成线多目标回退：先校验后 reset，保留者按原集成序重放。

        回退点取线上有集成提交的各目标建区基线在首父链上的最早者——通过
        但未改动文件的目标线上无成果可撤，不参与回退点；目标集全部如此时
        线与根检出不动、root epoch 不推进。逐目标过全部校验条件（在册、
        根直接写者、已集成/已释放、提交在当前线上、是当前集成头的严格祖
        先、区间不含自建路径变更、根检出干净；空集成目标免线位置与区间
        校验），任一不满足即拒绝——根头、根工作树、根代次与记录零变化；
        根检出干净在闸门排空后复核，受理后到达的写入不被 reset 丢弃、
        同样须先经集成落账。失效集 = 目标集 ∪ 基线谱系含任一目标集成提交
        的写者（含基于失效基线的活动写者）；保留者中最晚一条集成提交晚于
        回退点的按原集成序重放（preserved 只列被重放者，空集成与回退点之
        前的保留者不在内）；重放链先在对象库内构造、记新头后再推进引用与
        根检出（落点取根记录的检出引用），根代次只随线动、失效作用域废
        弃随后落账、操作日志落定。
        """
        root_id = self._tree.root_scope_id
        if root_id is None:
            raise WorkspaceManagerError("作用域树尚未建立根作用域")
        if not targets:
            raise WorkspaceManagerError("撤回目标集为空（非法输入）")
        scope_ids = [target.scope_id for target in targets]
        if len(set(scope_ids)) != len(scope_ids):
            raise WorkspaceManagerError("撤回目标集含重复作用域（非法输入）")
        canonical = sorted([target.scope_id, target.base_commit] for target in targets)
        existing = await self._oplog.get(client_op_id)
        if existing is not None and existing.phase is not OperationPhase.ABANDONED:
            # 已放弃的意图未生效：同号同参重开为新尝试，不按缓存回执
            return self._retract_cached_or_reject(
                existing,
                canonical_targets=canonical,
                expected_root_epoch=expected_root_epoch,
            )
        await self._tree.require_root_epoch(expected_root_epoch)
        current_head = await self._repository.resolve_ref(ROOT_INTEGRATION_REF)
        if current_head is None:
            raise WorkspaceManagerError("集成线引用缺失，无法回退")
        # 线事实一次解析共享：集成序（含各作用域的集成提交）与首父链
        order_pairs = await self._coordinator.line_integration_order(current_head)
        line_chain = await self._coordinator.first_parent_commits(current_head)
        line_integrated_scopes = {scope_id for scope_id, _commit in order_pairs}
        root = await self._require_scope(root_id)
        root_checkout = self._target_for(root).path
        if not await self._coordinator.root_status_clean(
            root_checkout, self._manifest.git_line_commit_exclude_specs()
        ):
            raise WorkspaceManagerError("根检出存在未提交变化，先经集成落账再回退")
        for target in targets:
            await self._validate_retract_target(
                target, current_head, line_chain, line_integrated_scopes
            )
        retract_bases = [
            target.base_commit for target in targets if target.scope_id in line_integrated_scopes
        ]
        retract_commit = current_head
        if retract_bases:
            earliest = await self._coordinator.earliest_line_commit(current_head, retract_bases)
            if earliest is None:
                raise WorkspaceManagerError("撤回目标不在当前集成线上，无法定回退点")
            retract_commit = earliest
        plan = await self._plan_retraction(scope_ids, order_pairs, retract_commit)
        async with self._quiesced(root_id):
            # 闸门内复核：头与根代次仍与校验时一致，否则按分叉拒绝
            if await self._repository.resolve_ref(ROOT_INTEGRATION_REF) != current_head:
                raise WorkspaceManagerError("集成头在受理后发生变化，回退拒绝（分叉）")
            await self._tree.require_root_epoch(expected_root_epoch)
            # 根检出干净在排空后复核：排空只等后台写者到达可暂停点，其已
            # 写内容留在盘上，reset 会直接丢弃——受理与进闸之间到达的写
            # 入同样须先经集成落账
            if not await self._coordinator.root_status_clean(
                root_checkout, self._manifest.git_line_commit_exclude_specs()
            ):
                raise WorkspaceManagerError("根检出存在未提交变化，先经集成落账再回退")
            if self._inner_git:
                return await self._retract_with_inner_git(
                    client_op_id=client_op_id,
                    plan=plan,
                    retract_commit=retract_commit,
                    current_head=current_head,
                    expected_root_epoch=expected_root_epoch,
                    root=root,
                    root_checkout=root_checkout,
                    canonical=canonical,
                )
            await self._oplog.begin(
                client_op_id=client_op_id,
                op_kind="retract_integration_line",
                expected_old_head=current_head,
                scope_epoch=root.scope_epoch,
                root_epoch=expected_root_epoch,
                metadata={
                    "targets": canonical,
                    "target_commit": retract_commit,
                    "invalidated": [item.scope_id for item in plan.invalidated],
                    "preserved": [step.scope_id for step in plan.preserved],
                },
            )
            try:
                new_head = await self._coordinator.retract_line_to(
                    target_commit=retract_commit,
                    replay=plan.preserved,
                    merge_pathspecs=self._manifest.git_diff_restriction_specs(),
                    client_op_id=client_op_id,
                )
            except Exception:
                # 新线只在对象库内构造、引用未动：意图当场放弃，同操作号可重试；
                # 留着 prepared 意图会让重试被「未完成」挡到下次深度恢复
                await self._oplog.abandon(client_op_id)
                raise
            await self._oplog.record_new_head(client_op_id, new_head)
            await self._coordinator.advance_root_checkout(root_checkout, new_head)
            # 根代次只随线动：线未动（目标集全为空集成）时不推进，
            # 活动写者基线仍属当前代次、集成不被旧代次拒绝
            if new_head != current_head:
                new_root_epoch = await self._tree.advance_root_epoch(
                    expected_root_epoch=expected_root_epoch
                )
            else:
                new_root_epoch = expected_root_epoch
            abandoned: list[tuple[str, int]] = []
            for record in plan.invalidated:
                items, _backups = await self._abandon_scope_physically(record)
                abandoned.extend((item.scope_id, item.new_scope_epoch) for item in items)
            result = IntegrationLineRetracted(
                new_root_head=new_head,
                new_root_epoch=new_root_epoch,
                target_commit=retract_commit,
                invalidated=tuple(abandoned),
                preserved=tuple(step.scope_id for step in plan.preserved),
            )
            await self._oplog.commit(
                client_op_id,
                result={
                    "new_root_head": new_head,
                    "new_root_epoch": new_root_epoch,
                    "target_commit": retract_commit,
                    "invalidated": abandoned,
                    "preserved": list(result.preserved),
                },
            )
        return result

    async def _replay_source(self, step: ReplayStep) -> InnerReplaySource:
        """把一个保留写者的重放步补齐内层素材：建区快照、终态快照与原集成提交。"""
        record = await self._require_scope(step.scope_id)
        base = await self._scope_inner_snapshot(step.scope_id, record.scope_epoch, "base")
        head = await self._scope_inner_snapshot(step.scope_id, record.scope_epoch, "head")
        if base is None or head is None:
            raise WorkspaceManagerError(f"保留者缺少内层 git 快照，无法重放：{step.scope_id}")
        return InnerReplaySource(
            scope_id=step.scope_id,
            base_snapshot=base,
            head_snapshot=head,
            merge_commit=await self._scope_inner_snapshot(
                step.scope_id, record.scope_epoch, "merge"
            ),
        )

    async def _retract_with_inner_git(
        self,
        *,
        client_op_id: str,
        plan: _RetractionPlan,
        retract_commit: str,
        current_head: str,
        expected_root_epoch: int,
        root: ScopeRecord,
        root_checkout: Path,
        canonical: list[list[str]],
    ) -> IntegrationLineRetracted:
        """内层 git 托管下的集成线回退（两阶段）。

        阶段 1 在闸门内构造：外层新线（含每个重放步的集成树）与内层线（自回退点
        的线点快照起按原集成序重放保留者）都只产生对象，任一冲突零改动拒绝。
        阶段 2 先备份被失效的两条线段，记下两条线的新头后同批发布，再做根检出
        同步、集成点检查点行与失效作用域废弃。
        """
        line_steps = await self._coordinator.retract_line_steps(
            target_commit=retract_commit,
            replay=plan.preserved,
            merge_pathspecs=self._manifest.git_diff_restriction_specs(),
            client_op_id=client_op_id,
        )
        new_head = line_steps[-1].commit if line_steps else retract_commit
        point = await self._repository.resolve_ref(inner_point_ref(retract_commit))
        if point is None:
            raise WorkspaceManagerError(f"回退点缺少内层 git 快照：{retract_commit}")
        sources = [await self._replay_source(step) for step in plan.preserved]
        try:
            inner_plan = await self._inner_line.plan_retraction(
                point_snapshot=point,
                steps=list(zip(line_steps, sources, strict=True)),
                client_op_id=client_op_id,
            )
        except InnerGitConflictError as exc:
            raise WorkspaceManagerError(
                f"保留者内层 git 重放冲突（{exc.kind.value}）：{exc.detail}；"
                f"冲突引用 {list(exc.conflict_refs)}"
                "（可将其一并纳入回滚目标，或改为从头运行）"
            ) from exc
        invalidated = [record.scope_id for record in plan.invalidated]
        preserved = [step.scope_id for step in plan.preserved]
        targets = [
            *inner_plan.targets,
            await self._inner_line.point_target(new_head, inner_plan.root_snapshot),
        ]
        line_backup: InnerGitBackup | None = None
        if new_head != current_head:
            # 被失效的两条线段先备份：内层是一个记录旧线头与旧根引用的快照，外层是旧线头
            line_backup = self._line_backup_of(root, client_op_id)
            await self._inner_line.backup_root_state(line_backup.backup_ref)
            await self._repository.inner.update_refs(
                [f"update {line_backup.workspace_backup_ref} {current_head}"]
            )
        await self._oplog.begin(
            client_op_id=client_op_id,
            op_kind="retract_integration_line",
            expected_old_head=current_head,
            scope_epoch=root.scope_epoch,
            root_epoch=expected_root_epoch,
            metadata={
                "targets": canonical,
                "target_commit": retract_commit,
                "invalidated": invalidated,
                "preserved": preserved,
                "expected_inner_head": inner_plan.old_line or "",
                "new_inner_head": inner_plan.new_line or "",
                "inner_snapshot": inner_plan.root_snapshot,
                "inner_refs": [[target.ref, target.new, target.old] for target in targets],
                # 线段备份先于意图落定：补账路径据此把备份引用带回回执
                "inner_line_backup": (
                    [line_backup.backup_ref, line_backup.workspace_backup_ref]
                    if line_backup is not None
                    else None
                ),
            },
        )
        # 两条线的新头都是预先构造的提交：先记新头再发布，崩溃后恢复据此前滚补齐
        await self._oplog.record_new_head(client_op_id, new_head)
        await self._oplog.record_inner_head(client_op_id, inner_plan.new_line or "")
        await self._inner_line.publish_retraction(
            inner_plan,
            outer_head=new_head,
            current_head=current_head,
            extra_targets=targets[len(inner_plan.targets) :],
        )
        await self._coordinator.advance_root_checkout(root_checkout, new_head)
        await self._record_integration_checkpoint(
            outer_head=new_head,
            inner_snapshot=inner_plan.root_snapshot,
            status="retracted",
        )
        new_root_epoch = (
            await self._tree.advance_root_epoch(expected_root_epoch=expected_root_epoch)
            if new_head != current_head
            else expected_root_epoch
        )
        abandoned, backups = await self._abandon_invalidated(invalidated)
        if line_backup is not None:
            backups.insert(0, line_backup)
        result = IntegrationLineRetracted(
            new_root_head=new_head,
            new_root_epoch=new_root_epoch,
            target_commit=retract_commit,
            invalidated=tuple(abandoned),
            preserved=tuple(preserved),
            inner_git_backups=tuple(backups),
        )
        await self._oplog.commit(
            client_op_id,
            result={
                "new_root_head": new_head,
                "new_root_epoch": new_root_epoch,
                "target_commit": retract_commit,
                "invalidated": abandoned,
                "preserved": preserved,
                # 备份引用随结果落账：崩溃后同操作号重放的回执才能带回它们
                **({"inner_git_backups": _backup_refs(backups)} if self._inner_git else {}),
            },
        )
        return result

    async def _abandon_invalidated(
        self, scope_ids: Sequence[str]
    ) -> tuple[list[tuple[str, int]], list[InnerGitBackup]]:
        """逐个废弃失效作用域：已废弃的只取当前代次并读回已有备份，其余先备份再换代、移除工作区。"""
        abandoned: list[tuple[str, int]] = []
        backups: list[InnerGitBackup] = []
        for scope_id in scope_ids:
            settled = await self._tree.get_scope(scope_id)
            if settled is None:
                continue  # 不在记录内
            if settled.state is ScopeState.DISCARDED:
                abandoned.append((settled.scope_id, settled.scope_epoch))  # 崩溃前已废弃过
                backups.extend(
                    await self._backups_on_disk(
                        [(settled.scope_id, settled.scope_epoch, settled.abandon_op_id)]
                    )
                )
                continue
            items, made = await self._abandon_scope_physically(settled)
            abandoned.extend((item.scope_id, item.new_scope_epoch) for item in items)
            backups.extend(made)
        return abandoned, backups

    async def _complete_inner_retraction(self, operation: SagaOperation, new_head: str) -> None:
        """内层 git 托管下回退的内层侧补账：引用前滚到已记目标、根内层 HEAD 落定、集成点检查点行。"""
        snapshot = str(operation.metadata.get("inner_snapshot") or "")
        if not snapshot:
            raise WorkspaceManagerError(f"回退操作缺少内层快照记录：{operation.client_op_id}")
        raw_targets = operation.metadata.get("inner_refs", [])
        targets = [
            RefTarget(str(ref), str(new), str(old))
            for ref, new, old in (raw_targets if isinstance(raw_targets, list) else [])
        ]
        try:
            await self._inner_line.ensure_refs(targets)
        except InnerGitConflictError as exc:
            raise WorkspaceManagerError(
                f"回退操作 {operation.client_op_id} 的内层引用与记录对不上账：{exc.detail}"
            ) from exc
        await self._inner_line.apply_root_head(
            (await self._repository.inner.manifest(snapshot)).head
        )
        await self._record_integration_checkpoint(
            outer_head=new_head, inner_snapshot=snapshot, status="retracted"
        )

    def _retract_cached_or_reject(
        self,
        existing: SagaOperation,
        *,
        canonical_targets: list[list[str]],
        expected_root_epoch: int,
    ) -> IntegrationLineRetracted:
        """同操作号重放：已收尾按参数一致（规范形目标集）返回原结果，其余显式拒绝。"""
        metadata = existing.metadata
        consistent = (
            existing.op_kind == "retract_integration_line"
            and metadata.get("targets") == canonical_targets
            and existing.root_epoch == expected_root_epoch
        )
        if not consistent:
            raise WorkspaceManagerError(f"操作号已绑定不同的回退请求：{existing.client_op_id}")
        if existing.phase is not OperationPhase.COMMITTED:
            raise WorkspaceManagerError(
                f"回退操作未收尾（{existing.phase.value}），须经崩溃恢复核对后重试"
            )
        payload = existing.result
        if not isinstance(payload, dict):
            raise WorkspaceManagerError(f"已收尾回退缺少结果账：{existing.client_op_id}")
        return IntegrationLineRetracted(
            new_root_head=str(payload["new_root_head"]),
            new_root_epoch=int(payload["new_root_epoch"]),
            target_commit=str(payload["target_commit"]),
            invalidated=tuple((str(i[0]), int(i[1])) for i in payload.get("invalidated", ())),
            preserved=tuple(str(i) for i in payload.get("preserved", ())),
            inner_git_backups=_backups_of(payload.get("inner_git_backups")),
        )

    async def _validate_retract_target(
        self,
        target: RetractTarget,
        current_head: str,
        line_chain: set[str],
        line_integrated_scopes: set[str],
    ) -> None:
        """单个撤回目标校验：在册、属当前集成线、是当前头祖先、区间无自建变更。

        全部为只读判定——任一不满足时本次回退零改动（校验先于闸门与
        一切落账）。通过但未改动文件的目标在集成线上没有集成提交，免
        线位置与区间校验（其建区基线不作为回退点）。
        """
        target_scope_id = target.scope_id
        target_commit = target.base_commit
        record = await self._require_scope(target_scope_id)
        if record.parent_scope_id != self._tree.root_scope_id:
            raise WorkspaceManagerError(f"回退目标必须是集成线的直接写者：{target_scope_id}")
        if record.state not in (ScopeState.INTEGRATED, ScopeState.RELEASED):
            raise WorkspaceManagerError(
                f"回退目标未集成：{target_scope_id}（{record.state.value}）"
            )
        if not await self._coordinator.commit_exists(target_commit):
            raise WorkspaceManagerError(f"回退目标提交不存在于私有仓：{target_commit}")
        if target_scope_id not in line_integrated_scopes:
            # 线上无集成提交按空集成处理，须以分支事实核对（防解析错位）
            await self._verify_empty_integration(record)
            return
        if target_commit not in line_chain:
            raise WorkspaceManagerError(f"回退目标不属于当前集成线：{target_commit}")
        if target_commit == current_head or not await self._coordinator.is_ancestor(
            target_commit, current_head
        ):
            raise WorkspaceManagerError(f"回退目标不是当前集成头的（严格）祖先：{target_commit}")
        dirty_paths = await self._coordinator.changed_paths(
            target_commit,
            current_head,
            self._manifest.git_writer_local_specs(),
        )
        if dirty_paths:
            raise WorkspaceManagerError(
                f"回退区间含自建路径变更，拒绝回退：{sorted(dirty_paths)[:5]}"
            )

    async def _plan_retraction(
        self,
        target_scope_ids: Sequence[str],
        order_pairs: Sequence[tuple[str, str]],
        retract_commit: str,
    ) -> _RetractionPlan:
        """失效集计算（谱系判据）与保留者重放序解析。

        谱系基准是各撤回目标的集成提交（其成果进入集成线的那个提交，自
        线历史解析，同目标多次集成取最早），不是回退点——回退点只定线
        回退到哪。已集成写者的建区基线祖先链含任一目标集成提交即失效重
        跑；不含则保留，重放判据取其最晚一条集成提交（同目标多次集成、
        回退点居中时最早一条不代表线上现状）——最晚集成提交严格晚于回
        退点的按原集成序重放，其余（回退点之前的集成、线上无集成提交的
        空集成）原样保留不重放；基于失效基线的活动写者一并废弃。
        """
        root_id = self._tree.root_scope_id or ""
        target_set = set(target_scope_ids)
        invalidated: list[ScopeRecord] = []
        preserved: list[ReplayStep] = []
        order = {scope_id: index for index, (scope_id, _commit) in enumerate(order_pairs)}
        integration_commits: dict[str, str] = {}
        for scope_id, commit in order_pairs:
            # 集成序按时间正序，持续覆盖即取最晚一条（重放判据用）
            integration_commits[scope_id] = commit
        pivots: dict[str, str] = {}
        for scope_id, commit in order_pairs:
            if scope_id in target_set and scope_id not in pivots:
                pivots[scope_id] = commit
        for record in await self._tree.list_all_scopes():
            if record.parent_scope_id != root_id or record.scope_id in target_set:
                continue
            if record.scope_kind is not ScopeKind.MAIN_WRITER:
                continue
            base = record.integration_base_commit or ""
            consumed = bool(base) and await self._consumed_by_any_target(pivots.values(), base)
            if record.state in (ScopeState.INTEGRATED, ScopeState.RELEASED):
                if consumed:
                    invalidated.append(record)
                else:
                    # 保留者只需重放被回退撤下的集成：最晚集成提交不晚于
                    # 回退点的（历史原样在线）不重放；线上无集成提交的空
                    # 集成保留者原样保留
                    integration = integration_commits.get(record.scope_id)
                    if integration is None:
                        await self._verify_empty_integration(record)
                    elif not await self._coordinator.is_ancestor(integration, retract_commit):
                        preserved.append(await self._replay_step(record))
            elif record.state in (ScopeState.ACTIVE, ScopeState.AWAITING_INTEGRATION) and consumed:
                invalidated.append(record)
        target_records = [await self._require_scope(scope_id) for scope_id in target_scope_ids]
        preserved.sort(key=lambda step: order[step.scope_id])
        return _RetractionPlan(
            invalidated=[*target_records, *invalidated],
            preserved=preserved,
        )

    async def _consumed_by_any_target(self, pivots: Iterable[str], base_commit: str) -> bool:
        """基线谱系是否含任一撤回目标的集成提交（谱系判据）。"""
        for pivot in pivots:
            if await self._coordinator.is_ancestor(pivot, base_commit):
                return True
        return False

    async def _verify_empty_integration(self, record: ScopeRecord) -> None:
        """核对线上无集成提交的作用域确为空集成。

        集成序解析依赖提交信息前缀；分支对建区基线仍带集成路径变更而
        线上无集成提交时说明解析错位，显式拒绝而非静默按空集成跳过。
        """
        if not record.workspace_ref or not record.integration_base_commit:
            raise WorkspaceManagerError(f"作用域缺少工作区或基线引用：{record.scope_id}")
        _path, branch = self._parse_workspace_ref(record.workspace_ref)
        head = await self._repository.resolve_ref(f"refs/heads/{branch}") if branch else None
        if head is None:
            raise WorkspaceManagerError(f"作用域分支缺失，无法核对空集成：{record.scope_id}")
        changed = await self._coordinator.changed_paths(
            record.integration_base_commit,
            head,
            self._manifest.git_diff_restriction_specs(),
        )
        if changed:
            raise WorkspaceManagerError(
                f"线上无集成提交但作用域分支带集成路径变更：{record.scope_id}"
            )

    async def _replay_step(self, record: ScopeRecord) -> ReplayStep:
        """把一个保留写者解析为重放步：分支头存在且在册可解析。"""
        if not record.workspace_ref:
            raise WorkspaceManagerError(f"保留写者缺少工作区引用：{record.scope_id}")
        _path, branch = self._parse_workspace_ref(record.workspace_ref)
        head = await self._repository.resolve_ref(f"refs/heads/{branch}") if branch else None
        if head is None:
            raise WorkspaceManagerError(
                f"保留写者分支缺失，对不上账：{record.scope_id}（{branch}）"
            )
        return ReplayStep(
            scope_id=record.scope_id,
            base_commit=record.integration_base_commit or "",
            head_commit=head,
        )

    async def commit_scope_terminal(self, scope_id: str) -> tuple[str, str]:
        """闸门内提交作用域未提交状态为终态执行态，返回提交与分支。

        单步 git 提交自身原子，崩溃间隙只产生孤儿提交、无账可错位，
        不入操作日志；检查点行由调用方在其后落账。
        """
        return await self.commit_scope_state(scope_id, message=f"scope {scope_id} terminal state")

    async def commit_scope_state(self, scope_id: str, *, message: str) -> tuple[str, str]:
        """闸门内提交作用域当前文件态：不入检查点的路径不落提交。

        返回提交与分支；检查点行由调用方在其后落账。
        """
        record = await self._require_scope(scope_id)
        if record.scope_kind is ScopeKind.ROOT:
            raise WorkspaceManagerError("根作用域无终态执行态提交")
        if record.state is not ScopeState.ACTIVE:
            raise WorkspaceManagerError(
                f"作用域非活动态不能提交状态：{scope_id}（{record.state.value}）"
            )
        path, branch = self._require_workspace(record)
        writer_target = self._target_for(record)
        async with self._quiesced(scope_id):
            commit = await self._coordinator.commit_pending_state(
                writer_target,
                exclude_pathspecs=self._manifest.git_scope_commit_exclude_specs(),
                message=message,
            )
            if self._inner_git:
                # 内层快照紧跟外层提交：检查点行由调用方在其后落账
                snapshot = await self._repository.inner.capture(
                    path / ".git",
                    work_tree=path,
                    label=f"{scope_id} terminal e{record.scope_epoch}",
                )
                await self._repository.inner.update_refs(
                    [
                        f"update {self._scope_mirror_ref(scope_id, record.scope_epoch, 'head')} {snapshot}"
                    ]
                )
        return commit, branch

    async def _integrate_with_inner_git(
        self,
        *,
        request: IntegrateScope,
        record: ScopeRecord,
        parent: ScopeRecord,
        integration_base_commit: str,
        writer_target: WorkspaceTarget,
        parent_target: WorkspaceTarget,
    ) -> ScopeIntegrated | ScopeIntegrationRejected:
        """内层 git 托管下的集成（两阶段）。

        阶段 1 在闸门内做外层文件计划与内层计划：全部是只读判定与对象构造，
        文件冲突与四类内层冲突都在引用移动之前判定、零改动拒绝。阶段 2 把外层
        线头与内层全部引用放进同一个事务发布，随后同步根检出、落集成点检查点行。
        """
        message = f"integrate {record.scope_id}\n\n{operation_marker(request.client_op_id)}"
        async with (
            self._quiesced(record.scope_id),
            self._quiesced(parent.scope_id),
        ):
            writer_head = await self._coordinator.commit_pending_state(
                writer_target,
                exclude_pathspecs=self._manifest.git_scope_commit_exclude_specs(),
                message=f"scope {record.scope_id} terminal state",
            )
            parent_head = await self._coordinator.commit_pending_state(
                parent_target,
                exclude_pathspecs=self._parent_state_exclude_pathspecs(parent),
                message=f"parent state before integrating {record.scope_id}",
            )
            planned = await self._plan_inner_integration(
                scope_id=record.scope_id,
                scope_epoch=record.scope_epoch,
                parent_scope_id=parent.scope_id,
                integration_base_commit=integration_base_commit,
                writer_head=writer_head,
                parent_head=parent_head,
                writer_target=writer_target,
                message=message,
                client_op_id=request.client_op_id,
            )
            if isinstance(planned, IntegrationConflict):
                await self._tree.set_state(record.scope_id, ScopeState.CONFLICTED)
                self._claims.release(record.scope_id)
                return ScopeIntegrationRejected(
                    scope_id=record.scope_id,
                    parent_scope_id=parent.scope_id,
                    conflict=planned,
                )
            inner_plan, file_plan = planned
            await self._oplog.begin(
                client_op_id=request.client_op_id,
                op_kind="integrate_scope",
                expected_old_head=parent_head,
                scope_epoch=record.scope_epoch,
                root_epoch=record.root_epoch,
                metadata={
                    "scope_id": record.scope_id,
                    "parent_scope_id": parent.scope_id,
                    "writer_head": writer_head,
                    "integration_base_commit": integration_base_commit,
                    "expected_inner_head": inner_plan.old_line or "",
                    "new_inner_head": inner_plan.new_line or "",
                    "inner_snapshot": inner_plan.root_snapshot,
                },
            )
            try:
                await self._inner_line.publish_integration(inner_plan, parent_head=parent_head)
            except Exception:
                # 引用事务整体失败即两条线都没动：意图当场放弃，同操作号可重试。
                # 事务已落定而其后步骤失败的情形不走这里，由恢复按双头核对补账
                if await self._repository.resolve_ref(ROOT_INTEGRATION_REF) == parent_head:
                    await self._oplog.abandon(request.client_op_id)
                raise
            await self._oplog.record_new_head(request.client_op_id, inner_plan.outer_head)
            await self._oplog.record_inner_head(request.client_op_id, inner_plan.new_line or "")
            await self._settle_integration(
                inner_plan, root_checkout=parent_target.path, status="ok"
            )
            await self._tree.set_state(record.scope_id, ScopeState.INTEGRATED)
            self._claims.release(record.scope_id)
            await self._oplog.commit(
                request.client_op_id,
                result={
                    "new_parent_head": inner_plan.outer_head,
                    "integrated_paths": list(file_plan.integrated_paths),
                    "inner_line_head": inner_plan.new_line,
                    "inner_snapshot": inner_plan.root_snapshot,
                },
            )
        return ScopeIntegrated(
            scope_id=record.scope_id,
            parent_scope_id=parent.scope_id,
            new_parent_head=inner_plan.outer_head,
            integrated_paths=file_plan.integrated_paths,
        )

    async def _settle_integration(
        self,
        plan: InnerIntegrationPlan,
        *,
        root_checkout: Path,
        status: str,
    ) -> None:
        """引用发布之后的幂等收尾：根内层 HEAD 落定、根检出同步、集成点检查点行。

        正常流程与崩溃补账走同一入口，各步重复执行无副作用。
        """
        await self._inner_line.apply_root_head(
            (await self._repository.inner.manifest(plan.root_snapshot)).head
        )
        if plan.outer_head != plan.parent_head:
            await self._coordinator.advance_root_checkout(root_checkout, plan.outer_head)
        await self._record_integration_checkpoint(
            outer_head=plan.outer_head, inner_snapshot=plan.root_snapshot, status=status
        )

    async def _plan_inner_integration(
        self,
        *,
        scope_id: str,
        scope_epoch: int,
        parent_scope_id: str,
        integration_base_commit: str,
        writer_head: str,
        parent_head: str,
        writer_target: WorkspaceTarget,
        message: str,
        client_op_id: str,
    ) -> IntegrationConflict | tuple[InnerIntegrationPlan, IntegrationPlan]:
        """阶段 1：外层文件计划与内层计划的只读判定与对象构造。"""
        base_snapshot = await self._scope_inner_snapshot(scope_id, scope_epoch, "base")
        head_snapshot = await self._scope_inner_snapshot(scope_id, scope_epoch, "head")
        if base_snapshot is None or head_snapshot is None:
            raise WorkspaceManagerError(f"作用域缺少内层 git 快照，无法集成：{scope_id}")
        gitlinks = await self._coordinator.list_gitlinks(writer_target)
        if gitlinks:
            return self._inner_conflict(
                kind=CONFLICT_INNER_NESTED,
                paths=gitlinks,
                scope_id=scope_id,
                parent_scope_id=parent_scope_id,
                base_commit=integration_base_commit,
                writer_head=writer_head,
                parent_head=parent_head,
            )
        file_plan = await self._coordinator.plan_writer_integration(
            writer_scope_id=scope_id,
            parent_scope_id=parent_scope_id,
            base_commit=integration_base_commit,
            writer_head=writer_head,
            parent_head=parent_head,
            merge_pathspecs=self._manifest.git_diff_restriction_specs(),
        )
        if isinstance(file_plan, IntegrationConflict):
            return file_plan
        outer_head = (
            parent_head
            if file_plan.merged_tree is None
            else await self._coordinator.build_commit(
                tree=file_plan.merged_tree, parents=[parent_head], message=message
            )
        )
        try:
            inner_plan = await self._inner_line.plan_integration(
                outer_head=outer_head,
                parent_head=parent_head,
                scope_id=scope_id,
                scope_epoch=scope_epoch,
                scope_base=base_snapshot,
                scope_head=head_snapshot,
                plan=file_plan,
                writer_paths=file_plan.integrated_paths,
                writer_target=writer_target,
                client_op_id=client_op_id,
            )
        except InnerGitConflictError as exc:
            return self._inner_conflict(
                kind=exc.kind.value,
                refs=exc.conflict_refs,
                scope_id=scope_id,
                parent_scope_id=parent_scope_id,
                base_commit=integration_base_commit,
                writer_head=writer_head,
                parent_head=parent_head,
            )
        return inner_plan, file_plan

    @staticmethod
    def _inner_conflict(
        *,
        kind: str,
        scope_id: str,
        parent_scope_id: str,
        base_commit: str,
        writer_head: str,
        parent_head: str,
        paths: Sequence[str] = (),
        refs: Sequence[str] = (),
    ) -> IntegrationConflict:
        """内层 git 冲突的拒绝 payload：冲突项是引用名，嵌套仓冲突用 gitlink 路径。"""
        return IntegrationConflict(
            conflict_paths=tuple(paths),
            writer_scope_id=scope_id,
            parent_scope_id=parent_scope_id,
            base_commit=base_commit,
            writer_head=writer_head,
            parent_head=parent_head,
            conflict_kind=kind,
            conflict_refs=tuple(refs),
        )

    def _scope_mirror_ref(self, scope_id: str, epoch: int, tail: str) -> str:
        """作用域的内层镜像引用（base / head / merge）。"""
        return inner_scope_ref(self._repository.escape_scope_key(scope_id), epoch, tail)

    async def _scope_inner_snapshot(self, scope_id: str, epoch: int, tail: str) -> str | None:
        """取作用域的内层镜像快照；镜像未登记返回 None。"""
        return await self._repository.resolve_ref(self._scope_mirror_ref(scope_id, epoch, tail))

    async def _record_integration_checkpoint(
        self, *, outer_head: str, inner_snapshot: str, status: str
    ) -> None:
        """落集成点检查点行（经树运行时注入的入口；未注入时跳过，如纯管理器装配）。"""
        if self._integration_recorder is not None:
            await self._integration_recorder(
                outer_head=outer_head, inner_snapshot=inner_snapshot, status=status
            )

    async def abandon_scope(self, request: AbandonScope) -> ScopeAbandoned:
        """废弃作用域及后代：记录各自换代一次并落表，随后移除工作区。

        目标已被同一操作号废弃在预期代次的下一代，说明同一请求在崩溃前
        已经换代、回执未达：按原结果回执，不再换代。操作号不同即他者先行
        废弃，照旧按代次不符拒绝。
        """
        target = await self._require_scope(request.scope_id)
        if target.scope_kind is ScopeKind.ROOT:
            raise WorkspaceManagerError("根作用域不可废弃")
        replayed = (
            target.state is ScopeState.DISCARDED
            and target.abandon_op_id == request.client_op_id
            and target.scope_epoch == request.expected_scope_epoch + 1
        )
        if replayed:
            abandoned, backups = await self._replayed_abandonment(target, request.client_op_id)
        else:
            abandoned, backups = await self._abandon_scope_physically(
                await self._tree.require_scope_epoch(
                    request.scope_id, request.expected_scope_epoch
                ),
                abandon_op_id=request.client_op_id,
            )
        return ScopeAbandoned(
            scope_id=request.scope_id,
            new_scope_epoch=abandoned[0].new_scope_epoch,
            abandoned_descendants=tuple(
                (item.scope_id, item.new_scope_epoch) for item in abandoned[1:]
            ),
            inner_git_backups=backups,
        )

    async def _replayed_abandonment(
        self, target: ScopeRecord, abandon_op_id: str
    ) -> tuple[list[AbandonedScope], tuple[InnerGitBackup, ...]]:
        """废弃请求重放的回执素材：目标与已废弃的后代各取当前代次，备份按确定性引用名读回。"""
        abandoned = [AbandonedScope(scope_id=target.scope_id, new_scope_epoch=target.scope_epoch)]
        abandoned.extend(
            AbandonedScope(scope_id=record.scope_id, new_scope_epoch=record.scope_epoch)
            for record in await self._tree.list_descendants(target.scope_id)
            if record.state is ScopeState.DISCARDED
        )
        backups = await self._backups_on_disk(
            (item.scope_id, item.new_scope_epoch, abandon_op_id) for item in abandoned
        )
        return abandoned, backups

    def _line_backup_of(self, root: ScopeRecord, client_op_id: str) -> InnerGitBackup:
        """被失效线段的备份引用（以根作用域名义；引用名按根代次与操作号确定）。"""
        key = self._repository.escape_scope_key("line")
        return InnerGitBackup(
            scope_id=root.scope_id,
            scope_epoch=root.root_epoch,
            backup_ref=inner_backup_ref(key, root.root_epoch, client_op_id),
            workspace_backup_ref=workspace_backup_ref(key, root.root_epoch, client_op_id),
        )

    def _scope_backup_of(
        self, scope_id: str, new_epoch: int, abandon_op_id: str | None
    ) -> InnerGitBackup:
        """一个作用域在某次废弃里的备份引用（名字按作用域、新代次与操作号确定）。"""
        key = self._repository.escape_scope_key(scope_id)
        return InnerGitBackup(
            scope_id=scope_id,
            scope_epoch=new_epoch,
            backup_ref=inner_backup_ref(key, new_epoch, abandon_op_id),
            workspace_backup_ref=workspace_backup_ref(key, new_epoch, abandon_op_id),
        )

    async def _backups_on_disk(
        self, items: Iterable[tuple[str, int, str | None]]
    ) -> tuple[InnerGitBackup, ...]:
        """按确定性的引用名读回崩溃前已生成的备份；没有备份的作用域不在内。"""
        if not self._inner_git:
            return ()
        found: list[InnerGitBackup] = []
        for scope_id, epoch, abandon_op_id in items:
            backup = self._scope_backup_of(scope_id, epoch, abandon_op_id)
            if await self._repository.resolve_ref(backup.backup_ref) is not None:
                found.append(backup)
        return tuple(found)

    async def _abandon_scope_physically(
        self, target: ScopeRecord, *, abandon_op_id: str | None = None
    ) -> tuple[list[AbandonedScope], tuple[InnerGitBackup, ...]]:
        """记录各自换代一次并落表，随后才移除目标及后代工作区。

        内层 git 托管下先为仍在盘的工作区各留一份内层与文件状态备份——引用名
        按新代次与操作号确定，崩溃后恢复按同一名字核对——备份不出即不废弃。
        返回换代清单与备份引用（与换代清单同序，没有备份的作用域不在内）。
        """
        family = (target, *await self._tree.list_descendants(target.scope_id))
        backups: dict[str, InnerGitBackup] = {}
        if self._inner_git:
            for record in family:
                backup = await self._backup_scope(
                    record, new_epoch=record.scope_epoch + 1, abandon_op_id=abandon_op_id
                )
                if backup is not None:
                    backups[record.scope_id] = backup
        abandoned = await self._tree.abandon_scope(
            target.scope_id, expected_scope_epoch=target.scope_epoch, abandon_op_id=abandon_op_id
        )
        for item in abandoned:
            self._claims.release(item.scope_id)
        for record in family:
            await self._release_workspace_if_present(record)
        return abandoned, tuple(
            backups[item.scope_id] for item in abandoned if item.scope_id in backups
        )

    async def _backup_scope(
        self, record: ScopeRecord, *, new_epoch: int, abandon_op_id: str | None
    ) -> InnerGitBackup | None:
        """废弃前备份一个作用域：内层状态落成快照，文件状态落成提交，各挂一个备份引用。

        new_epoch 是废弃后的代次（备份引用名按它确定）；工作区已不在盘即无物
        可备（如已释放的作用域只做记录换代）。
        """
        if record.workspace_ref is None:
            return None
        path, _branch = self._parse_workspace_ref(record.workspace_ref)
        if not path.exists():
            return None
        backup = self._scope_backup_of(record.scope_id, new_epoch, abandon_op_id)
        git_dir = path / ".git"
        if git_dir.is_dir():
            snapshot = await self._repository.inner.capture(
                git_dir,
                work_tree=path,
                label=f"{record.scope_id} backup e{new_epoch}",
            )
        else:
            # 内层仓已不在：退回废弃前那一代的镜像快照
            snapshot = await self._scope_inner_snapshot(
                record.scope_id, new_epoch - 1, "head"
            ) or await self._scope_inner_snapshot(record.scope_id, new_epoch - 1, "base")
        if snapshot is None:
            raise WorkspaceManagerError(
                f"作用域 {record.scope_id} 的内层 git 仓缺失且没有可用的内层快照，"
                f"拒绝删除工作区：{path}"
            )
        files_commit = await self._coordinator.build_state_commit(
            self._target_for(record),
            exclude_pathspecs=self._manifest.git_scope_commit_exclude_specs(),
            message=f"scope {record.scope_id} backup before abandon",
        )
        await self._repository.inner.update_refs(
            [
                f"update {backup.backup_ref} {snapshot}",
                f"update {backup.workspace_backup_ref} {files_commit}",
            ]
        )
        return backup

    async def _release_workspace_if_present(self, record: ScopeRecord) -> None:
        """作用域的工作区仍在盘则移除（分支保留）；没有工作区引用则跳过。"""
        if record.workspace_ref is None:
            return
        path, _branch = self._parse_workspace_ref(record.workspace_ref)
        if path.exists():
            await self.remove_workspace(path)

    async def ensure_abandon_backup(self, record: ScopeRecord) -> None:
        """已废弃作用域的工作区仍在盘时，移除前核对备份引用；缺失则按记录的操作号补备份。

        备份先于换代落表，正常流程不会走到补备份；内层仓已损坏到无法备份时
        拒绝移除（上抛），不丢任何提交。
        """
        if not self._inner_git:
            return
        backup = self._scope_backup_of(record.scope_id, record.scope_epoch, record.abandon_op_id)
        if await self._repository.resolve_ref(backup.backup_ref) is not None:
            return
        await self._backup_scope(
            record, new_epoch=record.scope_epoch, abandon_op_id=record.abandon_op_id
        )

    async def remove_workspace(self, path: Path) -> None:
        """移除作用域工作区：worktree 形态连登记元数据一并移除，普通目录形态直接删目录。"""
        if self._inner_git:
            await self._repository.remove_workspace_dir(path)
        else:
            await self._coordinator.release_worktree(path)

    async def release_scope(self, scope_id: str) -> ScopeRecord:
        """回收工作区：已集成者记录先转已释放并落表，随后裁剪工作树，分支保留。"""
        record = await self._require_scope(scope_id)
        if record.scope_kind is ScopeKind.ROOT:
            raise WorkspaceManagerError("根作用域不可释放")
        if record.state not in (ScopeState.INTEGRATED, ScopeState.DISCARDED):
            raise WorkspaceManagerError(
                f"作用域当前状态不可释放：{record.scope_id}（{record.state.value}）"
            )
        if record.state is ScopeState.INTEGRATED:
            record = await self._tree.set_state(scope_id, ScopeState.RELEASED)
        await self._release_workspace_if_present(record)
        self._claims.release(scope_id)
        return record

    async def get_scope(self, scope_id: str) -> ScopeRecord | None:
        """查询作用域记录行。"""
        return await self._tree.get_scope(scope_id)

    def restore_claims(self, scope_id: str, claims: tuple[str, ...]) -> None:
        """崩溃恢复后补登记作用域的声明写路径（出生声明的记录重建）。"""
        if claims:
            self._claims.register(scope_id, claims)

    async def complete_integration_ledger(self, operation: SagaOperation) -> None:
        """集成的崩溃补账：集成已生效的作用域行转已集成。

        只在操作日志按父作用域引用核对通过后调用；行已是已集成或已
        释放即崩溃前已落账，跳过。行与操作对不上（作用域不在记录内、
        代次不符或不在待集成态）显式失败。
        """
        if operation.op_kind != "integrate_scope":
            raise WorkspaceManagerError(f"非集成操作：{operation.client_op_id}")
        scope_id = str(operation.metadata.get("scope_id"))
        record = await self._tree.get_scope(scope_id)
        if record is None or record.scope_epoch != operation.scope_epoch:
            raise WorkspaceManagerError(f"集成操作与作用域账对不上账：{operation.client_op_id}")
        if record.state in (ScopeState.INTEGRATED, ScopeState.RELEASED):
            return
        if record.state is not ScopeState.AWAITING_INTEGRATION:
            raise WorkspaceManagerError(
                f"集成已生效但作用域不在待集成态：{scope_id}（{record.state.value}）"
            )
        self._claims.release(scope_id)
        await self._tree.set_state(scope_id, ScopeState.INTEGRATED)
        if self._inner_git:
            # 两条线的引用已在同一事务里落定：补根内层 HEAD、根检出同步与集成点检查点行
            root = await self._require_scope(str(self._tree.root_scope_id))
            await self._settle_integration(
                await self._integration_plan_of(operation),
                root_checkout=self._target_for(root).path,
                status="ok",
            )

    async def _integration_plan_of(self, operation: SagaOperation) -> InnerIntegrationPlan:
        """由操作日志行重建已发布集成的内层计划（崩溃补账用；引用脚本无需再用）。"""
        snapshot = str(operation.metadata.get("inner_snapshot") or "")
        if not snapshot:
            raise WorkspaceManagerError(f"集成操作缺少内层快照记录：{operation.client_op_id}")
        new_head = operation.actual_new_head or ""
        old_line = str(operation.metadata.get("expected_inner_head") or "") or None
        new_line = str(operation.metadata.get("new_inner_head") or "") or None
        return InnerIntegrationPlan(
            outer_head=new_head,
            parent_head=operation.expected_old_head,
            old_line=old_line,
            new_line=new_line,
            root_snapshot=snapshot,
            root_head=(await self._repository.inner.manifest(snapshot)).head,
            targets=(),
            line_moved=new_line is not None and new_line != old_line,
        )

    async def complete_retraction_ledger(self, operation: SagaOperation) -> None:
        """集成线回退的崩溃补账：根检出重同步、根代次推进与失效废弃按已生效事实补齐。

        只在引用推进确认后调用（操作处于已写阶段）；各步幂等——根代
        次已推进到目标值或失效作用域已废弃时跳过，收尾结果按操作账
        重建。引用推进与根检出同步是两步，崩溃可能停在「引用已新、
        检出仍旧」的中间态：补账先把检出幂等重同步到已生效新头再补
        账，否则下一次根侧状态提交会把旧线内容当未提交变化落回线上，
        静默撤销回退。
        """
        if operation.op_kind != "retract_integration_line":
            raise WorkspaceManagerError(f"非集成线回退操作：{operation.client_op_id}")
        new_head = operation.actual_new_head
        if new_head is None:
            raise WorkspaceManagerError(f"回退操作未记实际新头：{operation.client_op_id}")
        root_id = self._tree.root_scope_id
        if root_id is None:
            raise WorkspaceManagerError(f"作用域树尚未建立根作用域：{operation.client_op_id}")
        root_checkout = self._target_for(await self._require_scope(root_id)).path
        await self._coordinator.advance_root_checkout(root_checkout, new_head)
        if self._inner_git:
            await self._complete_inner_retraction(operation, new_head)
        # 线未动（已记新头即旧头）的回退不推进根代次；根行已是推进后的代次即已补账
        line_moved = new_head != operation.expected_old_head
        if line_moved:
            current = self._tree.current_root_epoch
            if current == operation.root_epoch:
                await self._tree.advance_root_epoch(expected_root_epoch=operation.root_epoch)
            elif current != operation.root_epoch + 1:
                raise WorkspaceManagerError(
                    f"根代次与回退操作对不上账：{operation.client_op_id}（current={current}）"
                )
        # 收尾结果须列全失效集：编排层按回执里的作用域清单落失效账，重放时读的就是它
        abandoned, backups = await self._abandon_invalidated(
            [str(scope_id) for scope_id in operation.metadata.get("invalidated", ())]
        )
        line_backup = operation.metadata.get("inner_line_backup")
        if isinstance(line_backup, list):
            # 线段备份先于意图落定：补账路径据此把备份引用带回回执
            backups.insert(
                0,
                InnerGitBackup(
                    scope_id=root_id,
                    scope_epoch=operation.root_epoch,
                    backup_ref=str(line_backup[0]),
                    workspace_backup_ref=str(line_backup[1]),
                ),
            )
        await self._oplog.commit(
            operation.client_op_id,
            result={
                "new_root_head": new_head,
                "new_root_epoch": operation.root_epoch + 1 if line_moved else operation.root_epoch,
                "target_commit": operation.metadata.get("target_commit"),
                "invalidated": abandoned,
                "preserved": list(operation.metadata.get("preserved", ())),
                **({"inner_git_backups": _backup_refs(backups)} if self._inner_git else {}),
            },
        )

    async def list_scopes(self) -> list[ScopeRecord]:
        """全部作用域记录行（根起深度优先）。"""
        return await self._tree.list_all_scopes()

    async def current_integration_head(self) -> str | None:
        """当前集成线头；引用缺失返回 None。"""
        return await self._repository.resolve_ref(ROOT_INTEGRATION_REF)

    async def publish_inner_git(self, *, reason: str = "run_completed") -> InnerGitPublishOutcome:
        """把托管内层历史安全发布到用户仓；用户仓漂移或根检出脏返回 pending，不覆盖。"""
        if not self._inner_git:
            return InnerGitPublishOutcome(
                status=PUBLISH_SKIPPED, target_head=None, reason="inner_git_off"
            )
        inner = self._repository.inner
        baseline = await self._repository.resolve_ref(INNER_BASELINE_REF)
        if baseline is None:
            raise WorkspaceManagerError("内层基线快照缺失，无法发布")
        baseline_state = await inner.manifest(baseline)
        line = await self._repository.resolve_ref(INNER_LINE_REF)
        root_refs = await inner.root_refs()
        root_head = await inner.root_head()
        if line is None and baseline_state.head.commit is None:
            return InnerGitPublishOutcome(status=PUBLISH_SKIPPED, target_head=None, reason=reason)
        if line is None:
            # 基线有历史而托管内层历史线的线头缺失：私有仓损坏，不能拿「未生」去覆盖用户仓
            raise WorkspaceManagerError("托管内层历史线头缺失，无法发布")
        target = InnerGitState(
            head=InnerHead(symref=root_head.symref, commit=line),
            refs=tuple(root_refs[name] for name in sorted(root_refs)),
        )
        drifted = await self._check_user_repo_drift(
            baseline=baseline, baseline_state=baseline_state, target=target
        )
        if drifted:
            return InnerGitPublishOutcome(
                status=PUBLISH_PENDING,
                target_head=line,
                reason="user_repo_drifted",
                conflict_refs=tuple(drifted),
            )
        root_id = self._tree.root_scope_id
        if root_id is None:
            raise WorkspaceManagerError("作用域树尚未建立根作用域，无法发布")
        root = await self._require_scope(root_id)
        root_checkout = self._target_for(root).path
        if not await self._coordinator.root_status_clean(
            root_checkout, self._manifest.git_line_commit_exclude_specs()
        ):
            return InnerGitPublishOutcome(
                status=PUBLISH_PENDING,
                target_head=line,
                reason="root_checkout_dirty",
            )
        op_id = f"publish-inner-git:{line or 'unborn'}"
        existing = await self._oplog.get(op_id)
        if existing is not None and existing.phase is OperationPhase.COMMITTED:
            payload = existing.result if isinstance(existing.result, dict) else {}
            return InnerGitPublishOutcome(
                status=PUBLISH_PUBLISHED,
                target_head=line,
                reason=str(payload.get("reason", reason)),
                published_at=str(payload["published_at"]) if payload.get("published_at") else None,
            )
        # 操作号按目标头确定、参数取定值：发布中断后同一目标的重入命中同一行，
        # 不因根代次或发起原因不同而撞「参数不一致」
        await self._oplog.begin(
            client_op_id=op_id,
            op_kind=PUBLISH_OP_KIND,
            expected_old_head=baseline_state.head.commit or "unborn",
            scope_epoch=INITIAL_EPOCH,
            root_epoch=INITIAL_EPOCH,
            metadata={"target_head": line},
        )
        await inner.publish_to_user(baseline=baseline, baseline_state=baseline_state, target=target)
        await self._oplog.record_new_head(op_id, line or "unborn")
        published_at = datetime.now(tz=UTC).isoformat()
        await self._oplog.commit(
            op_id,
            result={
                "status": PUBLISH_PUBLISHED,
                "target_head": line,
                "reason": reason,
                "published_at": published_at,
            },
        )
        return InnerGitPublishOutcome(
            status=PUBLISH_PUBLISHED,
            target_head=line,
            reason=reason,
            published_at=published_at,
        )

    async def _check_user_repo_drift(
        self,
        *,
        baseline: str,
        baseline_state: InnerGitState,
        target: InnerGitState,
    ) -> list[str]:
        """校验用户仓是否漂移：HEAD、全部引用与暂存区语义指纹须等于基线或目标。"""
        inner = self._repository.inner
        root = self._repository.root_dir
        user_git_dir = root / ".git"
        if not user_git_dir.exists():
            if baseline_state.head.commit is None and not baseline_state.refs:
                return []
            return ["HEAD"]
        user_repo = await inner.read_repo(user_git_dir, work_tree=root)
        drifted: list[str] = []
        if user_repo.state.head not in (baseline_state.head, target.head):
            drifted.append("HEAD")
        before = baseline_state.ref_map()
        after = target.ref_map()
        live = user_repo.state.ref_map()
        for name in sorted(set(before) | set(after) | set(live)):
            old_obj = before[name].object if name in before else None
            new_obj = after[name].object if name in after else None
            cur_obj = live[name].object if name in live else None
            if cur_obj not in (old_obj, new_obj):
                drifted.append(name)
        allowed_fps: list[tuple[object, ...]] = [await inner.snapshot_index_fingerprint(baseline)]
        if target.head.commit is not None:
            allowed_fps.append(
                await inner.tree_fingerprint(await self._repository.commit_tree(target.head.commit))
            )
        user_fp = await inner.read_index_fingerprint(user_git_dir, root)
        if user_fp not in allowed_fps:
            drifted.append("index")
        return drifted

    async def export_inner_git_bundle(self, path: Path) -> Path:
        """把托管内层历史线导出为只读 bundle 文件，不修改用户仓。"""
        if not self._inner_git:
            raise WorkspaceManagerError("未开启内层 git 托管，无法导出 bundle")
        baseline = await self._repository.resolve_ref(INNER_BASELINE_REF)
        if baseline is None:
            raise WorkspaceManagerError("内层基线快照缺失，无法导出 bundle")
        return await self._repository.inner.export_bundle(path, baseline=baseline)

    async def _create_workspace_guarded(
        self,
        *,
        workspace_scope_key: str,
        base: str,
        materialize_from: str | None,
        materialize_specs: tuple[str, ...],
        client_op_id: str,
        workspace_dir: Path | None = None,
        inner_base: str | None = None,
    ) -> ScopeWorkspace:
        """建区失败即清理半成品工作区与本次创建的分支并放弃操作意图，异常原样上抛。"""
        try:
            return await self._repository.create_scope_workspace(
                workspace_scope_key,
                base_commit=base,
                materialize_from=materialize_from,
                materialize_pathspecs=materialize_specs,
                workspace_dir=workspace_dir,
                inner_snapshot=inner_base,
            )
        except Exception:
            candidate = (
                workspace_dir
                if workspace_dir is not None
                else self._repository.workspace_dir_for(workspace_scope_key)
            )
            if candidate.exists():
                with suppress(Exception):
                    await self.remove_workspace(candidate)
            # worktree remove 不删分支：留下即让同键重试撞「分支已存在」。
            # 只删本次这一条，旧代次分支是回退重放的事实源
            with suppress(Exception):
                await self._repository.delete_scope_branch(workspace_scope_key)
            await self._oplog.abandon(client_op_id)
            raise

    @asynccontextmanager
    async def _quiesced(self, scope_id: str) -> AsyncIterator[None]:
        """作用域闸门内的操作段：静止失败或需延迟时复位后上抛。"""
        gate = self._gates.get(scope_id)
        if gate is None:
            gate = ScopeGate()
            self._gates[scope_id] = gate
        await self._tree.set_gate_state(scope_id, ScopeGateState.QUIESCING)
        gate.begin_quiescing()
        outcome = await gate.quiesce(
            lambda: self._drain_background_writers(scope_id),
            parent_blocked_on_result=False,
        )
        if outcome is not QuiesceOutcome.QUIESCED:
            if gate.state is not GateState.RUNNING:
                gate.resume_running()
            await self._tree.set_gate_state(scope_id, ScopeGateState.RUNNING)
            raise ScopeQuiesceFailedError(
                f"作用域闸门未能静止，操作未执行：{scope_id}（{outcome.value}）"
            )
        await self._tree.set_gate_state(scope_id, ScopeGateState.QUIESCED)
        try:
            yield
        finally:
            gate.resume_running()
            await self._tree.set_gate_state(scope_id, ScopeGateState.RUNNING)

    async def _drain_background_writers(self, scope_id: str) -> None:
        """无注入钩子时视为无后台写进程。"""
        if self._drain_hook is not None:
            await self._drain_hook(scope_id)

    def _target_for(self, record: ScopeRecord) -> WorkspaceTarget:
        """把记录行转为可提交的 git 工作区定位（根检出按记录引用落点）。"""
        if record.scope_kind is ScopeKind.ROOT:
            path = Path(record.workspace_ref) if record.workspace_ref else self._repository.root_dir
            return WorkspaceTarget(path=path, separated_env=True)
        path, branch = self._require_workspace(record)
        if self._inner_git:
            # 普通目录工作区：外层经独立索引与作用域分支定位，不经 .git 指针
            return WorkspaceTarget(
                path=path,
                separated_env=True,
                index_file=self._repository.scope_index_file_for(path),
                head_ref=f"refs/heads/{branch}",
            )
        return WorkspaceTarget(path=path, separated_env=False)

    def _parent_state_exclude_pathspecs(self, parent: ScopeRecord) -> tuple[str, ...]:
        """父侧状态提交的排除规格：根检出排除一切非集成线路径，作用域
        工作区排除一切不入检查点的路径；用户仓与托管目录由协调器固定
        排除。"""
        if parent.scope_kind is ScopeKind.ROOT:
            return self._manifest.git_line_commit_exclude_specs()
        return self._manifest.git_scope_commit_exclude_specs()

    def _require_workspace(self, record: ScopeRecord) -> tuple[Path, str]:
        """解析作用域的工作区路径与分支；缺失即报错。"""
        if record.workspace_ref is None:
            raise WorkspaceManagerError(f"作用域没有工作区引用：{record.scope_id}")
        return self._parse_workspace_ref(record.workspace_ref)

    @staticmethod
    def _format_workspace_ref(workspace: ScopeWorkspace) -> str:
        """工作区引用编码为「路径|分支」。"""
        return f"{workspace.path.as_posix()}|{workspace.branch}"

    @staticmethod
    def _parse_workspace_ref(workspace_ref: str) -> tuple[Path, str]:
        """解码「路径|分支」形式的工作区引用。"""
        path, _, branch = workspace_ref.rpartition("|")
        return Path(path), branch

    async def _require_scope(self, scope_id: str) -> ScopeRecord:
        """取作用域记录行；不存在即报错。"""
        record = await self._tree.get_scope(scope_id)
        if record is None:
            raise WorkspaceManagerError(f"作用域不存在：{scope_id}")
        return record
