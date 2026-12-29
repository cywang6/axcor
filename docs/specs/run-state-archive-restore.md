---
type: spec
title: "运行状态归档与精确恢复技术规格（state.tar.gz 与暂停态导入）"
status: Draft
owner: "chenyangwang"
created: 2026-12-30
related_adrs:
  - docs/adr/0004-run-state-archive-restore.md
---

# 运行状态归档与精确恢复技术规格（state.tar.gz 与暂停态导入）

> 本文定义 axcor 侧"带状态导出"与"精确恢复"的内容、步骤与路径改写规则，并记录 B0 spike 的实验结论。B1～B4 的实现以本文为准；修改须先走设计评审。跨仓背景（context-bay 不打开归档、运行包布局）见 context-bay 仓 `specs/architecture.md` §8，本文引用形如"设计稿 §8.3"。

## 1. 目标

一个暂停的 run 可以导出成**一个** `state.tar.gz`，在另一台没有夹具、没有原工作目录的机器上恢复为**暂停态的新 run**，之后用既有原语续跑、回滚、再续跑，产物与原地操作一致。

不做：迁移与重建（版本不匹配直接拒绝）、`live` 一致性、会话 id 重铸、恢复计划与 diff。

## 2. `state.tar.gz` 的内容

| 路径 | 内容 | B0 实测 |
|---|---|---|
| `manifest.json` | `format_version`、`run_id`、`parent_run_id`、`consistency`、`entry`、`files[]`、`warnings[]` | 留 B2 |
| `ledger.json` | 8 张表的行：`runs`、`run_sessions`、`sessions`（`config_json` 剥 `env_overrides`、`hooks`）、`run_driver_state`（blob + projection）、`run_events`、`handoff_relations`、`scopes`、`scope_checkpoints` | 纯 bash 工作流：`runs` 1 行、`run_events` 24 行、`scopes` 5 行、`scope_checkpoints` 7 行，其余 0 行 |
| `program/` | run 根冻结副本（入口 yaml 所在目录 + `.workflow-controller-entry`） | 2 个文件 |
| `definition/` | `$SKILLS` 根 = `program_ref.parents[2]`；存在性标记 = `program_ref.parents[1]/skills.json` | 4 个目录（入口 skill + 3 个兄弟） |
| `agents/` | YAML `agents_dir` 相对 `blob.agents_dir_base` 解析 | 2 个文件 |
| `user_prompt.md` | `blob.user_prompt_path` | 1 个文件 |
| `workspace/repo.bundle` | 私有仓 `git bundle create --all`：`refs/heads/integration/line`、`refs/checkpoints/root-seed`、`refs/heads/scope/*`、`refs/archive/<作用域>/wip` | 7 个引用 |
| `workspace/oplog.json`、`workspace/tree-config.json` | 操作记录与树配置原样 | `oplog.json` 不含路径 |

## 3. 导出三条规则

- **确定性**：路径排序、uid/gid/mtime 归零、gzip mtime 0；清单不含墙上时钟。
- **一致性**：`quiescent`，只在暂停或终态导出；运行中要求带状态返回 409。
- **WIP 进包**：活动 / 待集成的非根作用域用临时索引 `add -A --force` → `write-tree` → `commit-tree -p HEAD`，落 `refs/archive/<作用域>/wip`；不动作用域分支与工作区索引。根检出的未提交状态不在任何分支上，由恢复步 4 的集成线提交承接。

`git bundle create --all` 会把 `HEAD` 与 `worktrees/<名>/HEAD` 一并写进包；恢复时用显式引用规格 `refs/*:refs/*` 取回，不用 `git clone`（clone 只取 `refs/heads/*`，会丢 `refs/checkpoints/root-seed` 与 `refs/archive/*`）。

## 4. 恢复五步

