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

"""B0 spike：精确恢复对照实验（手工导出/导入原型，不改产品代码）。

用 X0 的 mini-registry 工作流做载体，回答"一个暂停的 run 要带走什么、改写哪些路径，
才能在空实例上精确恢复并续跑"。``_export_state`` / ``_import_workspace`` / ``_import_ledger``
是 B2（导出）与 B3（恢复服务）手工步骤的原型，docstring 标明对应设计稿 §8.3 的步号；
B3 验收时逐条核对这些步骤都被产品代码覆盖。结论见 docs/specs/run-state-archive-restore.md。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from workflow_controller.core.workspace.integration import IntegrationCoordinator
from workflow_controller.core.workspace.manifest import WorkspaceManifest
from workflow_controller.core.workspace.repository import WorkspaceRepository

from . import test_mini_registry_baseline as x0
from .run_plane_helpers import GraphRunPlaneEnv, await_run_status

_TIMEOUT_S = 240.0
# §8.1 的记录切片：run 行、成员归属与成员列表、驱动最新快照、run 键事件、交接关系、作用域与检查点
_SLICE_SPEC = "runs run_sessions sessions run_driver_state run_events handoff_relations scopes scope_checkpoints"
_SLICE_TABLES = _SLICE_SPEC.split()
_JSON_COLUMNS = {
    "run_driver_state": ("blob", "projection"),
    "sessions": ("config_json",),
    "run_events": ("data",),
}
_LIVE_SCOPES = ("active", "awaiting_integration")
# 比对 dist/ 时排除含绝对路径或本机 Python 版本的文件（X0 README 列明的预期跨机差异）
_NON_PORTABLE_DIST = re.compile(r"(env\.json|op/build\.json|op/branches/.*\.json)$")
# (a) 实测清单：导出里指向 A 侧 work_dir / run 根 / 仓内 skills 的全部字段位置。设计稿 §8.4 八处
# 对应 runs.*（1）、blob$ 的四个顶层键（2）、blob$.state.nodes.*.workspace_path（3）、
# scopes.workspace_ref（5）、tree-config.root_dir（6）、status.*（7）；
# sessions.config_json.cwd（4）与 .workflow/<run_id>/user_prompt.md（8）不在记录切片的列里
_PATH_FIELD_SPEC = (
    "runs.work_dir runs.program_ref run_driver_state.blob$.yaml_path run_driver_state.blob$.work_dir"
    " run_driver_state.blob$.agents_dir_base run_driver_state.blob$.user_prompt_path"
    " run_driver_state.blob$.state.nodes.*.workspace_path scopes.workspace_ref"
    " tree-config.root_dir status.workflow status.work_dir status.user_prompt"
)
_PATH_FIELDS = frozenset(_PATH_FIELD_SPEC.split())
_WHO = ("workflow-controller-restore", "workflow-controller-restore@local")
_GIT_IDENTITY = {
    f"GIT_{role}_{key}": value
    for role in ("AUTHOR", "COMMITTER")
    for key, value in zip(("NAME", "EMAIL"), _WHO, strict=True)
}


@dataclass
class _Export:
    """一份手工导出：记录切片、归档文件目录、改写键源（A 侧路径事实）与体量。"""

    run_id: str
    tables: dict[str, list[dict[str, Any]]]
    files: Path
    workspace_json: dict[str, Any]  # tree-config.json / oplog.json / status.json 的解析值
    origins: dict[str, str]
    sizes: dict[str, int]


# ── 小工具 ──────────────────────────────────────────────────────


def _git(*args: str, cwd: Path | None = None, **env_vars: Path | None) -> str:
    """手工 git 调用（原型；产品代码里仓操作只经 repository.py / integration.py）。"""
    env = dict(os.environ, **_GIT_IDENTITY)
    env.update({k: str(v) for k, v in env_vars.items() if v is not None})
    proc = subprocess.run(
        ["git", "-c", "gc.auto=0", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
    )
    assert proc.returncode == 0, (
        f"git {' '.join(args)}：{proc.stderr.decode(errors='replace')[-500:]}"
    )
    return proc.stdout.decode("utf-8", "replace")


def _rows(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """只读连接读行（手工导出与核对用）。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _read_json(path: Path) -> Any:
    """读 JSON 文件。"""
    return json.loads(path.read_text(encoding="utf-8"))


def _remap(value: str, path_map: dict[str, str]) -> str:
    """按最长前缀改写一个路径字符串；不命中任何键则原样返回。"""
    for old in sorted(path_map, key=len, reverse=True):
        if value == old or value.startswith(old + "/"):
            return path_map[old] + value[len(old) :]
    return value


