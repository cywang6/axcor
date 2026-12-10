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

"""私有仓：作用域树的 git 文件态基座。

私有仓住 ``<root>/.workflow-controller/scopes/<tree_id>/repo.git``，对象库与
refs 完全独立于用户仓；根检出以 ``GIT_DIR``/``GIT_WORK_TREE`` 分离操作，根目录
不出现任何内核 git 元数据，用户仓自身零改动。基线导入捕获工作树实际状态
（脏文件、未跟踪文件、用户 ``.git`` 的保留路径镜像），产出根双引用：seed 为
全量不可变基线，集成线头只含 merge 路径状态。首层作用域自集成头检出、从
seed 物化 writer_local 路径后提交建区基线。

git 子进程的公共封装（环境、公共参数、启动与收尾）只在本模块定义一份，
另一个出口 ``integration.py`` 引用它。

内层 git 托管（``inner_git: checkpointed``）的 git 操作也住本模块，集中在
``InnerGitStore``：基线导入把用户仓可达对象打包进私有仓并落基线内层快照；
检查点从节点内层仓捕获内层快照（增量对象同步打包）；建区按快照恢复节点的
真实内层仓；运行结束把托管内层历史安全发布到用户仓。内层状态的数据形态与
合并规则住 ``inner_git.py``，本模块只做 git 读写。
"""

from __future__ import annotations

__all__ = [
    "GIT_LOCATOR_ENV_VARS",
    "INNER_GIT_RESERVED_PATH",
    "ROOT_INTEGRATION_REF",
    "ROOT_SEED_REF",
    "InnerGitStore",
    "RootRefs",
    "ScopeWorkspace",
    "WorkspaceRepository",
    "WorkspaceRepositoryError",
    "purge_git_locator_env",
    "run_git",
    "start_git",
]

import asyncio
import io
import os
import shutil
import string
import tarfile
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from workflow_controller.core.workspace.inner_git import (
    INNER_BASELINE_REF,
    INNER_LINE_REF,
    INNER_ROOT_HEAD_REF,
    INNER_ROOT_REF_PREFIX,
    IndexEntry,
    InnerGitState,
    InnerHead,
    InnerRef,
    canonical_inner_config,
    decode_manifest,
    encode_manifest,
    index_fingerprint,
    inner_point_ref,
    inner_snapshot_ref,
    parse_for_each_ref,
    parse_index_stage,
    root_ref_name,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

# 用户 .git 在基线树中的保留路径：避开 git 保留名，恢复端可按需还原
INNER_GIT_RESERVED_PATH = ".workflow-controller-inner-git"

# 根双引用：seed = 原目录完整初始状态（不可变）；integration = merge 路径集成线
ROOT_SEED_REF = "refs/checkpoints/root-seed"
ROOT_INTEGRATION_REF = "refs/heads/integration/line"

# 基线主趟的固定排除：用户仓（另走保留路径镜像）与私有仓所在目录（防递归）
_BASELINE_EXCLUDE_PATHSPECS = (
    ":(exclude).git",
    ":(exclude).workflow-controller",
)

# 作用域分支前缀，作用域工作区与检查点提交一律落该命名空间
_SCOPE_BRANCH_PREFIX = "scope/"

# 作用域键进入分支名/目录名时原样保留的字符；其余字符（含 % 自身）按 UTF-8 逐字节 %XX 编码
_SCOPE_KEY_SAFE_CHARS = frozenset(string.ascii_letters + string.digits + "_-")

# 每次 checkout 传入的路径数上限，避免超长命令行
_CHECKOUT_PATH_CHUNK = 200

# 基线含 gitlink 时错误里最多点名的路径数
_GITLINK_REPORT_LIMIT = 10

# 私有仓统一提交身份（经环境变量注入，不落任何全局配置）
_GIT_IDENTITY_ENV = {
    "GIT_AUTHOR_NAME": "workflow-controller-workspace",
    "GIT_AUTHOR_EMAIL": "workflow-controller-workspace@local",
    "GIT_COMMITTER_NAME": "workflow-controller-workspace",
    "GIT_COMMITTER_EMAIL": "workflow-controller-workspace@local",
}

# 全部 git 调用共带的开关：禁自动整理（压实耗时高、不宜异步路径内触发）与签名
_GIT_COMMON_ARGS = (
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "-c",
    "commit.gpgsign=false",
)

# 需要显式管控的 git 环境变量（先剥掉环境残留再按需注入）。除分离环境三元组外，
# 其余是内核从 git hook 里被拉起时可能继承的定位 / 控制变量：留着会让子进程定位
# 到别的仓或换掉引用命名空间。
GIT_LOCATOR_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_INTERNAL_SUPER_PREFIX",
    "GIT_GRAFT_FILE",
    "GIT_SHALLOW_FILE",
    "GIT_QUARANTINE_PATH",
    "GIT_INDEX_VERSION",
)

# 内核发起的内层 git 命令共带的开关：不触发用户 hooks，不拉起 fsmonitor 与
# untracked cache（二者会往内层仓写与节点工作区绑定的缓存状态）
_INNER_GIT_ARGS = (
    "-c",
    "core.hooksPath=",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.untrackedCache=false",
)

# 只读访问用户仓时不抢索引的可选锁：用户自己的 git 进程不必因此等待
_READ_ONLY_ENV = {"GIT_OPTIONAL_LOCKS": "0"}

# for-each-ref 的 NUL 分隔输出：引用名、对象、类型、peeled 对象、符号目标
_REF_FORMAT = "%(refname)%00%(objectname)%00%(objecttype)%00%(*objectname)%00%(symref)"

# 内层仓随快照保留的目录（config 单独处理）
_INNER_SNAPSHOT_DIRS = ("hooks", "info", "logs")


def purge_git_locator_env() -> tuple[str, ...]:
    """清掉当前进程环境里的 git 定位变量，返回被清掉的变量名。

    内核启动时调用一次：节点的执行会话与进程继承内核环境，残留的 GIT_DIR 等
    会让节点里的 git 定位到别的仓。身份变量与配置注入变量不在清理面。
    """
    return tuple(var for var in GIT_LOCATOR_ENV_VARS if os.environ.pop(var, None) is not None)


def _escape_scope_key(scope_key: str) -> str:
    """作用域键转义为合法且互不冲突的分支名/目录名组件。"""
    return "".join(
        char
        if char in _SCOPE_KEY_SAFE_CHARS
        else "".join(f"%{byte:02X}" for byte in char.encode("utf-8", "surrogatepass"))
        for char in scope_key
    )


