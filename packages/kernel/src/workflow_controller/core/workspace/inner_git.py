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

"""内层 git 的数据形态与合并规则。

内层 git 是工作区自己的仓。开启 ``traceback.workspace.inner_git: checkpointed``
后，它的状态随检查点进入外层私有仓：HEAD、全部引用、暂存区、reflog、config、
hooks 与 info 落成一个内层快照提交，托管内层历史线随集成前进、随回退回退。
本模块只承载快照 manifest 的编解码、引用三方合并、保跟踪集规则、内层引用命名
与内层 config 的规范化——纯数据与规则，不起 git 子进程；git 操作全部住
``repository.py`` 与 ``integration.py``。
"""

from __future__ import annotations

__all__ = [
    "CONFLICT_FILES",
    "CONFLICT_INNER_HISTORY",
    "CONFLICT_INNER_INDEX",
    "CONFLICT_INNER_NESTED",
    "CONFLICT_INNER_REFS",
    "INDEX_FLAG_ASSUME_UNCHANGED",
    "INDEX_FLAG_INTENT_TO_ADD",
    "INDEX_FLAG_SKIP_WORKTREE",
    "INNER_BACKUP_PREFIX",
    "INNER_BASELINE_REF",
    "INNER_GIT_MANIFEST_VERSION",
    "INNER_LINE_REF",
    "INNER_POINT_PREFIX",
    "INNER_ROOT_HEAD_REF",
    "INNER_ROOT_REF_PREFIX",
    "INNER_SCOPE_PREFIX",
    "INNER_SNAPSHOT_PREFIX",
    "INTEGRATED_REF_PREFIXES",
    "PUBLISH_FAILED",
    "PUBLISH_OP_KIND",
    "PUBLISH_PENDING",
    "PUBLISH_PUBLISHED",
    "PUBLISH_SKIPPED",
    "WORKSPACE_BACKUP_PREFIX",
    "ConflictKind",
    "IndexEntry",
    "InnerGitBackup",
    "InnerGitConflictError",
    "InnerGitMode",
    "InnerGitPublishOutcome",
    "InnerGitState",
    "InnerHead",
    "InnerRef",
    "InnerRefsMerge",
    "backup_ref_suffix",
    "canonical_inner_config",
    "decode_manifest",
    "encode_manifest",
    "index_fingerprint",
    "inner_backup_ref",
    "inner_point_ref",
    "inner_scope_ref",
    "inner_snapshot_ref",
    "is_integrated_ref",
    "merge_inner_refs",
    "parse_for_each_ref",
    "parse_index_stage",
    "root_ref_name",
    "tracked_removals",
    "workspace_backup_ref",
]

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

# 内层快照 manifest 的格式版本
INNER_GIT_MANIFEST_VERSION = 1

# 外层私有仓里内层 git 的引用命名空间
INNER_BASELINE_REF = "refs/inner-git/baseline"
INNER_LINE_REF = "refs/inner-git/line/head"
INNER_POINT_PREFIX = "refs/inner-git/line/points/"
INNER_ROOT_HEAD_REF = "refs/inner-git/root/HEAD"
INNER_ROOT_REF_PREFIX = "refs/inner-git/root/refs/"
INNER_SNAPSHOT_PREFIX = "refs/inner-git/snapshots/"
INNER_SCOPE_PREFIX = "refs/inner-git/scopes/"
INNER_BACKUP_PREFIX = "refs/inner-git/backups/"
WORKSPACE_BACKUP_PREFIX = "refs/backups/workspace/"

# 跨作用域集成参与三方合并的引用；stash / remotes / notes 只随检查点与回滚保留
INTEGRATED_REF_PREFIXES = ("refs/heads/", "refs/tags/")

# 运行结束发布在操作日志里的操作种类（恢复核对按它分流：它的核对对象是用户仓，不参与树恢复的三态核对）
PUBLISH_OP_KIND = "publish_inner_git"

