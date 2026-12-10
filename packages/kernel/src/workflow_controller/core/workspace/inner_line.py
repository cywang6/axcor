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

"""托管内层历史线的计划与发布。

内层 git 托管下集成与集成线回退都是两条线一起走：外层文件集成线照旧由集成
协调器构造，本模块在其结果之上规划内层侧——校验写者内层状态、三方合并引用、
按保跟踪集规则自外层集成树裁出内层集成树、构造内层集成提交与线点快照，并把
两条线的引用写进同一个 ``update-ref`` 事务。回退时按原集成序重放保留者：每个
集成提交新增的跟踪路径集合恒等于「该提交树的路径 − 第一父提交树的路径」，
据此复算而不依赖已释放的工作区。

本模块不起 git 子进程：读写经私有仓的内层快照仓储与集成协调器。
"""

from __future__ import annotations

__all__ = [
    "InnerIntegrationPlan",
    "InnerLineCoordinator",
    "InnerReplaySource",
    "InnerRetractionPlan",
    "RefTarget",
]

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from workflow_controller.core.workspace.inner_git import (
    INNER_BASELINE_REF,
    INNER_LINE_REF,
    ConflictKind,
    InnerGitConflictError,
    InnerGitState,
    InnerHead,
    InnerRef,
    InnerRefsMerge,
    inner_point_ref,
    inner_scope_ref,
    is_integrated_ref,
    merge_inner_refs,
    root_ref_name,
    tracked_removals,
)
from workflow_controller.core.workspace.manifest import pathspec_matches
from workflow_controller.core.workspace.oplog import operation_marker
from workflow_controller.core.workspace.repository import ROOT_INTEGRATION_REF

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from workflow_controller.core.workspace.integration import (
        IntegrationCoordinator,
        IntegrationPlan,
        LineStep,
        WorkspaceTarget,
    )
    from workflow_controller.core.workspace.manifest import WorkspaceManifest
    from workflow_controller.core.workspace.repository import WorkspaceRepository


@dataclass(frozen=True)
class RefTarget:
    """一条引用的目标值：new 为空串表示删除，old 为空串表示原先不存在。"""

    ref: str
    new: str
    old: str = ""

    def script_line(self) -> str:
        """update-ref --stdin 的事务命令行（带旧值校验，新增用 create）。"""
        if not self.new:
            return f"delete {self.ref} {self.old}"
        return (
            f"create {self.ref} {self.new}"
            if not self.old
            else f"update {self.ref} {self.new} {self.old}"
        )


@dataclass(frozen=True)
class InnerIntegrationPlan:
    """一次集成的内层侧计划：两条线的新头、线点快照与单事务引用脚本。"""

    outer_head: str  # 新外层线头（空集成时即旧头）
    parent_head: str  # 旧外层线头
    old_line: str | None  # 旧内层线头（未生为 None）
    new_line: str | None  # 新内层线头
    root_snapshot: str  # 新外层线头对应的根内层快照
    root_head: InnerHead  # 发布后的根内层 HEAD（符号目标有变化时须在事务后落定）
    targets: tuple[RefTarget, ...]  # 与外层线头同批移动的内层引用（线头、根引用、线点、作用域镜像）
    line_moved: bool  # 内层线头是否前进


@dataclass(frozen=True)
class InnerReplaySource:
    """换序重放所需的一个保留者的内层素材。"""

    scope_id: str
    base_snapshot: str  # 建区快照：引用三方合并的 base
    head_snapshot: str  # 终态快照：引用三方合并的 writer
    merge_commit: str | None  # 该保留者原集成产生的内层集成提交（内层线未生时为 None）


@dataclass(frozen=True)
class InnerRetractionPlan:
    """一次集成线回退的内层侧计划。"""

    old_line: str | None
    new_line: str | None
    root_snapshot: str  # 回退后外层线头对应的根内层快照
    root_head: InnerHead  # 发布后的根内层 HEAD
    targets: tuple[RefTarget, ...]  # 与外层线头同批移动的内层引用（线头与根引用）


def _integrated(refs: Mapping[str, InnerRef], *, exempt: str | None = None) -> dict[str, InnerRef]:
    """参与跨作用域三方合并的引用：分支与标签，除去根内层 HEAD 所在的分支。

    根 HEAD 所在分支是集成落点，恒推进到新的内层线头（写者的 HEAD 提交经内层
    集成提交并入），并行节点在它上面的提交不按「同名分支分叉」拒绝。
    """
    return {name: ref for name, ref in refs.items() if is_integrated_ref(name) and name != exempt}