| 步 | 做什么 | B0 原型落点 |
|---|---|---|
| 1 校验 | `git bundle verify`（**须在仓内执行**：先建空私有仓再校验）；逐文件 sha256 与 `format_version` 门 | `_import_workspace` 开头 |
| 2 定工作目录 | 目录不存在或为空；否则 409（显式 `reset` 才覆盖） | 同上 |
| 3 铸新身份 | `uuid4().hex[:12]`；`labels` 加 `parent_run_id`、`origin: restored` | `_restore` |
| 4 重定位并物化 | 私有仓 `init --bare` → 配置同 `repository._init_bare_repo`（`core.hooksPath` 空、`core.autocrlf false`、`info/attributes`、`HEAD` 指集成线）→ `fetch <bundle> refs/*:refs/*`；`tree-config.json`（`root_dir` 改写）、`oplog.json` 落树目录；`read-tree -u --reset` 出根检出；`program/`、`definition/`、`agents/` 到 run 根；`user_prompt.md` 到 `<work_dir>/.workflow/<新 run_id>/`；`status.json` 按 §7 处理；与新 `user_prompt.md` 一并提交到集成线；活动作用域 `git worktree add <路径> <分支>` 后 `read-tree -u --reset <wip>` + `reset`（WIP 留作未提交改动） | `_import_workspace` |
| 5 写记录并恢复运行时 | `BEGIN IMMEDIATE` 单事务写 8 张表并改键（§5）；`recover_at_boot` 重建驱动、登记成员、停在暂停态 | `_import_ledger`、`_rekey`、`_restore` 末尾的 `env.recover()` |

## 5. 改写表（以 B0 实测为准）

### 5.1 路径字段：八处

| # | 位置 | 改写为 | 说明 |
|---|---|---|---|
| 1 | `runs.work_dir`、`runs.program_ref` | 新 `work_dir`；有 `definition/` 时 `<run 根>/definition/<入口 skill 名>/workflows/<entry>`，否则 `<run 根>/program/<entry>` | 与设计稿一致 |
| 2 | `run_driver_state.blob` 的 `yaml_path`、`work_dir`、`agents_dir_base`、`user_prompt_path` | `<run 根>/program/<entry>`、新 `work_dir`、`Path(新 program_ref).parent`、`<新 work_dir>/.workflow/<新 run_id>/user_prompt.md` | **修正**：`agents_dir_base` 是相对 `agents_dir` 的解析基准（`plugin.py:267`、`translator.py:276-286`），必须随 `program_ref` 的目录走；设计稿写的 `<run 根>/agents` 会让 `../../../agents` 解析失败。实测改对后 `driver.agents_dir == <run 根>/agents` |
| 3 | `blob.state.nodes[*].workspace_path`（`retired_instances[*]` 同理） | `<新 work_dir>/.workflow-controller/scopes/<新 run_id>/workspaces/<作用域名>` | **新增**：节点作用域工作区的绝对路径（`state.py:61`），续跑时作 `RestartSession` 的 cwd（`resume_ops.py:172`）。设计稿七处里没有 |
| 4 | `scopes.workspace_ref` | 路径段按 `work_dir` / 树目录前缀改写，分支段不动 | 根行的值就是 `work_dir`；子行是 `<树目录>/workspaces/<作用域>|scope/<作用域>`。活动作用域的目录必须在盘上（`recovery.py:151-166`） |
| 5 | `sessions.config_json.cwd` | 新 `work_dir` 或节点作用域路径 | 本次无成员会话，未实测 |
| 6 | `tree-config.json.root_dir` | `str(Path(blob.work_dir))` | 必须与驱动携带的配置**字符串相等**（`tree_runtime.py:213`），否则树重建拒绝 |
| 7 | `.workflow/status.json` 的 `workflow`、`work_dir`、`user_prompt` | 见 §7 | |
| — | 驱动快照 `variables.WORK_DIR` / `USER_PROMPT` | 调用方传过才改写 | **修正**：快照的 `variables` 只是入参（`engine.py:445`），`WORK_DIR` / `USER_PROMPT` 在重载定义时由 `work_dir` / `user_prompt_path` 现算（`plugin.py:317-321`），不是独立的一处 |