# index 条目的标志位（ls-files --debug 的 flags 字段）
INDEX_FLAG_ASSUME_UNCHANGED = 0x8000
INDEX_FLAG_INTENT_TO_ADD = 1 << 29
INDEX_FLAG_SKIP_WORKTREE = 1 << 30

# 发布状态
PUBLISH_PUBLISHED = "published"
PUBLISH_PENDING = "pending"
PUBLISH_FAILED = "failed"
PUBLISH_SKIPPED = "skipped"

CONFLICT_FILES = "files"
CONFLICT_INNER_HISTORY = "inner_git_history"
CONFLICT_INNER_REFS = "inner_git_refs"
CONFLICT_INNER_INDEX = "inner_git_index"
CONFLICT_INNER_NESTED = "inner_git_nested"


class InnerGitMode(StrEnum):
    """内层 git 托管档位：关闭时节点是外层 worktree，开启后带真实内层仓。"""

    OFF = "off"
    CHECKPOINTED = "checkpointed"


class ConflictKind(StrEnum):
    """集成冲突种类：文件冲突，或四类内层 git 冲突。"""

    FILES = CONFLICT_FILES
    INNER_HISTORY = CONFLICT_INNER_HISTORY
    INNER_REFS = CONFLICT_INNER_REFS
    INNER_INDEX = CONFLICT_INNER_INDEX
    INNER_NESTED = CONFLICT_INNER_NESTED


@dataclass(frozen=True)
class InnerGitPublishOutcome:
    """一次运行结束发布（或显式发布）的结论面。"""

    status: str  # published / pending / failed / skipped
    target_head: str | None
    reason: str
    conflict_refs: tuple[str, ...] = ()
    published_at: str | None = None


class InnerGitConflictError(Exception):
    """内层 git 集成冲突：零改动拒绝，conflict_refs 点名冲突引用或路径。"""

    def __init__(self, kind: ConflictKind, detail: str, refs: Sequence[str] = ()) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail
        self.conflict_refs = tuple(refs)


@dataclass(frozen=True)
class InnerGitBackup:
    """回滚前的作用域备份引用：内层状态与外层文件状态各一个，被撤销的提交可据此找回。"""

    scope_id: str
    scope_epoch: int  # 废弃后的代次（备份引用名按它确定）
    backup_ref: str
    workspace_backup_ref: str


@dataclass(frozen=True)
class InnerRef:
    """内层仓的一个引用：对象、注释标签 peeled 对象与符号目标。"""

    name: str
    object: str
    peeled: str | None = None
    symref: str | None = None

    @property
    def is_annotated(self) -> bool:
        """注释标签：指向标签对象而非直接指向提交。"""
        return self.peeled is not None

    @property
    def commit(self) -> str:
        """引用解析到的提交（或被直接引用的非提交对象）。"""
        return self.peeled or self.object


@dataclass(frozen=True)
class InnerHead:
    """内层仓的 HEAD：符号目标为空即分离，提交为空即未生。"""

    symref: str | None
    commit: str | None

    @property
    def unborn(self) -> bool:
        """HEAD 没有指向任何提交。"""
        return self.commit is None


@dataclass(frozen=True)
class InnerGitState:
    """内层仓在某一时刻的完整逻辑状态（manifest 的内存形态）。"""

    head: InnerHead
    refs: tuple[InnerRef, ...]
    index_tree: str | None = None
    unmerged: bool = False

    @property
    def commits(self) -> tuple[str, ...]:
        """HEAD 与全部引用解析到的提交（去重，按 manifest 的引用序）。"""
        seen: dict[str, None] = {}
        if self.head.commit is not None:
            seen[self.head.commit] = None
        for ref in self.refs:
            seen.setdefault(ref.commit, None)
        return tuple(seen)

    def ref_map(self) -> dict[str, InnerRef]:
        """引用名 → 引用。"""
        return {ref.name: ref for ref in self.refs}


@dataclass(frozen=True)
class IndexEntry:
    """暂存区的一个条目。"""

    mode: str
    sha: str
    stage: int
    path: str