def _root_state_after(
    *,
    root_head: InnerHead,
    root_refs: Mapping[str, InnerRef],
    merge: InnerRefsMerge,
    new_line: str | None,
    writer_head: InnerHead,
    tree: str | None,
) -> InnerGitState:
    """合并后的根内层状态：引用按三方合并结果更新，HEAD 所在分支推进到新线头。"""
    refs = dict(root_refs)
    for ref in merge.updates:
        refs[ref.name] = ref
    for name in merge.deletions:
        refs.pop(name, None)
    symref = root_head.symref
    if root_head.symref is None and root_head.commit is None and new_line is not None:
        # 根内层 HEAD 未生：首个产生线头的集成把根 HEAD 设为写者的符号目标（写者分离则根也分离）
        symref = writer_head.symref
    if new_line is not None and symref is not None:
        refs[symref] = InnerRef(name=symref, object=new_line)
    return InnerGitState(
        head=InnerHead(symref=symref, commit=new_line),
        refs=tuple(refs[name] for name in sorted(refs)),
        index_tree=tree,
    )


def _root_ref_targets(
    before: Mapping[str, InnerRef], after: Mapping[str, InnerRef]
) -> list[RefTarget]:
    """根引用的变化目标：逐条带旧值，新增、删除与更新分明。"""
    targets: list[RefTarget] = []
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name), after.get(name)
        if old is None and new is not None:
            targets.append(RefTarget(root_ref_name(name), new.object))
        elif old is not None and new is None:
            targets.append(RefTarget(root_ref_name(name), "", old.object))
        elif old is not None and new is not None and old.object != new.object:
            targets.append(RefTarget(root_ref_name(name), new.object, old.object))
    return targets


def _line_target(old_line: str | None, new_line: str | None) -> RefTarget | None:
    """内层线头的目标（不前进即无）。"""
    if new_line is None or new_line == old_line:
        return None
    return RefTarget(INNER_LINE_REF, new_line, old_line or "")


