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

"""内层 git 托管的 run 平面全链路：graph 引擎发工作区动作、协调器真实执行，
bash 节点在自己的工作区里真实执行 git。

覆盖：节点提交下游可见、运行结束发布到用户仓、未合并回滚撤销内层提交并留备份、
已合并回滚双线回退且保留者的原提交不变。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .run_plane_helpers import GraphRunPlaneEnv, await_operation_succeeded, await_run_status

if TYPE_CHECKING:
    from collections.abc import Callable

_MANIFEST = ".workflow-controller-inner-git/manifest.json"
_INNER_LINE = "refs/inner-git/line/head"


def _git(cwd: Path, *args: str) -> str:
    """测试侧 git 调用：失败即断言。"""
    proc = subprocess.run(
        ["git", "-c", "gc.auto=0", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _make_user_repo(work_root: Path) -> None:
    """用户现场：带历史的仓；提交身份写在本地配置里，随内层 config 进入节点仓。"""
    work_root.mkdir(parents=True)
    _git(work_root, "init", "-q", "-b", "main")
    (work_root / "README.md").write_text("demo\n", encoding="utf-8")
    _git(work_root, "add", "README.md")
    _git(
        work_root,
        "-c",
        "user.name=demo",
        "-c",
        "user.email=demo@local",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "user: init",
    )
    for key, value in (
        ("user.name", "node-agent"),
        ("user.email", "node-agent@local"),
        ("commit.gpgsign", "false"),
    ):
        _git(work_root, "config", key, value)


def _workflow(tmp: Path, name: str, nodes: list[dict], **workspace: Any) -> Path:
    """开启内层 git 托管的工作流。"""
    path = tmp / f"wf-{name}.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "workflow": name,
                "max_parallel": 3,
                "work_dir": ".",
                "traceback": {
                    "enabled": True,
                    "workspace": {"inner_git": "checkpointed", **workspace},
                },
                "nodes": nodes,
            }
        ),
        encoding="utf-8",
    )
    return path


def _bash(node_id: str, command: str, *, depends_on: list[str] | None = None) -> dict:
    """script 验收恒真的 bash 节点。"""
    return {
        "id": node_id,
        "task_type": "bash",
        "command": command,
        "acceptance": {"enabled": True, "type": "script", "script": "true"},
        **({"depends_on": depends_on} if depends_on else {}),
    }


def _outer_repo(env: GraphRunPlaneEnv, run_id: str) -> Path:
    """run 的外层私有仓目录。"""
    return env.tmp / "wd" / ".workflow-controller" / "scopes" / run_id / "repo.git"


def _subjects(cwd: Path, rev: str = "HEAD") -> list[str]:
    """按拓扑序的提交标题。"""
    return _git(cwd, "log", "--topo-order", "--format=%s", rev).splitlines()


def _run_events(env: GraphRunPlaneEnv, run_id: str, event_type: str) -> list[dict[str, Any]]:
    """指定类型的 run 键事件 payload。"""
    rows = env.so.event_router.default_store.get_run_events_sync(run_id)
    return [dict(row["data"]) for row in rows if row["event_type"] == event_type]


async def _wait_until(predicate: Callable[[], Any], timeout_s: float, message: str) -> None:
    """轮询等待条件成立（失败即 pytest.fail）。"""
    deadline = time.monotonic() + timeout_s
    while True:
        if await predicate():
            return
        if time.monotonic() > deadline:
            raise AssertionError(message)
        await asyncio.sleep(0.05)


def _node_passed(env: GraphRunPlaneEnv, run_id: str, *node_ids: str) -> Callable[[], Any]:
    """等待用谓词：各节点均已通过（集成成功）。"""

    async def passed() -> bool:
        return all(env.node_info(run_id, nid)["status"] == "passed" for nid in node_ids)

    return passed


async def test_node_commit_is_visible_downstream_and_published_to_user_repo(
    tmp_path: Path,
) -> None:
    """dev 节点 git commit 后，下游 test 节点的 git log 见到它；Run 完成后用户仓带着这段历史。"""
    env = GraphRunPlaneEnv(tmp_path)
    work_root = env.tmp / "wd"
    _make_user_repo(work_root)
    user_head_before = _git(work_root, "rev-parse", "HEAD")
    yaml_path = _workflow(
        env.tmp,
        "inner-git",
        [
            _bash(
                "dev", "echo from-dev > dev.txt && git add dev.txt && git commit -qm 'dev commit'"
            ),
            _bash("test", "git log --topo-order --format=%s > history.txt", depends_on=["dev"]),
        ],
    )

    run_id = await env.start_graph_run(yaml_path=yaml_path)

    run = await await_run_status(env, run_id, {"completed"}, timeout_s=60.0)
    assert run.status == "completed", env.node_info(run_id, "test")["failure_reason"]
    dev_scope = env.node_info(run_id, "dev")["workspace_scope_id"]
    test_scope = env.node_info(run_id, "test")["workspace_scope_id"]
    # 下游节点视角：原项目历史之上是 dev 的提交与它的集成提交
    assert (work_root / "history.txt").read_text(encoding="utf-8").splitlines() == [
        f"integrate {dev_scope}",
        "dev commit",
        "user: init",
    ]
    # 发布：用户仓 HEAD 即托管内层线头，工作区与暂存区一致
    # （.workflow/ 是 graph 插件自己的状态文件，与发布无关）
    assert _git(work_root, "rev-parse", "HEAD") != user_head_before
    assert _subjects(work_root) == [
        f"integrate {test_scope}",
        f"integrate {dev_scope}",
        "dev commit",
        "user: init",
    ]
    # 工作区与暂存区一致（.workflow/ 是 graph 插件自己的状态文件，与发布无关）
    assert [
        line
        for line in _git(work_root, "status", "--porcelain").splitlines()
        if not line.endswith(".workflow/")
    ] == []
    assert [
        _event["status"] for _event in _run_events(env, run_id, "workspace.inner_git_publish")
    ] == ["published"]


async def test_unmerged_rollback_revokes_inner_commit_and_keeps_backup(tmp_path: Path) -> None:
    """未合并回滚：新 attempt 的 git log 不再含被撤销的提交；备份引用可找回它，事件带出引用。"""
    env = GraphRunPlaneEnv(tmp_path)
    work_root = env.tmp / "wd"
    _make_user_repo(work_root)
    yaml_path = _workflow(
        env.tmp,
        "inner-git-unmerged-rollback",
        [
            _bash(
                "dev", "echo from-dev > dev.txt && git add dev.txt && git commit -qm 'dev commit'"
            ),
            _bash(
                "n2",
                "if [ -f dev.txt ]; then git log --topo-order --format=%s > history.txt; "
                "else git commit -q --allow-empty -m 'n2 first attempt' && sleep 300; fi",
            ),
        ],
    )

    run_id = await env.start_graph_run(yaml_path=yaml_path)

    async def first_attempt_committed() -> bool:
        info = env.node_info(run_id, "n2")
        workspace = info.get("workspace_path")
        return bool(workspace) and _git(Path(workspace), "log", "-1", "--format=%s") == (
            "n2 first attempt"
        )

    await _wait_until(first_attempt_committed, 30.0, "n2 首轮未提交即未进入长眠")
    n2_scope = env.node_info(run_id, "n2")["workspace_scope_id"]
    await _wait_until(_node_passed(env, run_id, "dev"), 60.0, "dev 未集成通过")
    await env.coord.pause_run(run_id)
    await env.coord.request_driver_op(
        run_id, "rollback_node", {"node_id": "n2", "client_op_id": "rb-1", "expected_epoch": 1}
    )
    await await_operation_succeeded(env, run_id, "rb-1", timeout_s=60.0)
    await env.coord.resume_run(run_id)

    run = await await_run_status(env, run_id, {"completed"}, timeout_s=90.0)
    assert run.status == "completed", env.node_info(run_id, "n2")["failure_reason"]
    dev_scope = env.node_info(run_id, "dev")["workspace_scope_id"]
    history = (work_root / "history.txt").read_text(encoding="utf-8").splitlines()
    assert history == [f"integrate {dev_scope}", "dev commit", "user: init"]
    assert "n2 first attempt" not in _subjects(work_root)

    repo = _outer_repo(env, run_id)
    [backup_ref] = _git(
        repo, "for-each-ref", "--format=%(refname)", "refs/inner-git/backups/"
    ).splitlines()
    manifest = json.loads(_git(repo, "show", f"{backup_ref}:{_MANIFEST}"))
    assert _git(repo, "log", "-1", "--format=%s", manifest["head"]["commit"]) == "n2 first attempt"
    [event] = _run_events(env, run_id, "workspace.inner_git_rollback")
    assert (event["scope_id"], event["scope_epoch"], event["backup_ref"]) == (
        n2_scope,
        2,
        backup_ref,
    )


async def test_integrated_rollback_retracts_inner_line_and_keeps_preserved_commit(
    tmp_path: Path,
) -> None:
    """已合并回滚：内层线随外层线回退并重放保留者；保留者的原提交对象不变，线段有备份。

    n1 / n2 并行、都在根 HEAD 所在分支上提交：两次集成都成功（后到者经合并提交并入）。
    """
    env = GraphRunPlaneEnv(tmp_path)
    work_root = env.tmp / "wd"
    _make_user_repo(work_root)
    yaml_path = _workflow(
        env.tmp,
        "inner-git-integrated-rollback",
        [
            _bash(
                "n1",
                "echo one > n1.txt && git add n1.txt && git commit -qm 'n1 commit' "
                "&& git rev-parse HEAD > n1-sha.txt",
            ),
            _bash(
                "n2",
                "echo two > n2.txt && git add n2.txt && git commit -qm 'n2 commit' "
                "&& git rev-parse HEAD > n2-sha.txt",
            ),
            _bash("n3", "cat n1.txt > n3.txt", depends_on=["n1"]),
            {
                "id": "n4",
                "task_type": "bash",
                "command": "sleep 300",
                "acceptance": {"enabled": False},
            },
        ],
        retain_after_merge=True,
    )

    run_id = await env.start_graph_run(yaml_path=yaml_path)
    await _wait_until(_node_passed(env, run_id, "n1", "n2", "n3"), 90.0, "n1/n2/n3 未全部通过")
    scopes = {
        owner: env.node_info(run_id, owner)["workspace_scope_id"] for owner in ("n1", "n2", "n3")
    }
    old_n1_sha = (work_root / "n1-sha.txt").read_text(encoding="utf-8").strip()
    n2_sha = (work_root / "n2-sha.txt").read_text(encoding="utf-8").strip()
    repo = _outer_repo(env, run_id)
    old_line = _git(repo, "rev-parse", _INNER_LINE)
    assert old_n1_sha in _git(repo, "log", "--format=%H", _INNER_LINE).splitlines()

    await env.coord.pause_run(run_id)
    await env.coord.request_driver_op(
        run_id,
        "rollback_node",
        {
            "node_id": "n1",
            "client_op_id": "rb-i1",
            "expected_epoch": 1,
            "expected_root_epoch": 1,
        },
    )
    done = await await_operation_succeeded(env, run_id, "rb-i1", timeout_s=90.0)
    assert done["preserved"] == ["n2"]
    assert {"n1", "n3"} <= set(done["reset"])

    # 暂停期两条线已回退：内层线头是重放 n2 的集成提交，第二父是 n2 的原提交
    assert _git(repo, "log", "-1", "--format=%s", _INNER_LINE) == f"integrate {scopes['n2']}"
    assert _git(repo, "log", "-1", "--format=%P", _INNER_LINE).split()[1] == n2_sha
    backups = _git(
        repo, "for-each-ref", "--format=%(refname)", "refs/inner-git/backups/"
    ).splitlines()
    line_backups = [ref for ref in backups if "line-e1-" in ref]
    [line_backup] = line_backups
    backed_up = json.loads(_git(repo, "show", f"{line_backup}:{_MANIFEST}"))
    assert backed_up["head"]["commit"] == old_line
    rollback_events = _run_events(env, run_id, "workspace.inner_git_rollback")
    assert {event["scope_id"] for event in rollback_events} >= {
        f"{run_id}-root",
        scopes["n1"],
        scopes["n3"],
    }

    await env.coord.resume_run(run_id)

    async def lineage_rerun_done() -> bool:
        n1, n3 = env.node_info(run_id, "n1"), env.node_info(run_id, "n3")
        return n1["gen"] == 1 and n3["gen"] == 1 and n1["status"] == n3["status"] == "passed"

    await _wait_until(lineage_rerun_done, 120.0, "失效集未在限期内完成重跑")
    await env.coord.stop_run(run_id)
    assert env.node_info(run_id, "n2")["gen"] == 0  # 保留者不重跑

    # 停止的 run 不自动发布；显式发布后用户仓历史：有 n2 的原提交，没有 n1 的旧提交
    assert (await env.coord.publish_run_inner_git(run_id)).status == "published"
    published = _git(work_root, "log", "--format=%H").splitlines()
    subjects = _subjects(work_root)
    assert n2_sha in published
    assert old_n1_sha not in published
    assert subjects.count("n1 commit") == 1
    assert "n2 commit" in subjects