### 5.2 带 run 标识的非路径字段

`runs.run_id`、`run_sessions.run_id`、`run_driver_state.run_id`、`run_events.run_id`（`id` 让新库重新编号）；`scopes.root_scope_id`（全部行）、`scopes.scope_id`（根行）、`scopes.parent_scope_id`（子行）→ `<新 run_id>-root`；`scope_checkpoints.checkpoint_id` / `scope_id` / `parent_scope_id` 中出现根作用域标识的部分（只有根行含它）。

漏掉根行的 `scopes.scope_id` 时树重建报"作用域的父引用不在集合内"——B0 原型第一次导入就是这样失败的。

### 5.3 不改写的内容

`oplog.json`（只有作用域标识、分支名、提交号）；集成线提交信息里的 `integrate <作用域>`（作用域标识是 `<节点 id>-w<序号>`，不含 run 标识，`engine.py:1427`）；`run_events`（历史数据）；`scope_checkpoints.orchestration_state_ref`（`driver-snapshot:<seq>` 指向 A 的快照历史，恢复后不可解析；内核只写不读，回滚不依赖它）。

## 6. 版本门

`format_version = kernel-{SCHEMA_VERSION}/graph-{blob.schema_version}/ws-{WORKSPACE_FORMAT_VERSION}`，恢复只认相等；不匹配 422、零写入。

## 7. `status.json` 的处理

graph 重建驱动时会发布 `.workflow/status.json`，三键任一存在且不等即抛"已属于其他工作流或运行"（`plugin.py:70-85`、`:408`）。恢复服务必须在 `recover` 之前处理它：

- **重写三键为新值**（采用）：值与 graph 将要发布的完全一致，`_reconcile_existing_status` 直接复用；随集成线提交后根检出干净，回滚不受影响。
- **删除后由 graph 重新发布**（不采用）：`recover` 后文件是根检出里的未跟踪文件，`root_status_clean`（`integration.py:296-307`）为假，此窗口内回滚被拒（`manager.py:818-823`）；要到第一次集成的父侧状态提交才被扫进集成线。

## 8. 实验结论（B0 spike）

载体：X0 的 `mini-registry` 工作流，跑到 `write-design` 通过、`cp1-hold` 等在闸门上时暂停。测试：`packages/plugins/graph/tests/test_state_restore_spike.py`（`_export_state` / `_import_workspace` / `_import_ledger` 是 B2 / B3 / B1 的手工原型）。

**(a) 需要改写的路径字段**：八处（§5.1），比设计稿七处多出节点作用域工作区路径、少一处误标的 `variables.WORK_DIR`；另有 §5.2 的 run 标识字段。证据：`test_restore_resume_completes` 用 `_export_hits` 扫描导出里所有指向 A 侧路径的字符串位置，断言恰为 `_PATH_FIELDS`；恢复后 `_restored_hits` 为空集。

**(b) `recover()` 接受导入的成员列表与子图实例状态**：`gen_high_water`、`retired_instances` 与各节点的状态 / 代次 / 尝试数 / 作用域标识逐一相同（快照里的 `running` 在 `GraphState` 构造时落成 `stopped` 断点，`state.py:94-99`，与原地 boot 恢复一致）；回滚后的暂停态再导出、再恢复（`gen_high_water = 1`、`retired_instances` 含 `cp1-hold#0`、`gen-branches#0`）也能改设计后续跑完成。证据：两个 test。