def _scan_paths(obj: Any, prefixes: tuple[str, ...], trail: str = "$") -> list[str]:
    """递归列出 JSON 里以 prefixes 开头的字符串位置——(a) 清单的证据。"""
    if isinstance(obj, dict):
        return [h for k, v in obj.items() for h in _scan_paths(v, prefixes, f"{trail}.{k}")]
    if isinstance(obj, list):
        return [h for i, v in enumerate(obj) for h in _scan_paths(v, prefixes, f"{trail}[{i}]")]
    return [trail] if isinstance(obj, str) and obj.startswith(prefixes) else []


def _hits(payloads: dict[str, Any], prefixes: tuple[str, ...]) -> set[str]:
    """{位置: JSON 或文本} 里指向 prefixes 的位置集合（节点 id 归一为 *）。"""
    found = {
        h for trail, payload in payloads.items() for h in _scan_paths(payload, prefixes, trail)
    }
    return {re.sub(r"(nodes|retired_instances)\.[^.\]]+", r"\1.*", hit) for hit in found}


def _row_payloads(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """一行展开成 {表.列[...]: 值}（JSON 列解析后展开，位置带 $ 后缀）。"""
    json_cols = _JSON_COLUMNS.get(table, ())
    return {
        f"{table}.{c}{'$' if c in json_cols else ''}": json.loads(v) if c in json_cols else v
        for c, v in row.items()
        if isinstance(v, str)
    }


def _env(path: Path) -> GraphRunPlaneEnv:
    """在给定目录装配 run 平面（空实例 = 新 RunStore、新 runs 根、新 work_dir）。"""
    path.mkdir(parents=True, exist_ok=True)
    return GraphRunPlaneEnv(path)


async def _root_clean(work_dir: Path, run_id: str) -> bool:
    """回滚受理面的"根检出干净"判据原样调用（manager._require_root_checkout_clean 用的谓词）。"""
    coordinator = IntegrationCoordinator(WorkspaceRepository(work_dir, tree_id=run_id))
    return await coordinator.root_status_clean(
        work_dir, WorkspaceManifest().git_line_commit_exclude_specs()
    )


def _comparable_dist(work_root: Path) -> dict[str, str]:
    """dist/ 可跨机比对的文件 sha256（排除 manifest.json 与含绝对路径 / Python 版本的文件）。"""
    dist = work_root / "dist"
    return {
        p.relative_to(dist).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(dist.rglob("*"))
        if p.is_file()
        and p.name != "manifest.json"
        and not _NON_PORTABLE_DIST.search(str(p.relative_to(dist)))
    }


async def _await_operation(env: GraphRunPlaneEnv, run_id: str, op_id: str) -> dict[str, Any]:
    """等回滚操作收尾（成功或失败都返回记录）。"""
    deadline = time.monotonic() + _TIMEOUT_S
    while True:
        record = env.driver_of(run_id).state.operation(op_id)
        if record is not None and record.get("phase") in ("succeeded", "failed"):
            return record
        assert time.monotonic() < deadline, f"操作 {op_id} 未收尾：{x0._node_status(env, run_id)}"
        await asyncio.sleep(0.02)


# ── 导出（B2 原型）──────────────────────────────────────────────


async def _paused_at_cp1_gate(env: GraphRunPlaneEnv) -> str:
    """跑到 write-design 通过、cp1-hold 等在闸门上时暂停，返回 run_id。"""
    run_id = await env.start_graph_run(yaml_path=x0.ENTRY, label="mini-registry")
    await x0._wait_until(
        lambda: env.node_info(run_id, "cp1-hold")["workspace_path"],
        f"cp1-hold 未起步：{x0._node_status(env, run_id)}",
    )
    await env.coord.pause_run(run_id)
    await await_run_status(env, run_id, {"paused"}, timeout_s=_TIMEOUT_S)
    assert env.node_info(run_id, "write-design")["status"] == "passed"
    return run_id


def _live_scopes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """活动 / 待集成的非根作用域行（有 worktree 的那类；根检出的未提交状态由集成线落账承接）。"""
    return [r for r in rows if r["scope_kind"] != "root" and r["state"] in _LIVE_SCOPES]


def _dir_bytes(path: Path) -> int:
    """目录下全部文件字节数（体量测量 (d)）。"""
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.exists() else 0


async def _export_state(env: GraphRunPlaneEnv, run_id: str, dest: Path) -> _Export:
    """§8.1 / §8.2 原型（B2 ``RunStateExporter``）。一致性 = quiescent：调用方先暂停。

    读 8 张表（成员列表 config_json 剥 env_overrides / hooks）；复制 run 根 program/、definition/
    （skills.json 在入口 skill 根时带 program_ref.parents[2]）、agents/（YAML agents_dir 相对
    agents_dir_base）、user_prompt.md、oplog.json、tree-config.json；活动作用域的未提交状态经临时
    索引落到 refs/archive/<作用域>/wip（不动作用域分支与索引）；``git bundle create --all``。
    """
    run = await env.store.get(run_id)
    assert run.status == "paused"
    db, root = env.store.db_path, f"{run_id}-root"
    m = "SELECT session_id FROM run_sessions WHERE run_id = ?"
    t = "SELECT scope_id FROM scopes WHERE root_scope_id = ? UNION SELECT ?"
    queries = {
        "runs": ("SELECT * FROM runs WHERE run_id = ?", (run_id,)),
        "run_sessions": ("SELECT * FROM run_sessions WHERE run_id = ?", (run_id,)),
        "sessions": (f"SELECT * FROM sessions WHERE id IN ({m})", (run_id,)),
        "run_driver_state": ("SELECT * FROM run_driver_state WHERE run_id = ?", (run_id,)),
        "run_events": ("SELECT * FROM run_events WHERE run_id = ? ORDER BY id", (run_id,)),
        "handoff_relations": (
            f"SELECT * FROM handoff_relations WHERE from_session_id IN ({m}) OR to_session_id IN ({m})",
            (run_id,) * 2,
        ),
        "scopes": ("SELECT * FROM scopes WHERE root_scope_id = ? ORDER BY seq", (root,)),
        "scope_checkpoints": (
            f"SELECT * FROM scope_checkpoints WHERE scope_id IN ({t}) OR parent_scope_id IN ({t})",
            (root,) * 4,
        ),
    }
    tables = {table: _rows(db, *query) for table, query in queries.items()}
    for row in tables["sessions"]:  # §8.8：凭据与 hook 设置不进归档
        config = json.loads(row["config_json"])
        for key in ("env_overrides", "hooks"):
            config.pop(key, None)
        row["config_json"] = json.dumps(config)
    work_dir = Path(run.work_dir).resolve()
    run_root, entry = env.coord.run_data_root(run_id), Path(run.program_ref)
    tree_dir = work_dir / ".workflow-controller" / "scopes" / run_id
    blob = json.loads(tables["run_driver_state"][0]["blob"])
    dest.mkdir(parents=True)
    shutil.copytree(run_root / "program", dest / "program")
    if (entry.parent.parent / "skills.json").is_file():  # cannbot 约定标记：带 $SKILLS 根
        shutil.copytree(entry.parents[2], dest / "definition")
    config = yaml.safe_load((run_root / "program" / entry.name).read_text(encoding="utf-8")) or {}
    agents_dir = Path(str(config.get("agents_dir", "../agents")))
    agents_src = (
        agents_dir if agents_dir.is_absolute() else Path(blob["agents_dir_base"]) / agents_dir
    )
    shutil.copytree(agents_src.resolve(), dest / "agents")
    shutil.copyfile(blob["user_prompt_path"], dest / "user_prompt.md")
    repo_dir = tree_dir / "repo.git"
    for row in _live_scopes(tables["scopes"]):  # WIP 进包
        workspace = Path(row["workspace_ref"].rpartition("|")[0])
        temp_index = repo_dir / f"index.wip-{uuid.uuid4().hex}"
        try:
            _git("add", "-A", "--force", cwd=workspace, GIT_INDEX_FILE=temp_index)
            wip_tree = _git("write-tree", cwd=workspace, GIT_INDEX_FILE=temp_index).strip()
        finally:
            temp_index.unlink(missing_ok=True)
        commit = _git(
            "commit-tree", wip_tree, "-p", "HEAD", "-m", f"wip {row['scope_id']}", cwd=workspace
        ).strip()
        _git("update-ref", f"refs/archive/{row['scope_id']}/wip", commit, GIT_DIR=repo_dir)
    (dest / "workspace").mkdir()
    bundle = dest / "workspace" / "repo.bundle"
    _git("bundle", "create", str(bundle), "--all", GIT_DIR=repo_dir)
    for name in ("oplog.json", "tree-config.json"):
        shutil.copyfile(tree_dir / name, dest / "workspace" / name)
    return _Export(
        run_id=run_id,
        tables=tables,
        files=dest,
        workspace_json={
            "tree-config": _read_json(tree_dir / "tree-config.json"),
            "oplog": _read_json(tree_dir / "oplog.json"),
            "status": _read_json(work_dir / ".workflow" / "status.json"),
        },
        origins={
            "work_dir": run.work_dir,
            "work_dir_resolved": str(work_dir),
            "run_root": str(run_root),
            "tree_dir": str(tree_dir),
            "program_ref": run.program_ref,
            "agents_dir_base": str(entry.parent),
            "user_prompt_path": blob["user_prompt_path"],
        },
        sizes={
            "repo.bundle": bundle.stat().st_size,
            "work_dir": _dir_bytes(work_dir),
            "scopes": _dir_bytes(tree_dir.parent),
        },
    )


def _export_hits(export: _Export) -> set[str]:
    """(a) 证据：导出里指向 A 侧路径的全部位置（记录切片的各列 + 三个工作区 JSON）。"""
    payloads: dict[str, Any] = {**export.workspace_json}
    for table, rows in export.tables.items():
        for row in rows:
            payloads.update(_row_payloads(table, row))
    return _hits(payloads, _a_side_prefixes(export))


def _a_side_prefixes(export: _Export) -> tuple[str, ...]:
    """A 侧三类路径前缀：工作目录、run 根、仓内 skills（program_ref 与 agents 都在其下）。"""
    return (export.origins["work_dir_resolved"], export.origins["run_root"], str(x0.SKILLS_DIR))


# ── 导入（B1 / B3 原型）────────────────────────────────────────


def _path_map(
    export: _Export, env: GraphRunPlaneEnv, new_run_id: str, work_dir: str
) -> dict[str, str]:
    """§8.4 改写表（旧 → 新）。有 definition/ 时 program_ref 指进去，$SKILLS 才落在包内；
    agents_dir_base 随 program_ref 的目录走（它是相对 agents_dir 的解析基准，不是 agents 目录）。"""
    run_root, o = env.coord.run_data_root(new_run_id), export.origins
    entry = Path(o["program_ref"])
    if (export.files / "definition").is_dir():
        program = (
            run_root / "definition" / entry.parents[1].name / entry.relative_to(entry.parents[1])
        )
    else:
        program = run_root / "program" / entry.name
    return {
        o["work_dir"]: work_dir,
        o["work_dir_resolved"]: work_dir,
        o["run_root"]: str(run_root),
        o["tree_dir"]: f"{work_dir}/.workflow-controller/scopes/{new_run_id}",
        o["program_ref"]: str(program),
        o["agents_dir_base"]: str(program.parent),
        o["user_prompt_path"]: f"{work_dir}/.workflow/{new_run_id}/user_prompt.md",
    }


def _rebase_blob(blob: dict[str, Any], path_map: dict[str, str]) -> dict[str, Any]:
    """§8.4 第 2、3 处原型（B3 ``rebase_snapshot`` 钩子）：改写驱动快照里的路径字段。"""
    rebased = dict(blob)
    for key in ("yaml_path", "work_dir", "agents_dir_base", "user_prompt_path"):
        if rebased.get(key):
            rebased[key] = _remap(rebased[key], path_map)
    variables = dict(rebased.get("variables") or {})
    for key in ("WORK_DIR", "USER_PROMPT"):  # 调用方传过才存在；本实验的快照里没有
        if variables.get(key):
            variables[key] = _remap(variables[key], path_map)
    rebased["variables"] = variables
    state = dict(rebased.get("state") or {})
    for group in ("nodes", "retired_instances"):
        instances = dict(state.get(group) or {})
        for info in instances.values():
            if isinstance(info, dict) and info.get("workspace_path"):
                info["workspace_path"] = _remap(info["workspace_path"], path_map)
        state[group] = instances
    rebased["state"] = state
    return rebased


def _import_workspace(
    env: GraphRunPlaneEnv, export: _Export, *, new_run_id: str, work_dir: Path, status_mode: str
) -> dict[str, str]:
    """§8.3 步 1–4 原型（B3 ``RunRestoreService``）。

    步 1：``git bundle verify``（须在仓内执行，故先建空私有仓；sha256 与 format_version 门留给 B3）。
    步 2：工作目录须不存在或为空。步 4：引用从 bundle 恢复；tree-config.json（root_dir 改写）与
    oplog.json 落树目录；根检出；program/、definition/、agents/ 到 run 根；新 user_prompt.md；
    status.json 按 status_mode 处理后提交到集成线（落账）；重建活动作用域 worktree 并应用 WIP。
    status_mode（第 (g) 项两种试法）：``rewrite`` = 三键改写为新值；``republish`` = 删除，留给
    graph 在 recover 时重新发布。
    """
    if work_dir.exists() and any(work_dir.iterdir()):
        raise RuntimeError(f"步 2：工作目录已存在且非空：{work_dir}")
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True)
    path_map = _path_map(export, env, new_run_id, str(work_dir))
    files = export.files
    bundle = files / "workspace" / "repo.bundle"
    repo_dir = work_dir / ".workflow-controller" / "scopes" / new_run_id / "repo.git"
    _git("init", "--quiet", "--bare", str(repo_dir))
    _git("bundle", "verify", str(bundle), GIT_DIR=repo_dir)
    # 私有仓配置同 repository._init_bare_repo
    _git("config", "core.hooksPath", "", GIT_DIR=repo_dir)
    _git("config", "core.autocrlf", "false", GIT_DIR=repo_dir)
    (repo_dir / "info").mkdir(exist_ok=True)
    (repo_dir / "info" / "attributes").write_text("* -text -filter\n", encoding="utf-8")
    _git("symbolic-ref", "HEAD", "refs/heads/integration/line", GIT_DIR=repo_dir)
    _git("fetch", "--quiet", str(bundle), "refs/*:refs/*", GIT_DIR=repo_dir)
    tree_config = {**export.workspace_json["tree-config"], "root_dir": str(work_dir)}
    (repo_dir.parent / "tree-config.json").write_text(
        json.dumps(tree_config, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    shutil.copyfile(files / "workspace" / "oplog.json", repo_dir.parent / "oplog.json")
    root_git = {"GIT_DIR": repo_dir, "GIT_WORK_TREE": work_dir}
    _git("read-tree", "-u", "--reset", "refs/heads/integration/line", **root_git)
    run_root = env.coord.run_data_root(new_run_id)
    for name in ("program", "definition", "agents"):
        if (files / name).is_dir():
            shutil.copytree(files / name, run_root / name)
    old_prompt = Path(export.origins["user_prompt_path"]).relative_to(
        Path(export.origins["work_dir_resolved"])
    )
    new_prompt = work_dir / ".workflow" / new_run_id / "user_prompt.md"
    new_prompt.parent.mkdir(parents=True)
    shutil.copyfile(files / "user_prompt.md", new_prompt)
    (work_dir / old_prompt).unlink()
    status = work_dir / ".workflow" / "status.json"
    if status_mode == "rewrite":
        values = {k: _remap(v, path_map) for k, v in _read_json(status).items()}
        status.write_text(json.dumps(values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        status.unlink()
    _git(
        "add",
        "-A",
        "--force",
        "--",
        ".",
        ":(exclude).git",
        ":(exclude).workflow-controller",
        **root_git,
    )
    _git(
        "commit",
        "--quiet",
        "--allow-empty",
        "--message",
        "restore: rebind workflow status",
        **root_git,
    )
    # 重建活动作用域 worktree 并应用 WIP（索引回到分支头，WIP 留作未提交改动）
    for row in _live_scopes(export.tables["scopes"]):
        path, _, branch = _remap(row["workspace_ref"], path_map).rpartition("|")
        workspace = Path(path)
        workspace.parent.mkdir(parents=True, exist_ok=True)
        _git("worktree", "add", "--quiet", str(workspace), branch, GIT_DIR=repo_dir)
        wip = f"refs/archive/{row['scope_id']}/wip"
        if _git("for-each-ref", "--format=%(objectname)", wip, GIT_DIR=repo_dir).strip():
            _git("read-tree", "-u", "--reset", wip, cwd=workspace)
            _git("reset", "--quiet", cwd=workspace)
    return path_map


def _import_ledger(
    db_path: Path, export: _Export, *, new_run_id: str, path_map: dict[str, str]
) -> None:
    """§8.3 步 5 原型（B1 ``import_ledger_slice``）：``BEGIN IMMEDIATE`` 单事务写 8 张表，改键。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        for table in _SLICE_TABLES:
            columns = [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]
            if table == "run_events":
                columns = [c for c in columns if c != "id"]  # 让新库自行编号
            for row in export.tables[table]:
                values = _rekey(table, dict(row), export.run_id, new_run_id, path_map)
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                    [values.get(c) for c in columns],
                )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _rekey(
    table: str, row: dict[str, Any], old_run_id: str, new_run_id: str, path_map: dict[str, str]
) -> dict[str, Any]:
    """单行改键：run_id、作用域根、§8.4 第 1、4、5 处的路径列、检查点行的树根与根作用域标识。

    checkpoint_id 的值不变（复合主键按树根限定，B1）；scope_checkpoints.root_scope_id 随树根换新。
    """
    old_root, new_root = f"{old_run_id}-root", f"{new_run_id}-root"
    row = dict(row)
    if "run_id" in row:
        row["run_id"] = new_run_id
    if table == "runs":
        row["program_ref"] = _remap(row["program_ref"], path_map)
        row["work_dir"] = _remap(row["work_dir"], path_map)
        labels = {**json.loads(row["labels"]), "parent_run_id": old_run_id, "origin": "restored"}
        row["labels"] = json.dumps(labels)
        row["status"] = "paused"  # status_override：非终态一律落暂停态
    elif table == "run_driver_state":
        row["blob"] = json.dumps(_rebase_blob(json.loads(row["blob"]), path_map))
    elif table == "sessions":
        config = json.loads(row["config_json"])
        if config.get("cwd"):
            config["cwd"] = _remap(config["cwd"], path_map)
        row["config_json"] = json.dumps(config)
    elif table == "scopes":
        row["root_scope_id"] = new_root
        # 根行 scope_id 与子行 parent_scope_id 都带 run 标识
        for key in ("scope_id", "parent_scope_id"):
            if row[key]:
                row[key] = row[key].replace(old_root, new_root)
        if row["workspace_ref"]:
            row["workspace_ref"] = _remap(row["workspace_ref"], path_map)
    elif table == "scope_checkpoints":
        row["root_scope_id"] = new_root
        for key in ("checkpoint_id", "scope_id", "parent_scope_id"):
            if row[key]:
                row[key] = row[key].replace(old_root, new_root)
    return row


async def _restore(
    env: GraphRunPlaneEnv, export: _Export, dest: Path, *, status_mode: str
) -> tuple[str, Path, dict[str, str]]:
    """§8.3 全五步的编排原型：铸新身份（步 3）→ 步 1–4 → 步 5 → ``recover_at_boot``（boot 恢复单路径）。"""
    new_run_id = uuid.uuid4().hex[:12]
    await env.store.list_runs()  # 空实例的 boot 装配：先建 schema
    path_map = _import_workspace(
        env, export, new_run_id=new_run_id, work_dir=dest, status_mode=status_mode
    )
    _import_ledger(env.store.db_path, export, new_run_id=new_run_id, path_map=path_map)
    await env.recover()
    assert (await env.store.get(new_run_id)).status == "paused"
    return new_run_id, dest.resolve(), path_map


# ── 断言辅助 ───────────────────────────────────────────────────


def _node_facts(nodes: dict[str, Any]) -> dict[str, tuple]:
    """节点态可比切片（状态、代次、尝试数、作用域标识）。恢复语义：GraphState 构造时把快照里的
    running 落成 stopped 断点（与原地 boot 恢复相同），比较前归一。"""
    return {
        n: (
            "stopped" if i["status"] == "running" else i["status"],
            i["gen"],
            i["attempts"],
            i["workspace_scope_id"],
        )
        for n, i in nodes.items()
    }


def _restored_hits(env: GraphRunPlaneEnv, run_id: str, export: _Export) -> set[str]:
    """恢复后记录与工作区文件里仍指向 A 侧路径的位置（run 事件是历史数据，不在内）。"""
    db, root = env.store.db_path, f"{run_id}-root"
    payloads: dict[str, Any] = {}
    for table, where, params in (
        ("runs", "run_id = ?", (run_id,)),
        ("run_driver_state", "run_id = ?", (run_id,)),
        ("scopes", "root_scope_id = ?", (root,)),
        ("scope_checkpoints", "parent_scope_id = ? OR scope_id = ?", (root, root)),
    ):
        for row in _rows(db, f"SELECT * FROM {table} WHERE {where}", params):
            payloads.update(_row_payloads(table, row))
    work_dir = Path(
        _rows(db, "SELECT work_dir FROM runs WHERE run_id = ?", (run_id,))[0]["work_dir"]
    )
    for rel in (".workflow/status.json", f".workflow-controller/scopes/{run_id}/tree-config.json"):
        payloads[rel] = _read_json(work_dir / rel)
    return _hits(payloads, _a_side_prefixes(export))


async def _probe_rollback(env: GraphRunPlaneEnv, run_id: str) -> dict[str, Any]:
    """对已集成的 write-design 请求回滚并等收尾（根检出干净才会走到集成线回退）。"""
    epoch = env.node_info(run_id, "write-design")["workspace_scope_epoch"]
    await env.coord.request_driver_op(
        run_id,
        "rollback_nodes",
        {
            "client_op_id": "probe-root-clean",
            "targets": [{"node_id": "write-design", "expected_epoch": epoch}],
            "expected_root_epoch": await x0._root_epoch(env, run_id),
        },
    )
    return await _await_operation(env, run_id, "probe-root-clean")


def _edit_branch_count(work_root: Path, count: int) -> None:
    """评审者改设计：两份设计文件一起改（CP1 / CP3 校验器要求它们自洽）。"""
    design_path = work_root / "design" / "design.json"
    design = _read_json(design_path)
    design["branch_count"] = count
    design_path.write_text(json.dumps(design, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    doc_path = work_root / "design" / "DESIGN.md"
    doc_path.write_text(
        doc_path.read_text(encoding="utf-8").replace("branch_count = 3", f"branch_count = {count}"),
        encoding="utf-8",
    )


async def _assert_skills_relocated(env: GraphRunPlaneEnv, run_id: str, work_root: Path) -> None:
    """(f)：续跑后 $SKILLS 落在 <run 根>/definition，历史产物 env.json 仍是 A 侧路径。"""
    definition = str(env.coord.run_data_root(run_id) / "definition")
    assert _read_json(work_root / "op" / "build.json")["skills_root"].startswith(definition)
    assert _read_json(work_root / "env.json")["skills_root"] == str(x0.SKILLS_DIR.resolve())


async def _await_completed(env: GraphRunPlaneEnv, run_id: str) -> None:
    """等 run 完成并核对全部节点 passed。"""
    run = await await_run_status(env, run_id, {"completed", "failed"}, timeout_s=_TIMEOUT_S)
    assert run.status == "completed", x0._node_status(env, run_id)


# ── 实验 ───────────────────────────────────────────────────────


async def test_restore_resume_completes(tmp_path: Path) -> None:
    """删 → 空实例恢复 → 续跑完成：(a) 路径清单、(b) 成员列表与实例状态、(d) 体量、(e) 记录残留、
    (f) $SKILLS、(g) status.json 两种处理。"""
    a = _env(tmp_path / "a")
    export = await _export_state(a, await _paused_at_cp1_gate(a), tmp_path / "state")

    # (a) 设计稿 §8.4 八处：驱动快照里每个节点的作用域工作区路径（第 3 处）也要改写
    hits = _export_hits(export)
    assert hits == _PATH_FIELDS, "\n".join(sorted(hits ^ _PATH_FIELDS))
    # (d) 体量
    sizes = export.sizes
    print(
        f"\n[B0 (d)] repo.bundle={sizes['repo.bundle']} work_dir={sizes['work_dir']} scopes={sizes['scopes']}"
    )
    assert sizes["repo.bundle"] < sizes["work_dir"]

    await a.coord.delete_run(export.run_id)
    # (e) delete_run 连删 scopes / scope_checkpoints（B1 补齐；导出须先于删除取齐两表）
    residual = _rows(
        a.store.db_path,
        "SELECT (SELECT COUNT(*) FROM scopes WHERE root_scope_id = ?) AS scopes,"
        " (SELECT COUNT(*) FROM scope_checkpoints WHERE root_scope_id = ?) AS checkpoints",
        (f"{export.run_id}-root",) * 2,
    )[0]
    assert residual == {"scopes": 0, "checkpoints": 0}

    # (g)(i) 三键改写：恢复后根检出干净
    b = _env(tmp_path / "b")
    new_id, work_root, path_map = await _restore(
        b, export, tmp_path / "b" / "wd", status_mode="rewrite"
    )
    assert await _root_clean(work_root, new_id)
    # (a) 八处全部落在新路径，记录与工作区文件里没有 A 侧路径
    run, driver = await b.store.get(new_id), b.driver_of(new_id)
    run_root = b.coord.run_data_root(new_id)
    snapshot = await b.coord.load_driver_snapshot(new_id)
    exported_state = json.loads(export.tables["run_driver_state"][0]["blob"])["state"]
    cp1_scope = Path(exported_state["nodes"]["cp1-hold"]["workspace_path"]).name
    assert (run.status, run.labels["parent_run_id"], run.labels["origin"]) == (
        "paused",
        export.run_id,
        "restored",
    )
    assert (run.work_dir, run.program_ref) == (
        str(work_root),
        f"{run_root}/definition/mini-registry-invoke/workflows/{x0.ENTRY.name}",
    )
    assert {k: snapshot[k] for k in ("work_dir", "agents_dir_base", "user_prompt_path")} == {
        k: path_map[export.origins[k]] for k in ("work_dir", "agents_dir_base", "user_prompt_path")
    }
    # agents_dir_base 是相对 agents_dir 的解析基准：随 program_ref 的目录走，agents 才解析到 <run 根>/agents
    assert (driver.agents_dir, driver.yaml_path) == (
        run_root / "agents",
        run_root / "program" / x0.ENTRY.name,
    )
    assert (
        snapshot["state"]["nodes"]["cp1-hold"]["workspace_path"]
        == f"{work_root}/.workflow-controller/scopes/{new_id}/workspaces/{cp1_scope}"
    )
    scopes = await b.coord.list_run_scopes(new_id)
    assert [s["scope_id"] for s in scopes] == [
        r["scope_id"].replace(export.run_id, new_id) for r in export.tables["scopes"]
    ]
    assert all(s["parent_scope_id"] in (None, f"{new_id}-root") for s in scopes)
    assert all(s["workspace_ref"].startswith(str(work_root)) for s in scopes if s["workspace_ref"])
    checkpoints = await b.coord.list_run_checkpoints(new_id)
    assert [c["checkpoint_id"] for c in checkpoints] == [
        r["checkpoint_id"].replace(export.run_id, new_id)
        for r in export.tables["scope_checkpoints"]
    ]
    assert _restored_hits(b, new_id, export) == set()

    # (b) recover() 接受导入的成员列表与子图实例状态。恢复语义：GraphState 构造时把快照里的
    # running 落成 stopped 断点（与原地 boot 恢复相同），其余字段逐一相同
    live = driver.state.snapshot()
    assert (live["gen_high_water"], live["retired_instances"]) == (
        exported_state["gen_high_water"],
        exported_state["retired_instances"],
    )
    assert _node_facts(live["nodes"]) == _node_facts(exported_state["nodes"])
    assert await b.coord.list_run_sessions(new_id) == []  # 纯 bash 工作流无成员

    # (e) 同一实例二次导入不再撞主键（B1：scope_checkpoints 复合主键按树根限定）：纯 bash 工作流
    # 无成员会话，第二个新 run_id 导入成功，两棵树各持全部检查点行、checkpoint_id 的值不变
    other = uuid.uuid4().hex[:12]
    _import_ledger(b.store.db_path, export, new_run_id=other, path_map=path_map)
    assert _rows(b.store.db_path, "SELECT COUNT(*) AS n FROM runs")[0]["n"] == 2
    expected_ids = [
        r["checkpoint_id"].replace(export.run_id, new_id)
        for r in export.tables["scope_checkpoints"]
    ]
    assert [c["checkpoint_id"] for c in await b.coord.list_run_checkpoints(new_id)] == expected_ids
    assert [c["checkpoint_id"] for c in await b.coord.list_run_checkpoints(other)] == [
        r["checkpoint_id"].replace(export.run_id, other) for r in export.tables["scope_checkpoints"]
    ]

    # 放行 CP1 → 续跑完成；(f) $SKILLS 落在 <run 根>/definition
    x0._release_cp2(work_root)
    await b.coord.resume_run(new_id)
    await _await_completed(b, new_id)
    assert all(
        b.node_info(new_id, n)["status"] == "passed" for n in (*x0.MAIN_NODES, *x0._branch_nodes(3))
    )
    await _assert_skills_relocated(b, new_id, work_root)

    # (g)(ii) 删除后由 graph 重新发布：值正确，但根检出不干净，回滚被拒
    c = _env(tmp_path / "c")
    republished, republished_root, _ = await _restore(
        c, export, tmp_path / "c" / "wd", status_mode="republish"
    )
    status = _read_json(republished_root / ".workflow" / "status.json")
    assert (status["workflow"], await _root_clean(republished_root, republished)) == (
        (await c.store.get(republished)).program_ref,
        False,
    )
    probe = await _probe_rollback(c, republished)
    assert (probe["phase"], "未提交变化" in probe["error"]) == ("failed", True), probe


async def test_restore_rollback_matches_baseline(tmp_path: Path) -> None:
    """(c) 同一份导出再恢复一次 → 续跑至 gen-branches → 暂停 → 回滚 → 改设计 → 续跑，dist/ 与
    X0 自测的原地回滚逐文件一致；(g)(i) 下回滚不被拒；(b) 回滚后的暂停态再导出、再恢复也能续跑。"""
    baseline_root = tmp_path / "baseline"
    await x0.test_in_place_rollback_rebuilds_branches_with_edited_design(
        baseline_root
    )  # X0 自测第 2 条
    baseline = _comparable_dist(baseline_root / "wd")
    assert len(baseline) == 9  # 13 个交付文件减去含绝对路径 / Python 版本的 4 个

    a = _env(tmp_path / "a")
    export = await _export_state(a, await _paused_at_cp1_gate(a), tmp_path / "state")
    await a.coord.delete_run(export.run_id)
    b = _env(tmp_path / "b")
    run_id, work_root, _ = await _restore(b, export, tmp_path / "b" / "wd", status_mode="rewrite")
    x0._release_cp2(work_root)
    await b.coord.resume_run(run_id)

    def gen_passed() -> bool:
        return b.node_info(run_id, "gen-branches")["status"] == "passed"

    await x0._wait_until(
        lambda: gen_passed() or x0._terminated(b, run_id),
        f"gen-branches 未通过：{(await b.store.get(run_id)).status}：{x0._node_status(b, run_id)}",
    )
    assert gen_passed(), x0._node_status(b, run_id)
    await b.coord.pause_run(run_id)
    await await_run_status(b, run_id, {"paused"}, timeout_s=_TIMEOUT_S)
    assert await _root_clean(work_root, run_id)  # (g)(i)：根检出干净，回滚不被拒

    root_epoch = await x0._root_epoch(b, run_id)
    receipt = await x0._rollback_to_cp1_gate(b, run_id, root_epoch)
    assert (receipt["phase"], receipt["new_gen"], receipt["new_root_epoch"]) == (
        "succeeded",
        1,
        root_epoch + 1,
    ), receipt
    assert set(receipt["discarded"]["gen-branches"]) == set(x0._branch_nodes(3))

    # (b) 回滚后的暂停态再导出一次：导入的 gen_high_water / retired_instances 被接受，
    # 空实例上改设计、放行、续跑，产物与基线相同
    after = await _export_state(b, run_id, tmp_path / "state-after-rollback")
    c = _env(tmp_path / "c")
    rid2, root2, _ = await _restore(c, after, tmp_path / "c" / "wd", status_mode="rewrite")
    live2 = c.driver_of(rid2).state.snapshot()
    assert (
        live2["gen_high_water"],
        {"cp1-hold#0", "gen-branches#0"} <= set(live2["retired_instances"]),
    ) == (1, True)
    _edit_branch_count(root2, 2)
    x0._release_cp2(root2)
    await c.coord.resume_run(rid2)
    await _await_completed(c, rid2)
    assert _comparable_dist(root2) == baseline

    _edit_branch_count(work_root, 2)
    await b.coord.resume_run(run_id)
    await _await_completed(b, run_id)

    assert _comparable_dist(work_root) == baseline
    live = b.driver_of(run_id).state.snapshot()
    assert {"cp1-hold#0", "gen-branches#0"} <= set(live["retired_instances"])
    assert "gen-branches:build-branch-b2" not in live["nodes"]
    assert all(b.node_info(run_id, n)["gen"] == 1 for n in x0.ROLLBACK_TARGETS)
    await _assert_skills_relocated(b, run_id, work_root)