class InnerLineCoordinator:
    """托管内层历史线的计划与发布：不持有记录状态，参数由调用方显式给出。"""

    def __init__(
        self,
        *,
        repository: WorkspaceRepository,
        integration: IntegrationCoordinator,
        manifest: WorkspaceManifest,
    ) -> None:
        """绑定私有仓、集成协调器与路径策略清单。"""
        self._repository = repository
        self._integration = integration
        self._manifest = manifest

    # ── 集成 ────────────────────────────────────────────────────

    async def plan_integration(
        self,
        *,
        outer_head: str,
        parent_head: str,
        scope_id: str,
        scope_epoch: int,
        scope_base: str,
        scope_head: str,
        plan: IntegrationPlan,
        writer_paths: Sequence[str],
        writer_target: WorkspaceTarget,
        client_op_id: str,
    ) -> InnerIntegrationPlan:
        """内层集成计划：全部为只读判定与对象构造，任一冲突抛 InnerGitConflictError。

        outer_head 是已构造的外层集成提交（空集成时即 parent_head）；scope_base /
        scope_head 是写者建区与终态的内层快照；plan 是外层文件计划（merged_tree
        为 None 即空集成：两条线都不动，只合并引用）。
        """
        inner = self._repository.inner
        base_state = await inner.manifest(scope_base)
        writer_state = await inner.manifest(scope_head)
        if writer_state.unmerged:
            raise InnerGitConflictError(
                ConflictKind.INNER_INDEX, "写者内层暂存区有未合并条目，先解决冲突再集成"
            )
        old_line = await self._repository.resolve_ref(INNER_LINE_REF)
        writer_commit = writer_state.head.commit
        if (
            old_line is not None
            and writer_commit is not None
            and not await self._integration.merge_base_exists(old_line, writer_commit)
        ):
            raise InnerGitConflictError(
                ConflictKind.INNER_HISTORY,
                "写者的内层历史与托管内层历史没有共同祖先（并行节点各自 git init 或历史完全分叉）",
            )
        root_refs = await inner.root_refs()
        root_head = await inner.root_head()
        merge = await self._merged_refs(
            base_state, root_refs, writer_state, head_branch=root_head.symref
        )
        merge_commit: str | None = None
        line_tree = await self._repository.commit_tree(old_line) if old_line else None
        if plan.merged_tree is not None:
            head_tree = line_tree
            line_not_head = await self._integration.added_paths(
                from_tree=head_tree, to_tree=plan.merged_tree
            )
            merge_commit = await self._merge_commit(
                tree=await self._integration_tree(
                    line_tree=plan.merged_tree,
                    head_tree=head_tree,
                    line_not_head=line_not_head,
                    tracked=await self._writer_tracked_set(
                        writer_target=writer_target,
                        writer_commit=writer_commit,
                        candidates=[path for path in writer_paths if path in line_not_head],
                    ),
                ),
                old_line=old_line,
                writer_commit=writer_commit,
                message=f"integrate {scope_id}\n\n{operation_marker(client_op_id)}",
            )
            line_tree = await self._repository.commit_tree(merge_commit) if merge_commit else None
        new_line = merge_commit if merge_commit is not None else old_line
        root_state = _root_state_after(
            root_head=root_head,
            root_refs=root_refs,
            merge=merge,
            new_line=new_line,
            writer_head=writer_state.head,
            tree=line_tree,
        )
        unchanged = merge_commit is None and merge.empty
        root_snapshot = await self._point_snapshot(
            outer_head, state=root_state, tree=line_tree, reuse=unchanged
        )
        line = _line_target(old_line, new_line)
        targets = [
            *([line] if line is not None else []),
            *_root_ref_targets(root_refs, root_state.ref_map()),
            await self.point_target(outer_head, root_snapshot),
        ]
        if merge_commit is not None:
            targets.append(
                RefTarget(
                    inner_scope_ref(
                        self._repository.escape_scope_key(scope_id), scope_epoch, "merge"
                    ),
                    merge_commit,
                )
            )
        return InnerIntegrationPlan(
            outer_head=outer_head,
            parent_head=parent_head,
            old_line=old_line,
            new_line=new_line,
            root_snapshot=root_snapshot,
            root_head=root_state.head,
            targets=tuple(targets),
            line_moved=new_line is not None and new_line != old_line,
        )

    async def publish_integration(self, plan: InnerIntegrationPlan, *, parent_head: str) -> None:
        """发布两条线：外层线头与内层全部引用同一事务移动，随后落定根内层 HEAD。"""
        script = [
            *(
                [f"update {ROOT_INTEGRATION_REF} {plan.outer_head} {parent_head}"]
                if plan.outer_head != parent_head
                else []
            ),
            *(target.script_line() for target in plan.targets),
        ]
        await self._repository.inner.update_refs(script)
        await self.apply_root_head(plan.root_head)

    async def publish_retraction(
        self,
        plan: InnerRetractionPlan,
        *,
        outer_head: str,
        current_head: str,
        extra_targets: Sequence[RefTarget] = (),
    ) -> None:
        """发布两条线的回退：外层线头与内层全部引用同一事务移动，随后落定根内层 HEAD。"""
        script = [
            *(
                [f"update {ROOT_INTEGRATION_REF} {outer_head} {current_head}"]
                if outer_head != current_head
                else []
            ),
            *(target.script_line() for target in plan.targets),
            *(target.script_line() for target in extra_targets),
        ]
        await self._repository.inner.update_refs(script)
        await self.apply_root_head(plan.root_head)

    async def point_target(self, outer_head: str, snapshot: str) -> RefTarget:
        """线点快照引用的发布目标。

        外层线头不动的集成会再次落到已有的线点上（根引用变了快照就要更新），
        回退也可能落回已有线点：已有的按旧值更新，没有才创建。
        """
        ref = inner_point_ref(outer_head)
        current = await self._repository.resolve_ref(ref)
        return RefTarget(ref, snapshot, old=current or "")

    async def ensure_refs(self, targets: Sequence[RefTarget]) -> None:
        """把一批引用前滚到目标值（崩溃补账）：实测值是旧值才移动，是第三方值即分叉。

        两条线的引用本应同批落定；停在「已记新头、事务未落」的中间态时，
        只在各引用仍取旧值的前提下补齐，绝不覆盖第三方写入。
        """
        pending: list[str] = []
        for target in targets:
            current = await self._repository.resolve_ref(target.ref)
            if not target.new:
                if current is None:
                    continue
                if current != target.old:
                    raise InnerGitConflictError(
                        ConflictKind.INNER_REFS,
                        f"引用 {target.ref} 出现第三方值，停止补账",
                        [target.ref],
                    )
                pending.append(f"delete {target.ref} {target.old}")
            elif current == target.new:
                continue
            elif current is not None and current != (target.old or None):
                raise InnerGitConflictError(
                    ConflictKind.INNER_REFS,
                    f"引用 {target.ref} 出现第三方值，停止补账",
                    [target.ref],
                )
            else:
                pending.append(f"update {target.ref} {target.new}")
        if pending:
            await self._repository.inner.update_refs(pending)

    async def apply_root_head(self, head: InnerHead) -> None:
        """落定托管内层根仓的 HEAD：符号目标或分离提交；幂等，补账时重放。"""
        inner = self._repository.inner
        current = await inner.root_head()
        if head.symref is not None:
            if current.symref != head.symref:
                await inner.set_root_head_symref(root_ref_name(head.symref))
        elif head.commit is not None:
            if current.symref is not None:
                await inner.delete_root_head_symref()
            if current.commit != head.commit:
                await inner.set_detached_root_head(head.commit)

    # ── 回退 ────────────────────────────────────────────────────

    async def plan_retraction(
        self,
        *,
        point_snapshot: str,
        steps: Sequence[tuple[LineStep, InnerReplaySource]],
        client_op_id: str,
    ) -> InnerRetractionPlan:
        """内层线回退计划：自回退点的线点快照起按原集成序重放保留者。

        任一保留者重放冲突（无共同祖先、引用分叉）抛 InnerGitConflictError；
        此时只有对象被构造，两条线的引用都没动。无保留者时回退点的线点快照
        即目标内层状态。
        """
        inner = self._repository.inner
        old_line = await self._repository.resolve_ref(INNER_LINE_REF)
        live_refs = await inner.root_refs()
        point = await inner.manifest(point_snapshot)
        root_refs: dict[str, InnerRef] = dict(point.ref_map())
        root_head = point.head
        line = point.head.commit
        line_tree = await self._repository.commit_tree(line) if line else None
        for line_step, source in steps:
            terminal = await inner.manifest(source.head_snapshot)
            if terminal.unmerged:
                raise InnerGitConflictError(
                    ConflictKind.INNER_INDEX,
                    f"保留者 {source.scope_id} 的内层暂存区有未合并条目，无法重放",
                )
            base_state = await inner.manifest(source.base_snapshot)
            writer_commit = terminal.head.commit
            if (
                line is not None
                and writer_commit is not None
                and not await self._integration.merge_base_exists(line, writer_commit)
            ):
                raise InnerGitConflictError(
                    ConflictKind.INNER_HISTORY,
                    f"保留者 {source.scope_id} 的内层历史与回退后的内层线没有共同祖先",
                )
            merge = await self._merged_refs(
                base_state, root_refs, terminal, head_branch=root_head.symref
            )
            merge_commit = await self._merge_commit(
                tree=await self._integration_tree(
                    line_tree=line_step.tree,
                    head_tree=line_tree,
                    line_not_head=await self._integration.added_paths(
                        from_tree=line_tree, to_tree=line_step.tree
                    ),
                    tracked=await self._merge_tracked_set(source.merge_commit),
                ),
                old_line=line,
                writer_commit=writer_commit,
                message=f"integrate {source.scope_id}\n\n{operation_marker(client_op_id)}",
            )
            if merge_commit is None:
                continue
            line = merge_commit
            line_tree = await self._repository.commit_tree(line)
            root_state = _root_state_after(
                root_head=root_head,
                root_refs=root_refs,
                merge=merge,
                new_line=line,
                writer_head=terminal.head,
                tree=line_tree,
            )
            root_refs = dict(root_state.ref_map())
            root_head = root_state.head
        if not steps:
            root_snapshot = point_snapshot
        else:
            root_snapshot = await inner.build_root_snapshot(
                state=InnerGitState(
                    head=root_head,
                    refs=tuple(root_refs[name] for name in sorted(root_refs)),
                    index_tree=line_tree,
                ),
                tree=line_tree,
                baseline=await self._require_baseline(),
            )
        line_target = _line_target(old_line, line)
        targets = [
            *([line_target] if line_target is not None else []),
            *_root_ref_targets(live_refs, root_refs),
        ]
        return InnerRetractionPlan(
            old_line=old_line,
            new_line=line,
            root_snapshot=root_snapshot,
            root_head=root_head,
            targets=tuple(targets),
        )

    async def backup_root_state(self, backup_ref: str) -> str:
        """把托管内层根仓的当前状态备份成一个内层快照并登记到 backup_ref。"""
        inner = self._repository.inner
        state = InnerGitState(
            head=await inner.root_head(), refs=tuple((await inner.root_refs()).values())
        )
        snapshot = await inner.build_root_snapshot(
            state=state, tree=None, baseline=await self._require_baseline()
        )
        await inner.update_refs([f"update {backup_ref} {snapshot}"])
        return snapshot

    # ── 内部构造 ────────────────────────────────────────────────

    async def _merged_refs(
        self,
        base_state: InnerGitState,
        root_refs: Mapping[str, InnerRef],
        writer_state: InnerGitState,
        *,
        head_branch: str | None,
    ) -> InnerRefsMerge:
        """引用三方合并并核验 fast-forward 候选的祖先关系：通过者推进到写者的值，分叉即冲突。

        head_branch 是根内层 HEAD 所在分支，不参与合并（见 _integrated）。
        """
        writer_refs = _integrated(writer_state.ref_map(), exempt=head_branch)
        merge = merge_inner_refs(
            _integrated(base_state.ref_map(), exempt=head_branch),
            _integrated(root_refs, exempt=head_branch),
            writer_refs,
        )
        for name, root_object, writer_object in merge.ff_checks:
            if not await self._integration.is_ancestor(root_object, writer_object):
                raise InnerGitConflictError(
                    ConflictKind.INNER_REFS, f"内层引用非 fast-forward：{name}", [name]
                )
        return replace(
            merge,
            updates=(
                *merge.updates,
                *(writer_refs[name] for name, _root, _writer in merge.ff_checks),
            ),
            ff_checks=(),
        )

    async def _require_baseline(self) -> str:
        """基线内层快照提交号。"""
        baseline = await self._repository.resolve_ref(INNER_BASELINE_REF)
        if baseline is None:
            raise InnerGitConflictError(ConflictKind.INNER_HISTORY, "基线内层快照缺失")
        return baseline

    async def _writer_tracked_set(
        self,
        *,
        writer_target: WorkspaceTarget,
        writer_commit: str | None,
        candidates: Sequence[str],
    ) -> frozenset[str]:
        """写者本次让内层线新增跟踪的路径：已在内层仓提交的，加上本次改动且未被忽略的。"""
        committed = (
            await self._integration.tree_paths(await self._repository.commit_tree(writer_commit))
            if writer_commit
            else frozenset()
        )
        ignored = await self._repository.inner.ignored_paths(
            writer_target.path / ".git", work_tree=writer_target.path, paths=candidates
        )
        return committed | (frozenset(candidates) - ignored)

    async def _merge_tracked_set(self, merge_commit: str | None) -> frozenset[str]:
        """一个内层集成提交新增的跟踪路径：该提交树的路径 − 第一父提交树的路径。"""
        if merge_commit is None:
            return frozenset()
        first_parent = await self._integration.first_parent(merge_commit)
        return await self._integration.added_paths(
            from_tree=(await self._repository.commit_tree(first_parent)) if first_parent else None,
            to_tree=await self._repository.commit_tree(merge_commit),
        )

    async def _integration_tree(
        self,
        *,
        line_tree: str,
        head_tree: str | None,
        line_not_head: frozenset[str],
        tracked: frozenset[str],
    ) -> str:
        """保跟踪集规则：自外层集成树裁出内层集成树。

        外层集成树撤下未被跟踪的路径；内层线里不进集成线的路径（自建、共享类与
        外部）按内层线原有条目叠加回去，用户已跟踪的这类文件不因集成丢失跟踪。
        """
        overlay: tuple[tuple[str, str, str], ...] = ()
        if head_tree is not None:
            excluded = self._manifest.line_excluded_pathspecs
            overlay = tuple(
                entry
                for entry in await self._integration.tree_entries(head_tree)
                if any(pathspec_matches(pathspec, entry[2]) for pathspec in excluded)
            )
        return await self._integration.compose_tree(
            base_tree=line_tree,
            remove=sorted(tracked_removals(line_not_head, tracked)),
            add=overlay,
        )

    async def _merge_commit(
        self, *, tree: str, old_line: str | None, writer_commit: str | None, message: str
    ) -> str | None:
        """内层集成提交：双亲合并；一侧没有新提交时单亲；两侧都未生时不造提交。"""
        if old_line is None and writer_commit is None:
            return None
        if old_line is None:
            parents = [writer_commit]
        elif writer_commit is None or await self._integration.is_ancestor(writer_commit, old_line):
            parents = [old_line]
        else:
            parents = [old_line, writer_commit]
        return await self._integration.build_commit(tree=tree, parents=parents, message=message)

    async def _point_snapshot(
        self, outer_head: str, *, state: InnerGitState, tree: str | None, reuse: bool
    ) -> str:
        """线点快照：根内层状态没变时沿用该外层线头已有的快照，否则新造一个。"""
        existing = (
            await self._repository.resolve_ref(inner_point_ref(outer_head)) if reuse else None
        )
        if existing is not None:
            return existing
        return await self._repository.inner.build_root_snapshot(
            state=state, tree=tree, baseline=await self._require_baseline()
        )