@dataclass(frozen=True)
class InnerRefsMerge:
    """引用三方合并的结果：待更新与待删除的引用，以及待核验祖先关系的 fast-forward 候选。"""

    updates: tuple[InnerRef, ...] = ()
    deletions: tuple[str, ...] = ()
    ff_checks: tuple[tuple[str, str, str], ...] = ()

    @property
    def empty(self) -> bool:
        """没有任何引用需要变化。"""
        return not self.updates and not self.deletions


def is_integrated_ref(name: str) -> bool:
    """引用是否参与跨作用域集成（分支与标签）。"""
    return name.startswith(INTEGRATED_REF_PREFIXES)


def inner_point_ref(outer_head: str) -> str:
    """外层集成线头 → 该时刻根内层状态的线点快照引用。"""
    return f"{INNER_POINT_PREFIX}{outer_head}"


def root_ref_name(name: str) -> str:
    """内层根仓的引用在外层私有仓里的镜像名（按原始 ref 名）。"""
    return f"{INNER_ROOT_REF_PREFIX}{name}"


def inner_scope_ref(scope_key: str, epoch: int, tail: str) -> str:
    """作用域的内层镜像引用：base / head / merge，scope_key 须为已转义的作用域键。"""
    return f"{INNER_SCOPE_PREFIX}{scope_key}/{epoch}/{tail}"


def inner_snapshot_ref(snapshot: str) -> str:
    """内层快照提交的引用名（快照提交号即引用名，同内容不重复、异内容不覆盖）。"""
    return f"{INNER_SNAPSHOT_PREFIX}{snapshot}"


def backup_ref_suffix(scope_key: str, epoch: int, op_id: str | None) -> str:
    """备份引用的确定性后缀：同一作用域、同一代次、同一操作号重放得到同一引用。"""
    digest = hashlib.sha256(f"{scope_key}\0{epoch}\0{op_id or ''}".encode()).hexdigest()[:16]
    return f"{scope_key}-e{epoch}-{digest}"


def inner_backup_ref(scope_key: str, epoch: int, op_id: str | None) -> str:
    """回滚前的内层备份引用（指向内层快照提交）。"""
    return f"{INNER_BACKUP_PREFIX}{backup_ref_suffix(scope_key, epoch, op_id)}"


def workspace_backup_ref(scope_key: str, epoch: int, op_id: str | None) -> str:
    """回滚前的外层文件状态备份引用（指向作用域文件状态提交）。"""
    return f"{WORKSPACE_BACKUP_PREFIX}{backup_ref_suffix(scope_key, epoch, op_id)}"


def parse_for_each_ref(output: str) -> tuple[InnerRef, ...]:
    """解析 for-each-ref 的 NUL 分隔输出：引用名、对象、类型、peeled、符号目标。"""
    refs: list[InnerRef] = []
    for record in output.split("\n"):
        if not record:
            continue
        name, obj, _kind, peeled, symref = record.split("\x00")[:5]
        refs.append(
            InnerRef(
                name=name,
                object=obj,
                peeled=peeled or None,
                symref=symref or None,
            )
        )
    return tuple(refs)


def encode_manifest(state: InnerGitState) -> str:
    """内层状态 → manifest.json 文本。"""
    return json.dumps(
        {
            "version": INNER_GIT_MANIFEST_VERSION,
            "head": {"symref": state.head.symref, "commit": state.head.commit},
            "refs": [
                {
                    "name": ref.name,
                    "object": ref.object,
                    "peeled": ref.peeled,
                    "symref": ref.symref,
                }
                for ref in state.refs
            ],
            "index": {"tree": state.index_tree, "unmerged": state.unmerged},
        },
        ensure_ascii=False,
        sort_keys=True,
        indent=1,
    )


def decode_manifest(text: str) -> InnerGitState:
    """manifest.json 文本 → 内层状态；版本不支持即拒绝。"""
    payload = json.loads(text)
    if payload.get("version") != INNER_GIT_MANIFEST_VERSION:
        raise ValueError(f"不支持的内层快照 manifest 版本：{payload.get('version')!r}")
    head = payload["head"]
    index = payload["index"]
    return InnerGitState(
        head=InnerHead(symref=head["symref"], commit=head["commit"]),
        refs=tuple(
            InnerRef(
                name=item["name"],
                object=item["object"],
                peeled=item.get("peeled"),
                symref=item.get("symref"),
            )
            for item in payload["refs"]
        ),
        index_tree=index.get("tree"),
        unmerged=bool(index.get("unmerged")),
    )