def _git_env(
    git_dir: Path | None = None,
    work_tree: Path | None = None,
    index_file: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """git 子进程环境：剥掉定位变量残留后按需注入，并带统一提交身份。"""
    env = dict(os.environ)
    for var in GIT_LOCATOR_ENV_VARS:
        env.pop(var, None)
    if git_dir is not None:
        env["GIT_DIR"] = str(git_dir)
    if work_tree is not None:
        env["GIT_WORK_TREE"] = str(work_tree)
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
    if extra_env:
        env.update(extra_env)
    env.update(_GIT_IDENTITY_ENV)
    return env


class WorkspaceRepositoryError(RuntimeError):
    """私有仓操作失败：一律显式失败，不自动降级；git 子进程失败时 returncode 为其退出码。"""

    def __init__(self, message: str, *, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


def _gitlink_rejection(gitlinks: Sequence[str]) -> str:
    """基线含 gitlink 时的拒绝理由：点名路径，并说明可行的处置。"""
    listed = ", ".join(gitlinks[:_GITLINK_REPORT_LIMIT])
    if len(gitlinks) > _GITLINK_REPORT_LIMIT:
        listed += f" …（共 {len(gitlinks)} 处）"
    return (
        "基线含嵌套 git 仓或子模块（gitlink），其内容在作用域工作区里只是空目录，"
        f"拒绝建树：{listed}。请移除嵌套仓的 .git、将其移出根目录，或不开启工作区隔离"
    )


async def start_git(
    args: Sequence[str],
    *,
    git_dir: Path | None = None,
    work_tree: Path | None = None,
    index_file: Path | None = None,
    cwd: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> asyncio.subprocess.Process:
    """按分离环境约定启动 git 子进程（带公共开关，三条标准流接管道）；git 缺失显式抛错。"""
    try:
        return await asyncio.create_subprocess_exec(
            "git",
            *_GIT_COMMON_ARGS,
            *args,
            cwd=str(cwd) if cwd is not None else None,
            env=_git_env(git_dir, work_tree, index_file, extra_env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise WorkspaceRepositoryError("git 不可用") from exc


async def run_git(
    args: Sequence[str],
    *,
    git_dir: Path | None = None,
    work_tree: Path | None = None,
    index_file: Path | None = None,
    cwd: Path | None = None,
    input_bytes: bytes | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> bytes:
    """启动 git 子进程并等待结束：成功返回 stdout 原始字节，非零退出显式抛错（带退出码与 stderr 尾部）。"""
    proc = await start_git(
        args,
        git_dir=git_dir,
        work_tree=work_tree,
        index_file=index_file,
        cwd=cwd,
        extra_env=extra_env,
    )
    stdout_bytes, stderr_bytes = await proc.communicate(input_bytes)
    if proc.returncode != 0:
        # stderr 仅供诊断，替换非法字节即可
        stderr = stderr_bytes.decode("utf-8", "replace")
        raise WorkspaceRepositoryError(
            f"git {' '.join(args)} 失败（rc={proc.returncode}）：{stderr.strip()[-500:]}",
            returncode=proc.returncode,
        )
    return stdout_bytes


@dataclass(frozen=True)
class RootRefs:
    """根引用：seed 检查点、集成线头，以及内层 git 托管下的基线内层快照。"""

    seed_checkpoint: str
    integration_head: str
    inner_baseline: str | None = None


@dataclass(frozen=True)
class ScopeWorkspace:
    """作用域工作区建区结果。"""

    scope_key: str
    path: Path
    branch: str
    base_commit: str


def _chunked(items: Sequence[str], size: int) -> Iterator[Sequence[str]]:
    """按块切分序列，避免超长命令行。"""
    for start in range(0, len(items), size):
        end = start + size
        yield items[start:end]


class WorkspaceRepository:
    """一棵作用域树的私有仓。"""

    def __init__(self, root_dir: Path, tree_id: str) -> None:
        """绑定根目录与树标识（run_id 或 session_id），派生私有仓布局。"""
        if not tree_id:
            raise WorkspaceRepositoryError("tree_id 不能为空")
        self.root_dir = Path(root_dir).expanduser().resolve()
        self.tree_id = tree_id
        self.tree_dir = self.root_dir / ".workflow-controller" / "scopes" / tree_id
        self.repo_dir = self.tree_dir / "repo.git"
        self.workspaces_dir = self.tree_dir / "workspaces"
        self.indexes_dir = self.tree_dir / "indexes"
        # 内层 git 快照的读写面（基线导入、捕获、恢复、发布）；git 出口仍只有本模块
        self.inner = InnerGitStore(self)

    def workspace_dir_for(self, scope_key: str) -> Path:
        """作用域键的默认工作区目录：新名把转义字节写作 ~XX（免被 CLI 按 URL 解码）。

        结果依赖文件系统当前状态（升级前的 %XX 旧目录存在且新目录未建时沿用旧名），
        同一键可随目录出现/消失解析出不同路径：调用方须每次重新求值，不得跨
        创建/释放周期缓存；Git 分支名仍用 %XX 转义。
        """
        escaped = _escape_scope_key(scope_key)
        legacy = self.workspaces_dir / escaped
        if "%" not in escaped:
            return legacy
        safe = self.workspaces_dir / escaped.replace("%", "~")
        # 既有工作区与中断建区的残留保持原落点
        return legacy if legacy.exists() and not safe.exists() else safe

    def scope_branch_for(self, scope_key: str) -> str:
        """作用域键对应的作用域分支名（建区与建区意图落账共用同一映射）。"""
        return f"{_SCOPE_BRANCH_PREFIX}{_escape_scope_key(scope_key)}"

    def escape_scope_key(self, scope_key: str) -> str:
        """作用域键转义为合法且互不冲突的引用名 / 目录名组件（内层镜像引用命名共用）。"""
        return _escape_scope_key(scope_key)

    async def commit_tree(self, commit: str) -> str:
        """提交的树对象号。"""
        return (await self._run_repo_git(["rev-parse", f"{commit}^{{tree}}"])).strip()

    def scope_index_file_for(self, workspace_path: Path) -> Path:
        """普通目录工作区的外层独立索引：按工作区目录名落 indexes/ 下。"""
        return self.indexes_dir / f"{workspace_path.name}.index"

    def write_managed_gitignore(self) -> None:
        """托管目录写 .gitignore（内容 *）：用户在根目录 git add -A 不把私有仓带进自己的提交。

        只在文件缺失时写，不覆盖已有内容。
        """
        managed_dir = self.root_dir / ".workflow-controller"
        managed_dir.mkdir(parents=True, exist_ok=True)
        target = managed_dir / ".gitignore"
        if not target.exists():
            target.write_text("*\n", encoding="utf-8")

    async def import_baseline(
        self, *, writer_local_pathspecs: Sequence[str], mirror_inner_git: bool = True
    ) -> RootRefs:
        """导入基线并建立根双引用；私有仓已存在、git 缺失或基线含 gitlink 时拒绝。

        mirror_inner_git 为假（内层 git 托管）时不再把用户 .git 复制成保留路径
        镜像：内层状态由 InnerGitStore.import_baseline 单独落成内层快照。
        """
        if shutil.which("git") is None:
            raise WorkspaceRepositoryError("git 不可用")
        if self.repo_dir.exists():
            raise WorkspaceRepositoryError(f"私有仓已存在：{self.repo_dir}")
        if not self.root_dir.is_dir():
            raise WorkspaceRepositoryError(f"根目录不存在：{self.root_dir}")
        self.repo_dir.mkdir(parents=True)
        await self._init_bare_repo()
        await self._add_root_worktree_state()
        gitlinks = await self._list_gitlinks()
        if gitlinks:
            # 校验失败不留半成品私有仓：同 run 的重试须再次走到本检查，而不是落到恢复路径
            await asyncio.to_thread(shutil.rmtree, self.repo_dir, ignore_errors=True)
            raise WorkspaceRepositoryError(_gitlink_rejection(gitlinks))
        staging_dir = (
            await asyncio.to_thread(self._stage_inner_git_mirror) if mirror_inner_git else None
        )
        try:
            if staging_dir is not None:
                await self._add_staged_mirror(staging_dir)
            seed = await self._commit_on_integration_line("workspace baseline seed")
            await self._run_repo_git(["update-ref", ROOT_SEED_REF, seed])
            integration_head = await self._strip_integration_line(seed, writer_local_pathspecs)
        finally:
            if staging_dir is not None:
                await asyncio.to_thread(shutil.rmtree, staging_dir, ignore_errors=True)
        return RootRefs(seed_checkpoint=seed, integration_head=integration_head)

    async def create_scope_workspace(
        self,
        scope_key: str,
        *,
        base_commit: str,
        materialize_from: str | None = None,
        materialize_pathspecs: Sequence[str] = (),
        workspace_dir: Path | None = None,
        inner_snapshot: str | None = None,
    ) -> ScopeWorkspace:
        """建作用域工作区：自 base_commit 检出、按需物化路径后提交建区基线。

        workspace_dir 显式指定落点（默认 ``workspaces/<转义作用域键>``）；
        分支名与默认目录名均取转义作用域键——单会话主写者的固定
        ``root/`` 落点用它保住建区代次命名的分支空间。

        给出 inner_snapshot（内层 git 托管）时工作区是普通目录：外层经分离环境
        与独立索引检出，随后按快照在工作区里恢复真实内层仓；不给时是外层
        私有仓的 worktree（.git 为指针文件）。
        """
        if not scope_key or "/" in scope_key:
            raise WorkspaceRepositoryError(f"非法 scope_key：{scope_key!r}")
        branch = self.scope_branch_for(scope_key)
        workspace_path = (
            workspace_dir if workspace_dir is not None else self.workspace_dir_for(scope_key)
        )
        if workspace_path.exists():
            raise WorkspaceRepositoryError(f"作用域工作区已存在：{workspace_path}")
        if inner_snapshot is not None:
            return await self._create_plain_workspace(
                scope_key,
                workspace_path=workspace_path,
                branch=branch,
                base_commit=base_commit,
                materialize_from=materialize_from,
                materialize_pathspecs=materialize_pathspecs,
                inner_snapshot=inner_snapshot,
            )
        await self._run_repo_git(
            ["worktree", "add", "--quiet", "-b", branch, str(workspace_path), base_commit]
        )
        if materialize_from is not None:
            paths = await self._enumerate_commit_paths(materialize_from, materialize_pathspecs)
            for chunk in _chunked(paths, _CHECKOUT_PATH_CHUNK):
                await self._run_workspace_git(
                    workspace_path, ["checkout", "--quiet", materialize_from, "--", *chunk]
                )
        base_commit_after_materialize = await self.commit_workspace_state(
            workspace_path, f"scope {scope_key} base"
        )
        return ScopeWorkspace(
            scope_key=scope_key,
            path=workspace_path,
            branch=branch,
            base_commit=base_commit_after_materialize,
        )

    async def remove_workspace_dir(self, workspace_path: Path) -> None:
        """移除普通目录形态的作用域工作区（内层历史已随快照留在外层）。"""
        await asyncio.to_thread(shutil.rmtree, workspace_path, ignore_errors=True)

    async def _create_plain_workspace(
        self,
        scope_key: str,
        *,
        workspace_path: Path,
        branch: str,
        base_commit: str,
        materialize_from: str | None,
        materialize_pathspecs: Sequence[str],
        inner_snapshot: str,
    ) -> ScopeWorkspace:
        """普通目录建区：外层以独立索引检出并立作用域分支，再恢复真实内层仓。"""
        self.indexes_dir.mkdir(parents=True, exist_ok=True)
        index_file = self.scope_index_file_for(workspace_path)
        workspace_path.mkdir(parents=True)
        await self._run_repo_git(
            ["read-tree", "-u", "--reset", base_commit],
            work_tree=workspace_path,
            index_file=index_file,
        )
        if materialize_from is not None:
            paths = await self._enumerate_commit_paths(materialize_from, materialize_pathspecs)
            for chunk in _chunked(paths, _CHECKOUT_PATH_CHUNK):
                await self._run_repo_git(
                    ["checkout", "--quiet", materialize_from, "--", *chunk],
                    work_tree=workspace_path,
                    index_file=index_file,
                )
        tree = await self._run_repo_git(["write-tree"], index_file=index_file)
        scope_base = await self._run_repo_git(
            ["commit-tree", tree.strip(), "-p", base_commit, "-m", f"scope {scope_key} base"]
        )
        await self._run_repo_git(["update-ref", f"refs/heads/{branch}", scope_base.strip()])
        await self.inner.restore(workspace_path, inner_snapshot)
        return ScopeWorkspace(
            scope_key=scope_key,
            path=workspace_path,
            branch=branch,
            base_commit=scope_base.strip(),
        )

    async def commit_workspace_state(self, workspace_path: Path, message: str) -> str:
        """全量暂存并提交工作区当前状态，返回提交号。"""
        await self._run_workspace_git(workspace_path, ["add", "-A", "--force"])
        await self._run_workspace_git(
            workspace_path, ["commit", "--quiet", "--allow-empty", "--message", message]
        )
        return (await self._run_workspace_git(workspace_path, ["rev-parse", "HEAD"])).strip()

    async def resolve_ref(self, ref: str) -> str | None:
        """解析完整引用名到提交号；引用不存在返回 None。"""
        if not ref.startswith("refs/"):
            raise WorkspaceRepositoryError(f"须传完整引用名：{ref!r}")
        try:
            return (await self._run_repo_git(["rev-parse", "--verify", "--quiet", ref])).strip()
        except WorkspaceRepositoryError as exc:
            # rev-parse --verify --quiet 仅在引用缺席时退出 1；其余退出码（如仓损坏 128）是真实故障
            if exc.returncode == 1:
                return None
            raise

    async def delete_scope_branch(self, scope_key: str) -> None:
        """删除作用域键对应的那一条分支；旧代次分支是回退重放的事实源，不在删除面。"""
        branch = self.scope_branch_for(scope_key)
        if await self.resolve_ref(f"refs/heads/{branch}") is not None:
            await self._run_repo_git(["branch", "-D", branch])

    async def _init_bare_repo(self) -> None:
        """初始化裸私有仓：禁 hooks、关换行归一、HEAD 指向集成线。"""
        await self._run_git(["init", "--quiet", "--bare", str(self.repo_dir)])
        await self._run_repo_git(["config", "core.hooksPath", ""])
        await self._run_repo_git(["config", "core.autocrlf", "false"])
        info_dir = self.repo_dir / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        # 基线必须逐字节一致：置空 text/filter 属性，压制树内 .gitattributes 的
        # 换行归一与外部 clean 过滤（LFS 等）
        (info_dir / "attributes").write_text("* -text -filter\n", encoding="utf-8")
        await self._run_repo_git(["symbolic-ref", "HEAD", ROOT_INTEGRATION_REF])

    async def _add_root_worktree_state(self) -> None:
        """主趟导入根目录全量状态（含脏文件与未跟踪文件）。"""
        await self._run_repo_git(
            ["add", "-A", "--force", "--", ".", *_BASELINE_EXCLUDE_PATHSPECS],
            work_tree=self.root_dir,
            cwd=self.root_dir,
        )

    def _stage_inner_git_mirror(self) -> Path | None:
        """把用户 .git 复制到根检出之外的暂存目录（保留路径名）。"""
        user_git_dir = self.root_dir / ".git"
        # .git 为文件（linked worktree 的 gitdir 指针）时不可镜像，基线不含内部 git 状态
        if not user_git_dir.is_dir():
            return None
        staging_dir = self.tree_dir / "baseline-stage"
        shutil.rmtree(staging_dir, ignore_errors=True)
        shutil.copytree(user_git_dir, staging_dir / INNER_GIT_RESERVED_PATH, symlinks=True)
        return staging_dir

    async def _list_gitlinks(self) -> list[str]:
        """索引里成为 gitlink 的路径（嵌套 git 仓 / 子模块在基线里只是空目录引用）。"""
        out = await self._run_repo_git(
            ["ls-files", "--stage", "-z"], work_tree=self.root_dir, cwd=self.root_dir
        )
        return [
            record.partition("\t")[2] for record in out.split("\0") if record.startswith("160000 ")
        ]

    async def _add_staged_mirror(self, staging_dir: Path) -> None:
        """独立趟把保留路径镜像加进索引（不受主趟排除约束）。"""
        await self._run_repo_git(
            ["add", "--force", "--", INNER_GIT_RESERVED_PATH],
            work_tree=staging_dir,
            cwd=staging_dir,
        )

    async def _commit_on_integration_line(self, message: str) -> str:
        """把当前索引提交到集成线（HEAD 符号引用），返回提交号。"""
        await self._run_repo_git(
            ["commit", "--quiet", "--allow-empty", "--message", message],
            work_tree=self.root_dir,
            cwd=self.root_dir,
        )
        return (await self._run_repo_git(["rev-parse", "HEAD"])).strip()

    async def _strip_integration_line(
        self, seed: str, writer_local_pathspecs: Sequence[str]
    ) -> str:
        """自 seed 剥除 writer_local 路径与保留路径后提交集成线头。"""
        strip_paths = await self._list_index_paths(
            [*writer_local_pathspecs, INNER_GIT_RESERVED_PATH]
        )
        if not strip_paths:
            return seed
        payload = "\0".join(strip_paths) + "\0"
        await self._run_repo_git(
            ["update-index", "-z", "--force-remove", "--stdin"],
            work_tree=self.root_dir,
            cwd=self.root_dir,
            stdin_text=payload,
        )
        return await self._commit_on_integration_line("workspace integration line init")

    async def _list_index_paths(self, pathspecs: Sequence[str]) -> list[str]:
        """按路径规格列出当前索引中的文件。"""
        if not pathspecs:
            return []
        out = await self._run_repo_git(
            ["ls-files", "-z", "--", *pathspecs],
            work_tree=self.root_dir,
            cwd=self.root_dir,
        )
        return [path for path in out.split("\0") if path]

    async def _enumerate_commit_paths(self, commit: str, pathspecs: Sequence[str]) -> list[str]:
        """枚举某提交中命中路径规格的文件（临时索引，不动共享索引）。"""
        if not pathspecs:
            return []
        temp_index = self.repo_dir / f"index.enumerate-{uuid.uuid4().hex}"
        try:
            await self._run_repo_git(["read-tree", commit], index_file=temp_index)
            out = await self._run_repo_git(
                ["ls-files", "-z", "--", *pathspecs],
                work_tree=self.root_dir,
                cwd=self.root_dir,
                index_file=temp_index,
            )
        finally:
            temp_index.unlink(missing_ok=True)
        return [path for path in out.split("\0") if path]

    async def _run_repo_git(
        self,
        args: Sequence[str],
        *,
        work_tree: Path | None = None,
        index_file: Path | None = None,
        cwd: Path | None = None,
        stdin_text: str | None = None,
    ) -> str:
        """私有仓级 git 调用（GIT_DIR 固定指向 repo.git）。"""
        return await self._run_git(
            args,
            git_dir=self.repo_dir,
            work_tree=work_tree,
            index_file=index_file,
            cwd=cwd,
            stdin_text=stdin_text,
        )

    async def _run_workspace_git(self, workspace_path: Path, args: Sequence[str]) -> str:
        """作用域工作区内 git 调用（环境不带分离变量，由 .git 指针解析）。"""
        return await self._run_git(args, cwd=workspace_path)

    async def _run_git(
        self,
        args: Sequence[str],
        *,
        git_dir: Path | None = None,
        work_tree: Path | None = None,
        index_file: Path | None = None,
        cwd: Path | None = None,
        stdin_text: str | None = None,
    ) -> str:
        """执行 git 子进程并返回 stdout 文本。"""
        stdin_bytes = (
            stdin_text.encode("utf-8", "surrogateescape") if stdin_text is not None else None
        )
        stdout_bytes = await run_git(
            args,
            git_dir=git_dir,
            work_tree=work_tree,
            index_file=index_file,
            cwd=cwd,
            input_bytes=stdin_bytes,
        )
        # stdout 可能再经 stdin 交给 git（ls-files 输出进 update-index/checkout）：
        # surrogateescape 保证非 UTF-8 路径字节可往返
        return stdout_bytes.decode("utf-8", "surrogateescape")


@dataclass(frozen=True)
class _GitFile:
    """内层仓 .git 下随快照保留的一个文件（config / hooks / info / logs）。"""

    relative: str  # 相对 .git 的路径
    mode: int  # 0o100644 / 0o100755 / 0o120000
    data: bytes


@dataclass(frozen=True)
class InnerRepoRead:
    """一次读取的内层仓状态：manifest 状态、原始 index 字节与暂存区条目。"""

    state: InnerGitState
    index: bytes | None
    entries: tuple[IndexEntry, ...]


def _tail(stderr: bytes) -> str:
    """stderr 尾部转文本（仅供诊断，非法字节替换）。"""
    return stderr.decode("utf-8", "replace").strip()[-300:]


def _collect_git_files(git_dir: Path, *, include_config: bool) -> tuple[_GitFile, ...]:
    """读出内层仓随快照保留的文件：config 与 hooks / info / logs 目录下的全部文件。"""
    collected: list[_GitFile] = []
    for name in (("config",) if include_config else ()) + _INNER_SNAPSHOT_DIRS:
        base = git_dir / name
        if base.is_symlink() or not base.exists():
            continue
        for path in [base] if base.is_file() else sorted(base.rglob("*")):
            if path.is_symlink():
                relative = path.relative_to(git_dir).as_posix()
                collected.append(_GitFile(relative, 0o120000, os.fsencode(os.readlink(path))))
            elif path.is_file():
                relative = path.relative_to(git_dir).as_posix()
                mode = 0o100755 if path.stat().st_mode & 0o111 else 0o100644
                collected.append(_GitFile(relative, mode, path.read_bytes()))
    return tuple(collected)


def _reflog_commit_ids(git_dir: Path) -> frozenset[str]:
    """reflog 各行首两个字段里出现过的非零对象号。"""
    logs_dir = git_dir / "logs"
    ids: set[str] = set()
    if not logs_dir.is_dir():
        return frozenset()
    for path in sorted(logs_dir.rglob("*")):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            for field in line.split(" ", 2)[:2]:
                if len(field) == 40 and field.strip("0123456789abcdef") == "":
                    ids.add(field)
    return frozenset(ids) - {"0" * 40}


def _extract_git_files(archive: bytes, git_dir: Path) -> bytes | None:
    """把快照树保留路径下的静态文件写回内层仓的 .git；返回 index 原始字节（无则 None）。"""
    prefix = f"{INNER_GIT_RESERVED_PATH}/"
    index_bytes: bytes | None = None
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in tar:
            if member.isdir() or not member.name.startswith(prefix):
                continue
            relative = member.name[len(prefix) :]
            if relative.startswith(("index-tree/", "index-unmerged/")):
                continue
            source = tar.extractfile(member)
            data = source.read() if source is not None else b""
            if relative == "index":
                index_bytes = data
                continue
            if relative == "manifest.json":
                continue
            target = git_dir.joinpath(*relative.split("/"))
            if ".." in target.relative_to(git_dir).parts:
                raise WorkspaceRepositoryError(f"内层快照含越界路径：{relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if member.issym():
                target.unlink(missing_ok=True)
                os.symlink(member.linkname, target)
            else:
                target.write_bytes(data)
                target.chmod(member.mode & 0o777)
    return index_bytes


class InnerGitStore:
    """外层私有仓里内层 git 快照的读写面：导入、捕获、恢复、发布。"""

    def __init__(self, repository: WorkspaceRepository) -> None:
        """绑定所属私有仓：快照对象与引用都落在它的对象库与引用命名空间。"""
        self._repository = repository

    @property
    def repo_dir(self) -> Path:
        """外层私有仓目录。"""
        return self._repository.repo_dir

    @property
    def tree_dir(self) -> Path:
        """外层树目录（快照暂存与临时索引的落点）。"""
        return self._repository.tree_dir

    @property
    def root_dir(self) -> Path:
        """用户根目录。"""
        return self._repository.root_dir

    # ── git 调用面 ──────────────────────────────────────────────

    async def _outer(
        self,
        args: Sequence[str],
        *,
        index_file: Path | None = None,
        work_tree: Path | None = None,
        input_bytes: bytes | None = None,
    ) -> bytes:
        """外层私有仓级 git 调用，返回 stdout 原始字节。"""
        return await run_git(
            args,
            git_dir=self.repo_dir,
            index_file=index_file,
            work_tree=work_tree,
            input_bytes=input_bytes,
        )

    async def _outer_try(self, args: Sequence[str]) -> tuple[int, str]:
        """需要读退出码的外层判定：返回 (退出码, stdout 文本)；退出 1 以外的失败仍抛错。"""
        proc = await start_git(args, git_dir=self.repo_dir)
        stdout, stderr = await proc.communicate()
        if proc.returncode not in (0, 1):
            raise WorkspaceRepositoryError(
                f"git {' '.join(args)} 失败（rc={proc.returncode}）：{_tail(stderr)}",
                returncode=proc.returncode,
            )
        return proc.returncode, stdout.decode("utf-8", "surrogateescape")

    async def _inner(
        self,
        args: Sequence[str],
        *,
        git_dir: Path,
        work_tree: Path | None = None,
        input_text: str | None = None,
    ) -> str:
        """内核发起的内层 git 命令：禁 hooks、只读访问；成功返回 stdout 文本。"""
        proc = await self._start_inner(args, git_dir=git_dir, work_tree=work_tree)
        stdout, stderr = await proc.communicate(
            input_text.encode("utf-8", "surrogateescape") if input_text is not None else None
        )
        if proc.returncode != 0:
            raise WorkspaceRepositoryError(
                f"内层 git {' '.join(args)} 失败（rc={proc.returncode}）：{_tail(stderr)}",
                returncode=proc.returncode,
            )
        return stdout.decode("utf-8", "surrogateescape")

    async def _inner_try(
        self, args: Sequence[str], *, git_dir: Path, work_tree: Path | None
    ) -> tuple[int, str]:
        """需要读退出码的内层判定：返回 (退出码, stdout 文本)；退出 1 以外的失败仍抛错。"""
        proc = await self._start_inner(args, git_dir=git_dir, work_tree=work_tree)
        stdout, stderr = await proc.communicate()
        if proc.returncode not in (0, 1):
            raise WorkspaceRepositoryError(
                f"内层 git 不可用：git {' '.join(args)} 失败（rc={proc.returncode}）：{_tail(stderr)}",
                returncode=proc.returncode,
            )
        return proc.returncode, stdout.decode("utf-8", "surrogateescape")

    async def _start_inner(
        self,
        args: Sequence[str],
        *,
        git_dir: Path,
        work_tree: Path | None = None,
        index_file: Path | None = None,
    ) -> asyncio.subprocess.Process:
        """启动内核发起的内层 git 子进程（带内层命令的公共开关与只读访问约定）。"""
        return await start_git(
            (*_INNER_GIT_ARGS, *args),
            git_dir=git_dir,
            work_tree=work_tree,
            index_file=index_file,
            extra_env=_READ_ONLY_ENV,
        )

    async def update_refs(
        self, script: Sequence[str], *, git_dir: Path | None = None, inner: bool = False
    ) -> None:
        """单事务移动一批引用：script 各行是一条 update-ref --stdin 命令，任一失败全部不落。

        inner 为真时目标是内层仓（用户仓或节点仓），带内层命令的公共开关。
        """
        payload = "".join(f"{line}\n" for line in script).encode("utf-8", "surrogateescape")
        if inner:
            if git_dir is None:
                raise ValueError("inner=True 须给出内层仓目录")
            proc = await self._start_inner(["update-ref", "--stdin"], git_dir=git_dir)
        else:
            proc = await start_git(["update-ref", "--stdin"], git_dir=git_dir or self.repo_dir)
        _stdout, stderr = await proc.communicate(payload)
        if proc.returncode != 0:
            raise WorkspaceRepositoryError(
                f"git update-ref --stdin 失败（rc={proc.returncode}）：{_tail(stderr)}",
                returncode=proc.returncode,
            )

    async def _local_config_pairs(self, git_dir: Path, work_tree: Path) -> list[tuple[str, str]]:
        """内层仓本地配置的生效键值（include 已展开）。"""
        raw = await self._inner(
            ["config", "--local", "--list", "--null", "--includes"],
            git_dir=git_dir,
            work_tree=work_tree,
        )
        pairs: list[tuple[str, str]] = []
        for item in raw.split("\0"):
            if item:
                key, _separator, value = item.partition("\n")
                pairs.append((key, value))
        return pairs

    # ── 前置校验 ────────────────────────────────────────────────

    async def precheck(self) -> None:
        """开启内层 git 托管的前置校验：根 .git 形态与用户仓的可迁移性，任一不满足显式拒绝。"""
        git_dir = self.root_dir / ".git"
        if git_dir.is_file():
            raise WorkspaceRepositoryError(
                "根目录的 .git 是文件（linked worktree / 子模块形态）：内层 git 托管本期不支持，"
                "请在主工作目录运行，或关闭 inner_git"
            )
        if not git_dir.exists():
            return
        # 不带 work_tree：设了 GIT_WORK_TREE 时裸仓也会报 false
        proc = await start_git(["rev-parse", "--is-bare-repository"], git_dir=git_dir)
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise WorkspaceRepositoryError(f"根目录的 .git 不是有效的 git 仓：{_tail(err)}")
        if out.strip() == b"true":
            raise WorkspaceRepositoryError("根目录的 .git 是裸仓：内层 git 托管要求带工作区的仓")
        config: dict[str, list[str]] = {}
        for key, value in await self._local_config_pairs(git_dir, self.root_dir):
            config.setdefault(key, []).append(value)
        unsupported: list[str] = []
        if (git_dir / "shallow").exists():
            unsupported.append("浅克隆（shallow）")
        if (git_dir / "lfs").is_dir():
            unsupported.append("Git LFS（.git/lfs）")
        if config.get("extensions.worktreeconfig") == ["true"]:
            unsupported.append("extensions.worktreeConfig")
        if config.get("core.splitindex") == ["true"]:
            unsupported.append("core.splitIndex")
        if "extensions.partialclone" in config or any(
            values == ["true"]
            for key, values in config.items()
            if key.startswith("remote.") and key.endswith(".promisor")
        ):
            unsupported.append("partial clone")
        if unsupported:
            raise WorkspaceRepositoryError(
                "内层 git 托管本期不支持以下形态，请先处理或关闭 inner_git："
                + "、".join(unsupported)
            )
        tracked = await self._inner(
            ["ls-files", "-z", "--", ".workflow-controller"],
            git_dir=git_dir,
            work_tree=self.root_dir,
        )
        names = [name for name in tracked.split("\0") if name]
        if names:
            raise WorkspaceRepositoryError(
                "用户仓已跟踪内核托管目录下的路径（"
                + ", ".join(names[:3])
                + "）：请先 untrack 或移出，再开启 inner_git"
            )

    # ── 读取 ────────────────────────────────────────────────────

    async def _read_head(self, git_dir: Path, work_tree: Path | None) -> InnerHead:
        """读 HEAD：符号目标（分离为 None）与解析到的提交（未生为 None）。"""
        code, out = await self._inner_try(
            ["symbolic-ref", "-q", "HEAD"], git_dir=git_dir, work_tree=work_tree
        )
        symref: str | None = out.strip() if code == 0 else None
        code, out = await self._inner_try(
            ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
            git_dir=git_dir,
            work_tree=work_tree,
        )
        return InnerHead(symref=symref, commit=out.strip() if code == 0 else None)

    async def read_repo(self, git_dir: Path, *, work_tree: Path | None) -> InnerRepoRead:
        """读取一个内层仓的当前状态（只读）：HEAD、全部引用、原始 index 与暂存区条目。"""
        head = await self._read_head(git_dir, work_tree)
        refs = parse_for_each_ref(
            await self._inner(
                ["for-each-ref", f"--format={_REF_FORMAT}"], git_dir=git_dir, work_tree=work_tree
            )
        )
        listing = await self._inner(
            ["ls-files", "--stage", "--debug", "-z"], git_dir=git_dir, work_tree=work_tree
        )
        entries, _flags = parse_index_stage(listing)
        index_path = git_dir / "index"
        index = await asyncio.to_thread(index_path.read_bytes) if index_path.is_file() else None
        return InnerRepoRead(
            state=InnerGitState(
                head=head, refs=refs, unmerged=any(entry.stage for entry in entries)
            ),
            index=index,
            entries=entries,
        )

    async def read_index_fingerprint(self, git_dir: Path, work_tree: Path) -> tuple[object, ...]:
        """读内层仓暂存区的语义指纹（stage 条目与标志位，不含 stat 缓存）。"""
        listing = await self._inner(
            ["ls-files", "--stage", "--debug", "-z"], git_dir=git_dir, work_tree=work_tree
        )
        return index_fingerprint(listing)

    async def manifest(self, snapshot: str) -> InnerGitState:
        """读内层快照的 manifest。"""
        raw = await self._outer(
            ["cat-file", "blob", f"{snapshot}:{INNER_GIT_RESERVED_PATH}/manifest.json"]
        )
        return decode_manifest(raw.decode("utf-8"))

    async def root_refs(self) -> dict[str, InnerRef]:
        """托管内层根仓的当前引用（按原始 ref 名）。"""
        out = (
            await self._outer(["for-each-ref", f"--format={_REF_FORMAT}", INNER_ROOT_REF_PREFIX])
        ).decode("utf-8", "surrogateescape")
        strip = len(INNER_ROOT_REF_PREFIX)
        return {
            ref.name[strip:]: replace(ref, name=ref.name[strip:]) for ref in parse_for_each_ref(out)
        }

    async def root_head(self) -> InnerHead:
        """托管内层根仓的 HEAD：符号目标（原始 ref 名）或分离的提交；引用不存在即未生。"""
        code, out = await self._outer_try(["symbolic-ref", "-q", INNER_ROOT_HEAD_REF])
        target = out.strip()
        symref: str | None = (
            target[len(INNER_ROOT_REF_PREFIX) :]
            if code == 0 and target.startswith(INNER_ROOT_REF_PREFIX)
            else None
        )
        code, out = await self._outer_try(
            ["rev-parse", "--verify", "--quiet", f"{INNER_ROOT_HEAD_REF}^{{commit}}"]
        )
        return InnerHead(symref=symref, commit=out.strip() if code == 0 else None)

    async def set_root_head_symref(self, target: str) -> None:
        """把托管内层根 HEAD 设为符号引用（目标须在根引用镜像命名空间内）。"""
        await self._outer(["symbolic-ref", INNER_ROOT_HEAD_REF, target])

    async def delete_root_head_symref(self) -> None:
        """删掉托管内层根 HEAD 的符号引用（随后落成分离态）。"""
        await self._outer(["symbolic-ref", "--delete", INNER_ROOT_HEAD_REF])

    async def set_detached_root_head(self, commit: str) -> None:
        """把托管内层根 HEAD 落成分离提交（不经符号引用解引用）。"""
        await self._outer(["update-ref", "--no-deref", INNER_ROOT_HEAD_REF, commit])

    async def existing_commits(self, ids: Iterable[str]) -> tuple[str, ...]:
        """过滤出外层私有仓里确实存在且为提交的对象号（按字典序）。"""
        unique = sorted(set(ids))
        if not unique:
            return ()
        proc = await start_git(["cat-file", "--batch-check"], git_dir=self.repo_dir)
        stdout, stderr = await proc.communicate("".join(f"{item}\n" for item in unique).encode())
        if proc.returncode != 0:
            raise WorkspaceRepositoryError(f"git cat-file --batch-check 失败：{_tail(stderr)}")
        kept = [
            fields[0]
            for line in stdout.decode("utf-8", "replace").splitlines()
            if len(fields := line.split(" ", 2)) == 3 and fields[1] == "commit"
        ]
        return tuple(kept)

    # ── 对象打包 ────────────────────────────────────────────────

    async def _pipe_pack(
        self,
        *,
        source_args: Sequence[str],
        source_git_dir: Path,
        source_stdin: bytes,
        sink_git_dir: Path,
        sink_inner: bool,
        source_work_tree: Path | None = None,
    ) -> None:
        """把一个仓按 pack-objects 参数打出的包流式喂给另一个仓的 index-pack。"""
        source = await start_git(
            source_args,
            git_dir=source_git_dir,
            work_tree=source_work_tree,
            extra_env=_READ_ONLY_ENV,
        )
        sink = (
            await self._start_inner(["index-pack", "--stdin"], git_dir=sink_git_dir)
            if sink_inner
            else await start_git(["index-pack", "--stdin"], git_dir=sink_git_dir)
        )
        pump_error: BaseException | None = None
        assert source.stdout is not None and source.stdin is not None and sink.stdin is not None
        try:
            source.stdin.write(source_stdin)
            await source.stdin.drain()
            source.stdin.close()
            while chunk := await source.stdout.read(1 << 20):
                sink.stdin.write(chunk)
                await sink.stdin.drain()
        except BrokenPipeError:
            pass  # 接收端先失败：以 index-pack 的退出码为准
        except BaseException as exc:
            pump_error = exc
            source.kill()
            sink.kill()
        finally:
            sink.stdin.close()
        _out, source_err = await source.communicate()
        _out, sink_err = await sink.communicate()
        if pump_error is not None:
            raise WorkspaceRepositoryError(f"内层对象打包中断：{pump_error}") from pump_error
        if source.returncode != 0:
            raise WorkspaceRepositoryError(
                f"git pack-objects 失败（rc={source.returncode}）：{_tail(source_err)}"
            )
        if sink.returncode != 0:
            raise WorkspaceRepositoryError(
                f"git index-pack 失败（rc={sink.returncode}）：{_tail(sink_err)}"
            )

    async def pack_from(
        self, git_dir: Path, *, work_tree: Path | None, local_only: bool = False
    ) -> None:
        """把一个仓可达的全部对象（或仅其局部对象）打包进外层私有仓。

        --revs 自 stdin 读修订参数，传空输入即只按命令行的 --all / --reflog /
        --indexed-objects 取对象；--local 只取节点局部对象，向 alternates 借的不重复打包。
        """
        await self._pipe_pack(
            source_args=[
                "pack-objects",
                "--revs",
                "--all",
                "--reflog",
                "--indexed-objects",
                *(["--local"] if local_only else []),
                "--stdout",
            ],
            source_git_dir=git_dir,
            source_work_tree=work_tree,
            source_stdin=b"",
            sink_git_dir=self.repo_dir,
            sink_inner=False,
        )

    # ── 快照构造 ────────────────────────────────────────────────

    async def _feed_entries(
        self,
        entries: Sequence[IndexEntry],
        prefix: str,
        index_file: Path,
        *,
        by_stage: bool = False,
    ) -> None:
        """把暂存区条目追加进临时索引（落在 prefix 之下）。

        by_stage 用于含未合并条目的暂存区：各 stage 的条目分落 s<stage>/ 之下并
        统一记为 stage 0，否则索引本身成为未合并态、写不出树。
        """
        lines = "".join(
            f"{entry.mode} {entry.sha} {0 if by_stage else entry.stage}\t"
            f"{prefix}{f's{entry.stage}/' if by_stage else ''}{entry.path}\0"
            for entry in entries
        )
        await self._outer(
            ["update-index", "-z", "--index-info"],
            index_file=index_file,
            input_bytes=lines.encode("utf-8", "surrogateescape"),
        )

    async def _build_snapshot(
        self,
        *,
        read: InnerRepoRead,
        config_text: str | None,
        files: Sequence[_GitFile],
        extra_commits: Sequence[str],
        label: str,
    ) -> str:
        """落一个内层快照提交并登记快照引用，返回提交号。

        树里只有保留路径：manifest、原始 index、暂存区对应的树（保可达）与静态
        文件。父集合取 HEAD 与全部引用解析到的提交，以及 reflog 里出现的提交。
        """
        stage_dir = self.tree_dir / f"snapshot-stage-{uuid.uuid4().hex}"
        base = stage_dir / INNER_GIT_RESERVED_PATH
        base.mkdir(parents=True)
        snap_index = self.repo_dir / f"index.snapshot-{uuid.uuid4().hex}"
        entry_index = self.repo_dir / f"index.snapshot-entries-{uuid.uuid4().hex}"
        try:
            index_tree: str | None = None
            if read.entries and not read.state.unmerged:
                await self._feed_entries(read.entries, "", entry_index)
                index_tree = (
                    (await self._outer(["write-tree"], index_file=entry_index)).decode().strip()
                )
            for item in files:
                target = base.joinpath(*item.relative.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                if item.mode == 0o120000:
                    os.symlink(item.data.decode("utf-8", "surrogateescape"), target)
                else:
                    target.write_bytes(item.data)
                    target.chmod(0o755 if item.mode == 0o100755 else 0o644)
            if config_text is not None:
                (base / "config").write_text(config_text, encoding="utf-8")
            if read.index is not None:
                (base / "index").write_bytes(read.index)
            manifest = InnerGitState(
                head=read.state.head,
                refs=read.state.refs,
                index_tree=index_tree,
                unmerged=read.state.unmerged,
            )
            (base / "manifest.json").write_text(encode_manifest(manifest), encoding="utf-8")
            await self._outer(
                ["add", "--force", "-A", "--", INNER_GIT_RESERVED_PATH],
                index_file=snap_index,
                work_tree=stage_dir,
            )
            if read.entries:
                retained = "index-unmerged" if read.state.unmerged else "index-tree"
                await self._feed_entries(
                    read.entries,
                    f"{INNER_GIT_RESERVED_PATH}/{retained}/",
                    snap_index,
                    by_stage=read.state.unmerged,
                )
            tree = (await self._outer(["write-tree"], index_file=snap_index)).decode().strip()
        finally:
            await asyncio.to_thread(shutil.rmtree, stage_dir, ignore_errors=True)
            snap_index.unlink(missing_ok=True)
            entry_index.unlink(missing_ok=True)
        return await self._commit_snapshot(
            state=read.state, tree=tree, label=label, extra_commits=extra_commits
        )

    async def _write_blob(self, data: bytes) -> str:
        """把字节写成一个 blob 并返回对象号（不过滤、不做换行转换）。"""
        raw = await self._outer(["hash-object", "-w", "--no-filters", "--stdin"], input_bytes=data)
        return raw.decode().strip()

    async def _commit_snapshot(
        self,
        *,
        state: InnerGitState,
        tree: str,
        label: str,
        extra_commits: Sequence[str] = (),
    ) -> str:
        """按树落内层快照提交并登记快照引用；父集合为全部已知提交。"""
        parents = await self.existing_commits((*state.commits, *extra_commits))
        args = [
            "commit-tree",
            tree,
            *(arg for parent in parents for arg in ("-p", parent)),
            "-m",
            f"inner git snapshot: {label}",
        ]
        snapshot = (await self._outer(args)).decode().strip()
        # 引用名就是快照提交号：同内容重建得到同一提交，引用已在即无事可做（update 幂等）
        await self.update_refs([f"update {inner_snapshot_ref(snapshot)} {snapshot}"])
        return snapshot

    async def clean_index_bytes(self, tree: str) -> bytes:
        """树的干净索引（无 stat 信息、带 cache-tree）：根内层快照的暂存区取它。"""
        temp_index = self.repo_dir / f"index.clean-{uuid.uuid4().hex}"
        try:
            await self._outer(["read-tree", tree], index_file=temp_index)
            return await asyncio.to_thread(temp_index.read_bytes)
        finally:
            temp_index.unlink(missing_ok=True)

    async def build_root_snapshot(
        self, *, state: InnerGitState, tree: str | None, baseline: str
    ) -> str:
        """由托管内层状态直接构造根内层快照（根目录没有可读的内层仓）。

        暂存区取 tree 的干净索引（tree 为 None 即空暂存区）；config / hooks / info /
        logs 沿用基线快照里的条目，不重新读用户仓。
        """
        temp_index = self.repo_dir / f"index.root-snapshot-{uuid.uuid4().hex}"
        try:
            static_paths = [
                f"{INNER_GIT_RESERVED_PATH}/{name}" for name in ("config", *_INNER_SNAPSHOT_DIRS)
            ]
            proc = await start_git(
                ["ls-tree", "-r", "-z", baseline, "--", *static_paths], git_dir=self.repo_dir
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise WorkspaceRepositoryError(f"读取基线内层快照失败：{_tail(stderr)}")
            entries = [
                f"{meta.split(' ', 2)[0]} {meta.split(' ', 2)[2]}\t{path}\0"
                for record in stdout.decode("utf-8", "surrogateescape").split("\0")
                if record
                for meta, _sep, path in (record.partition("\t"),)
            ]
            if entries:
                await self._outer(
                    ["update-index", "-z", "--index-info"],
                    index_file=temp_index,
                    input_bytes="".join(entries).encode("utf-8", "surrogateescape"),
                )
            if tree is not None:
                index_sha = await self._write_blob(await self.clean_index_bytes(tree))
                await self._outer(
                    [
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        f"100644,{index_sha},{INNER_GIT_RESERVED_PATH}/index",
                    ],
                    index_file=temp_index,
                )
            manifest_sha = await self._write_blob(encode_manifest(state).encode("utf-8"))
            await self._outer(
                [
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    f"100644,{manifest_sha},{INNER_GIT_RESERVED_PATH}/manifest.json",
                ],
                index_file=temp_index,
            )
            tree_sha = (await self._outer(["write-tree"], index_file=temp_index)).decode().strip()
        finally:
            temp_index.unlink(missing_ok=True)
        return await self._commit_snapshot(state=state, tree=tree_sha, label="integration point")

    async def ignored_paths(
        self, git_dir: Path, *, work_tree: Path, paths: Sequence[str]
    ) -> frozenset[str]:
        """按内层仓的忽略规则筛出被忽略的路径（不看暂存区：候选都是尚未跟踪的路径）。"""
        if not paths:
            return frozenset()
        payload = "".join(f"{path}\0" for path in paths).encode("utf-8", "surrogateescape")
        proc = await self._start_inner(
            ["check-ignore", "--no-index", "-z", "--stdin"], git_dir=git_dir, work_tree=work_tree
        )
        stdout, stderr = await proc.communicate(payload)
        if proc.returncode not in (0, 1):
            raise WorkspaceRepositoryError(
                f"读取内层仓忽略规则失败（rc={proc.returncode}）：{_tail(stderr)}",
                returncode=proc.returncode,
            )
        return frozenset(
            path for path in stdout.decode("utf-8", "surrogateescape").split("\0") if path
        )

    # ── 基线导入 / 捕获 / 恢复 ──────────────────────────────────

    async def import_baseline(self, *, integration_head: str) -> str:
        """内层基线导入：打包用户仓可达对象、落基线内层快照并立全部内层引用；返回快照提交。"""
        git_dir = self.root_dir / ".git"
        if git_dir.is_dir():
            await self.pack_from(git_dir, work_tree=self.root_dir)
            read = await self.read_repo(git_dir, work_tree=self.root_dir)
            config_text = canonical_inner_config(
                await self._local_config_pairs(git_dir, self.root_dir)
            )
            files = await asyncio.to_thread(_collect_git_files, git_dir, include_config=False)
            extra = await self.existing_commits(_reflog_commit_ids(git_dir))
        else:
            read = InnerRepoRead(
                state=InnerGitState(head=InnerHead(symref=None, commit=None), refs=()),
                index=None,
                entries=(),
            )
            config_text = None
            files = ()
            extra = ()
        snapshot = await self._build_snapshot(
            read=read, config_text=config_text, files=files, extra_commits=extra, label="baseline"
        )
        head = read.state.head
        script = [
            f"create {INNER_BASELINE_REF} {snapshot}",
            f"create {inner_point_ref(integration_head)} {snapshot}",
        ]
        if head.commit is not None:
            script.append(f"create {INNER_LINE_REF} {head.commit}")
        if head.symref is None and head.commit is not None:
            script.append(f"create {INNER_ROOT_HEAD_REF} {head.commit}")
        script.extend(f"create {root_ref_name(ref.name)} {ref.object}" for ref in read.state.refs)
        await self.update_refs(script)
        if head.symref is not None:
            await self._outer(["symbolic-ref", INNER_ROOT_HEAD_REF, root_ref_name(head.symref)])
        return snapshot

    async def capture(self, git_dir: Path, *, work_tree: Path, label: str) -> str:
        """从节点内层仓捕获内层快照：先把节点局部对象增量打包进外层，再落快照提交。"""
        if not git_dir.is_dir():
            raise WorkspaceRepositoryError(f"作用域内层 git 仓缺失：{git_dir}")
        await self.pack_from(git_dir, work_tree=work_tree, local_only=True)
        read = await self.read_repo(git_dir, work_tree=work_tree)
        files = await asyncio.to_thread(_collect_git_files, git_dir, include_config=True)
        extra = await self.existing_commits(_reflog_commit_ids(git_dir))
        return await self._build_snapshot(
            read=read, config_text=None, files=files, extra_commits=extra, label=label
        )

    async def restore(self, workspace: Path, snapshot: str) -> None:
        """按内层快照在工作区里恢复真实内层仓（对象经 alternates 只读共享外层私有仓）。"""
        state = await self.manifest(snapshot)
        await run_git(["init", "--quiet", str(workspace)])
        git_dir = workspace / ".git"
        objects_info = git_dir / "objects" / "info"
        objects_info.mkdir(parents=True, exist_ok=True)
        (objects_info / "alternates").write_text(f"{self.repo_dir / 'objects'}\n", encoding="utf-8")
        archive = await self._outer(["archive", "--format=tar", snapshot, INNER_GIT_RESERVED_PATH])
        index_bytes = await asyncio.to_thread(_extract_git_files, archive, git_dir)
        script = [f"create {ref.name} {ref.object}" for ref in state.refs]
        if script:
            await self.update_refs(script, git_dir=git_dir, inner=True)
        for ref in state.refs:
            if ref.symref:
                await self._inner(
                    ["symbolic-ref", ref.name, ref.symref], git_dir=git_dir, work_tree=workspace
                )
        head = state.head
        if head.symref is not None:
            await self._inner(
                ["symbolic-ref", "HEAD", head.symref], git_dir=git_dir, work_tree=workspace
            )
        elif head.commit is not None:
            await self._inner(
                ["update-ref", "--no-deref", "HEAD", head.commit],
                git_dir=git_dir,
                work_tree=workspace,
            )
        if index_bytes is not None:
            (git_dir / "index").write_bytes(index_bytes)
        elif head.commit is not None:
            await self._inner(["read-tree", head.commit], git_dir=git_dir, work_tree=workspace)
        # 恢复的 index 带的是源仓的 stat 信息：刷新一次，免得节点的首次 git status 逐文件重验
        proc = await self._start_inner(
            ["update-index", "-q", "--refresh"], git_dir=git_dir, work_tree=workspace
        )
        await proc.communicate()

    # ── 运行结束发布与导出 ──────────────────────────────────────

    async def _blob_at(self, snapshot: str, relative: str) -> bytes | None:
        """读内层快照保留路径下的一个 blob；快照里没有该文件返回 None。"""
        proc = await start_git(
            ["cat-file", "blob", f"{snapshot}:{INNER_GIT_RESERVED_PATH}/{relative}"],
            git_dir=self.repo_dir,
        )
        stdout, _stderr = await proc.communicate()
        return stdout if proc.returncode == 0 else None

    async def snapshot_index_fingerprint(self, snapshot: str) -> tuple[object, ...]:
        """内层快照里暂存区的语义指纹（按快照保存的原始 index 读出；没有 index 即空暂存区）。"""
        raw_index = await self._blob_at(snapshot, "index")
        if raw_index is None:
            return ((), ())
        temp_index = self.repo_dir / f"index.fingerprint-{uuid.uuid4().hex}"
        try:
            await asyncio.to_thread(temp_index.write_bytes, raw_index)
            listing = await self._outer(
                ["ls-files", "--stage", "--debug", "-z"], index_file=temp_index
            )
            return index_fingerprint(listing.decode("utf-8", "surrogateescape"))
        finally:
            temp_index.unlink(missing_ok=True)

    async def tree_fingerprint(self, tree: str) -> tuple[object, ...]:
        """一棵树对应的暂存区语义指纹（全部 stage 0、无标志位）。"""
        out = await self._outer(["ls-tree", "-r", "-z", tree])
        entries = tuple(
            (fields[0], fields[2], 0, path)
            for record in out.decode("utf-8", "surrogateescape").split("\0")
            if record
            for meta, _tab, path in (record.partition("\t"),)
            for fields in (meta.split(" "),)
            if len(fields) == 3
        )
        return (entries, ())

    async def snapshot_parents(self, snapshot: str) -> tuple[str, ...]:
        """内层快照提交的父集合：快照时刻已知的全部提交。"""
        out = await self._outer(["rev-list", "--parents", "-n", "1", snapshot])
        return tuple(out.decode().split()[1:])

    async def publish_to_user(
        self,
        *,
        baseline: str,
        baseline_state: InnerGitState,
        target: InnerGitState,
    ) -> None:
        """把托管内层历史写回用户仓：运行期间用户仓零修改，只在这一刻写。

        步骤：导入新对象（以内层基线快照的父集合为排除基准）→ 引用按目标更新 →
        HEAD 落定 → 暂存区更新到目标提交的树。各步幂等：已是目标值的跳过，仍是
        基线值的才写，出现第三方值即停、不覆盖用户仓；发布中断后可重入。
        """
        root = self.root_dir
        git_dir = root / ".git"
        if not git_dir.exists():
            await run_git(["init", "--quiet", str(root)])
        before, after = baseline_state.ref_map(), target.ref_map()
        changes: list[tuple[str, str | None, str | None]] = []
        for name in sorted(set(before) | set(after)):
            old, new = before.get(name), after.get(name)
            old_object, new_object = (old.object if old else None), (new.object if new else None)
            if old_object != new_object:
                changes.append((name, new_object, old_object))
        wants = sorted(
            {sha for sha in (target.head.commit, *(new for _n, new, _o in changes if new)) if sha}
        )
        if wants:
            nots = await self.snapshot_parents(baseline)
            revs = "".join(f"{sha}\n" for sha in (*wants, *(f"^{sha}" for sha in nots)))
            await self._pipe_pack(
                source_args=["pack-objects", "--revs", "--stdout"],
                source_git_dir=self.repo_dir,
                source_stdin=revs.encode(),
                sink_git_dir=git_dir,
                sink_inner=True,
            )
        pending: list[str] = []
        for name, new_object, old_object in changes:
            current = await self._user_ref(git_dir, name)
            if new_object is None:
                if current is None:
                    continue
                if current != old_object:
                    raise WorkspaceRepositoryError(f"用户仓引用 {name} 出现第三方值，停止发布")
                pending.append(f"delete {name} {old_object}")
            elif current != new_object:
                if current is not None and current != old_object:
                    raise WorkspaceRepositoryError(f"用户仓引用 {name} 出现第三方值，停止发布")
                pending.append(
                    f"create {name} {new_object}"
                    if current is None
                    else f"update {name} {new_object} {old_object}"
                )
        if pending:
            await self.update_refs(pending, git_dir=git_dir, inner=True)
        code, out = await self._inner_try(
            ["symbolic-ref", "-q", "HEAD"], git_dir=git_dir, work_tree=root
        )
        current_symref: str | None = out.strip() if code == 0 else None
        code, out = await self._inner_try(
            ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], git_dir=git_dir, work_tree=root
        )
        current_commit: str | None = out.strip() if code == 0 else None
        head = target.head
        if head.symref is not None:
            if current_symref != head.symref:
                await self._inner(
                    ["symbolic-ref", "HEAD", head.symref], git_dir=git_dir, work_tree=root
                )
        elif head.commit is not None and current_commit != head.commit:
            if current_symref is not None:
                await self._inner(
                    ["symbolic-ref", "--delete", "HEAD"], git_dir=git_dir, work_tree=root
                )
            await self._inner(
                ["update-ref", "--no-deref", "HEAD", head.commit], git_dir=git_dir, work_tree=root
            )
        if head.commit is not None:
            # 不带 -u：只把暂存区对齐到目标提交的树，工作区文件已是集成线的状态
            await self._inner(
                ["read-tree", await self._repository.commit_tree(head.commit)],
                git_dir=git_dir,
                work_tree=root,
            )

    async def _user_ref(self, git_dir: Path, name: str) -> str | None:
        """用户仓里一个引用当前指向的对象；引用不存在返回 None。"""
        code, out = await self._inner_try(
            ["rev-parse", "--verify", "--quiet", name], git_dir=git_dir, work_tree=git_dir.parent
        )
        return out.strip() if code == 0 else None

    async def export_bundle(self, path: Path, *, baseline: str) -> Path:
        """把托管内层历史线导出为 bundle 文件，不修改用户仓。

        以内层基线快照的父集合为前置（增量包）。线头没有超出前置的新对象时增量包
        装不下线头（基线可达的引用会被前置剔除，只剩注释标签对象之类），退回完整包。
        bundle 里的引用沿用托管命名：内层线头 refs/inner-git/line/head 与根引用镜像
        refs/inner-git/root/refs/<原始 ref 名>。
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        candidates = [
            INNER_LINE_REF,
            *(root_ref_name(name) for name in sorted(await self.root_refs())),
        ]
        existing: list[str] = []
        for ref in candidates:
            code, _out = await self._outer_try(["rev-parse", "--verify", "--quiet", ref])
            if code == 0:
                existing.append(ref)
        if not existing:
            raise WorkspaceRepositoryError("托管内层历史线为空，没有可导出的内容")
        nots = await self.snapshot_parents(baseline)
        incremental = [*(f"^{sha}" for sha in nots), *existing]
        if await self._create_bundle(path, incremental) and (
            INNER_LINE_REF not in existing or INNER_LINE_REF in await self._bundle_heads(path)
        ):
            return path
        if not await self._create_bundle(path, existing):
            raise WorkspaceRepositoryError("托管内层历史线没有可导出的内容")
        return path

    async def _create_bundle(self, path: Path, revs: Sequence[str]) -> bool:
        """建 bundle：没有可打包内容（git 拒绝空包）返回 False，其余失败抛错。"""
        proc = await start_git(["bundle", "create", str(path), *revs], git_dir=self.repo_dir)
        _stdout, stderr = await proc.communicate()
        if proc.returncode == 0:
            return True
        if b"empty bundle" in stderr:
            return False
        raise WorkspaceRepositoryError(f"git bundle create 失败：{_tail(stderr)}")

    async def _bundle_heads(self, path: Path) -> set[str]:
        """bundle 里列出的引用名。"""
        out = await self._outer(["bundle", "list-heads", str(path)])
        return {
            line.split(" ", 1)[1]
            for line in out.decode("utf-8", "replace").splitlines()
            if " " in line
        }