**(c) 回滚再续跑的产物与原地回滚一致**：恢复 → 放行 → 续跑至 `gen-branches` 通过 → 暂停 → 回滚 `[cp1-hold, gen-branches]`（带 `expected_root_epoch`）→ `branch_count` 3→2 → 续跑，`dist/` 排除 `env.json`、`op/build.json`、`op/branches/*.json` 后 9 个文件 sha256 与 X0 自测第 2 条逐个相同；回滚后的暂停态再恢复一次，产物同样相同。证据：`test_restore_rollback_matches_baseline`。

**(d) 体量**：`repo.bundle` 3.6 KB，`work_dir` 47 KB（其中 `.workflow-controller/scopes/` 45 KB），bundle 约为 `work_dir` 的 8%。bundle 的大小由基线种子（整棵树 + 用户 `.git` 镜像）决定，与作用域 worktree 的份数无关；本夹具很小，真实项目的绝对值待 X1 测。

**(e) 残留的 `scopes` / `scope_checkpoints`**：`delete_run` 后两表原样残留（5 行、7 行），B1 补删。导入时三列要改根作用域标识（§5.2）。`checkpoint_id` 是主键且不含 run 标识（`<节点>-w<序号>:<触发>:e<代次>`，`tree_runtime.py:245`）：同一份归档往同一实例导第二次，`INSERT` 撞主键（`IntegrityError`），事务回滚、零写入——B1 必须给 `checkpoint_id` 加 run 作用域，或由内核按树限定该主键。同一实例里两个节点 id 相同的活动 run 今天就会互相覆盖检查点行（见 §9）。

**(f) `$SKILLS` 解析**：`program_ref` 指向 `<新 run 根>/definition/mini-registry-invoke/workflows/mini-op-develop.yaml`，`realpath(...).parents[2]` 落在 `<新 run 根>/definition`；续跑后 `op/build.json.skills_root` 以它开头，`env.json.skills_root` 仍是 A 侧路径（历史产物不动）。证据：`_assert_skills_relocated`。

**(g) `status.json`**：重写三键 → `root_status_clean` 为真，回滚成功；删除后重新发布 → 值正确但 `root_status_clean` 为假，对已集成的 `write-design` 请求回滚得到 `failed`，错误含"根检出存在未提交变化"。证据：`test_restore_resume_completes` 后半（`_probe_rollback`）。

## 9. 对设计稿与后续卡片的修正建议

1. 设计稿 §8.4 第 2 行：`agents_dir_base` 改写为 `Path(新 program_ref).parent`，不是 `<run 根>/agents`；`agents/` 仍物化到 `<run 根>/agents`，由 YAML 的相对 `agents_dir` 解析到达。
2. 设计稿 §8.4 第 3 行改为"节点作用域工作区路径 `state.nodes[*].workspace_path`"；`variables.WORK_DIR` / `USER_PROMPT` 降为"存在才改写"。
3. 设计稿 §2.4 "七处"改为"八处"（上述两处对调）。
4. B1 的改键清单补 `scopes.scope_id`（根行）与 `scope_checkpoints` 三列的根标识；`checkpoint_id` 的唯一性需要决定：建议内核把树根标识纳入 `checkpoint_id`，否则同一实例不能并存两个节点 id 相同的 run（脚本实测：第二个 run 起跑后，第一个 run 的树查不到任何检查点行）。
5. B3 步 4 的顺序：建空私有仓 → `bundle verify` → `fetch refs/*:refs/*`（校验须在仓内）；`tree-config.json.root_dir` 与 `blob.work_dir` 必须是同一个字符串。
6. 恢复提交会推进集成线（多一个"重绑定 status"提交），各作用域的 `integration_base_commit` 仍是它的祖先，不影响回滚。

## 10. 安全与边界

恢复端点只接受回环请求；`source` 是本机路径；tar 条目拒绝 `..`、绝对路径与越界软链；`sessions.config_json` 的 `env_overrides`、`hooks` 不进归档；`.workflow-controller-inner-git/config` 含令牌形态时写进 `manifest.warnings`；环境差异（runner 版本、工具链、全局 skills）不在核对范围。