# ls-files --stage --debug -z：条目后跟若干行调试信息，flags 在 size 行尾
_INDEX_ENTRY = re.compile(
    r"(\d{6}) ([0-9a-f]+) (\d)\t([^\x00]*)\x00(?:(?!  size:)[^\n]*\n)*  size:[^\n]*?flags: ([0-9a-f]+)\n"
)


def parse_index_stage(output: str) -> tuple[tuple[IndexEntry, ...], tuple[int, ...]]:
    """解析 ls-files --stage --debug -z 输出：暂存区条目与逐条目的 flags 字段。"""
    entries: list[IndexEntry] = []
    flags: list[int] = []
    for matched in _INDEX_ENTRY.finditer(output):
        mode, sha, stage, path, flag_text = matched.groups()
        entries.append(IndexEntry(mode=mode, sha=sha, stage=int(stage), path=path))
        flags.append(int(flag_text, 16) if flag_text else 0)
    return tuple(entries), tuple(flags)


def index_fingerprint(output: str) -> tuple[object, ...]:
    """暂存区的语义指纹：stage 条目与 assume-unchanged / skip-worktree / intent-to-add 标志。

    不含 stat 缓存——用户在运行期间执行 ``git status`` 只刷新 stat，不算漂移。
    """
    entries, flags = parse_index_stage(output)
    marked = tuple(
        (
            entry.path,
            bool(flag & INDEX_FLAG_ASSUME_UNCHANGED),
            bool(flag & INDEX_FLAG_SKIP_WORKTREE),
            bool(flag & INDEX_FLAG_INTENT_TO_ADD),
        )
        for entry, flag in zip(entries, flags, strict=True)
        if flag
        & (INDEX_FLAG_ASSUME_UNCHANGED | INDEX_FLAG_SKIP_WORKTREE | INDEX_FLAG_INTENT_TO_ADD)
    )
    return (
        tuple((entry.mode, entry.sha, entry.stage, entry.path) for entry in entries),
        marked,
    )


def tracked_removals(line_not_head: Collection[str], tracked: Collection[str]) -> frozenset[str]:
    """保跟踪集规则里要从外层集成树里撤下的路径。

    ``line_not_head`` 是外层集成树有、内层线头树没有的路径（用户未跟踪 / 被忽略的
    文件与写者本次新增的文件都在其中）；其中不在跟踪全集 ``tracked`` 里的不进内层
    集成树——未跟踪的保持未跟踪，节点新建且未被忽略的才随集成提交进内层历史。
    """
    return frozenset(line_not_head) - frozenset(tracked)


def _same(left: InnerRef, right: InnerRef) -> bool:
    return left.object == right.object and left.peeled == right.peeled


def merge_inner_refs(
    base: Mapping[str, InnerRef], root: Mapping[str, InnerRef], writer: Mapping[str, InnerRef]
) -> InnerRefsMerge:
    """分支与标签的三方合并：base 为写者建区时的引用，root 为当前根引用，writer 为写者终态引用。

    只放行写者未改、已被包含、新增、删除未变引用与 fast-forward；同名 branch 分叉、
    tag 被移动、两侧对象类型不一致都判冲突，不采用最后集成者覆盖。fast-forward 的
    祖先关系需要 git 判定，以 ``ff_checks`` 交回调用方核验。
    """
    updates: dict[str, InnerRef] = {}
    deletions: list[str] = []
    ff_checks: list[tuple[str, str, str]] = []
    conflicts: list[str] = []
    for name in sorted(set(base) | set(root) | set(writer)):
        if not is_integrated_ref(name):
            continue
        ref_base, ref_root, ref_writer = base.get(name), root.get(name), writer.get(name)
        if ref_writer is not None and ref_root is not None and _same(ref_writer, ref_root):
            continue
        if ref_writer is not None and ref_base is not None and _same(ref_writer, ref_base):
            continue
        if ref_base is None and ref_root is None:
            if ref_writer is not None:
                updates[name] = ref_writer
            continue
        if ref_writer is None:
            if ref_root is not None and ref_base is not None and _same(ref_root, ref_base):
                deletions.append(name)
            else:
                conflicts.append(name)
            continue
        if ref_root is None or ref_base is None:
            conflicts.append(name)
            continue
        if (
            ref_writer.is_annotated != ref_base.is_annotated
            or ref_root.is_annotated != ref_base.is_annotated
        ):
            conflicts.append(name)
            continue
        if name.startswith("refs/heads/") and not ref_writer.is_annotated:
            ff_checks.append((name, ref_root.object, ref_writer.object))
        else:
            conflicts.append(name)
    if conflicts:
        raise InnerGitConflictError(
            ConflictKind.INNER_REFS, "内层 git 引用分叉，非 fast-forward", conflicts
        )
    return InnerRefsMerge(
        updates=tuple(updates[name] for name in sorted(updates)),
        deletions=tuple(sorted(deletions)),
        ff_checks=tuple(ff_checks),
    )


# 带凭据的 URL：协议头之后、主机之前夹着 user:pass@ 形态的 userinfo
_CREDENTIAL_URL = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*://)[^/@]+@(.*)$", re.DOTALL)
# 节点内层仓固定关闭的能力：后台 gc 与快照捕获、工作区删除并发
_INNER_FIXED_CONFIG: tuple[tuple[str, str, str], ...] = (
    ("gc", "auto", "0"),
    ("gc", "autodetach", "false"),
    ("maintenance", "auto", "false"),
)
_INNER_DROPPED_KEYS = frozenset(
    {"core.bare", "core.worktree", *(f"{s}.{k}" for s, k, _v in _INNER_FIXED_CONFIG)}
)
_URL_VALUE_KEY = re.compile(r"^(remote\..+\.url|url\..+\.(insteadof|pushinsteadof))$")


def strip_url_credentials(value: str) -> str:
    """去掉 URL 形态值里的 user:pass@ 凭据；非 URL 原样返回。"""
    matched = _CREDENTIAL_URL.match(value)
    return f"{matched.group(1)}{matched.group(2)}" if matched else value


def _quote_config_value(value: str) -> str:
    """按 git config 语法转义值：首尾空白与特殊字符出现时加引号。"""
    if value != value.strip() or any(char in value for char in ('"', "\\", "#", ";", "\n", "\t")):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    return value


def canonical_inner_config(pairs: Sequence[tuple[str, str]]) -> str:
    """用户仓生效配置（git config --list --null --includes）→ 节点内层仓的 config 文本。

    剔除仓库位置键，剥除 URL 凭据，固定关闭后台 gc；include 已在列出时展开。
    """
    lines: list[str] = []
    section_header: str | None = None
    emitted: set[tuple[str, str]] = set()
    for key, raw_value in pairs:
        if key in _INNER_DROPPED_KEYS:
            continue
        value = strip_url_credentials(raw_value) if _URL_VALUE_KEY.match(key) else raw_value
        section, _, rest = key.partition(".")
        name = rest.rpartition(".")[2]
        subsection = rest[: -len(name) - 1] if "." in rest else None
        header = f'[{section} "{subsection}"]' if subsection is not None else f"[{section}]"
        if header != section_header:
            if lines:
                lines.append("")
            lines.append(header)
            section_header = header
        lines.append(f"\t{name} = {_quote_config_value(value)}")
        emitted.add((section, name))
    for section, name, value in _INNER_FIXED_CONFIG:
        if (section, name) in emitted:
            continue
        header = f"[{section}]"
        if header != section_header:
            if lines:
                lines.append("")
            lines.append(header)
            section_header = header
        lines.append(f"\t{name} = {value}")
    return "\n".join(lines) + "\n"
