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

> 本文定义 axcor 侧"带状态导出"与"精确恢复"的内容、步骤与路径改写规则，并记录 B0 spike 的实验结论。B1～B4 已落地（产品落点见 §4，端点与命令见 §10）；修改须先走设计评审。跨仓背景（context-bay 不打开归档、运行包布局）见 context-bay 仓 `specs/architecture.md` §8，本文引用形如"设计稿 §8.3"。

## 1. 目标

一个暂停的 run 可以导出成**一个** `state.tar.gz`，在另一台没有夹具、没有原工作目录的机器上恢复为**暂停态的新 run**，之后用既有原语续跑、回滚、再续跑，产物与原地操作一致。

不做：迁移与重建（版本不匹配直接拒绝）、`live` 一致性、会话 id 重铸、恢复计划与 diff。

## 2. `state.tar.gz` 的内容

| 路径 | 内容 | B0 实测 |
|---|---|---|
| `manifest.json` | `format_version`、`versions{kernel, graph, workspace}`、`run_id`、`parent_run_id`、`consistency`、`entry`、`files[]`、`warnings[]`（Schema：`core/schemas/run-state-manifest.v1.schema.json`；`entry` 有 `definition/` 时相对它，否则相对 `program/`） | B2：`RunStateExporter`（`core/run_state_export.py`）产出 |
| `ledger.json` | 8 张表的行：`runs`、`run_sessions`、`sessions`（`config_json` 剥 `env_overrides`、`hooks`）、`run_driver_state`（blob + projection）、`run_events`、`handoff_relations`、`scopes`、`scope_checkpoints` | 纯 bash 工作流：`runs` 1 行、`run_events` 24 行、`scopes` 5 行、`scope_checkpoints` 7 行，其余 0 行 |
| `program/` | run 根冻结副本（入口 yaml 所在目录 + `.workflow-controller-entry`） | 2 个文件 |
| `definition/` | `$SKILLS` 根 = `program_ref.parents[2]`；存在性标记 = `program_ref.parents[1]/skills.json` | 4 个目录（入口 skill + 3 个兄弟） |
| `agents/` | YAML `agents_dir` 相对 `blob.agents_dir_base` 解析 | 2 个文件 |
| `user_prompt.md` | `blob.user_prompt_path` | 1 个文件 |
| `workspace/repo.bundle` | 私有仓 `git bundle create --all`：`refs/heads/integration/line`、`refs/checkpoints/root-seed`、`refs/heads/scope/*`、`refs/archive/<作用域>/wip` | 7 个引用 |
| `workspace/oplog.json`、`workspace/tree-config.json` | 操作记录与树配置原样 | `oplog.json` 不含路径 |

## 3. 导出三条规则

- **确定性**：路径排序、uid/gid/mtime 归零、gzip mtime 0；清单不含墙上时钟。
- **一致性**：`quiescent`，只在暂停或终态导出；运行中要求带状态返回 409（路由在 POST 时同步拒绝，不入队）。
- **WIP 进包**：活动 / 待集成的非根作用域用临时索引 `add -A --force` → `write-tree` → `commit-tree -p HEAD`，落 `refs/archive/<作用域>/wip`；不动作用域分支与工作区索引。WIP 提交的作者 / 提交时间固定（epoch 0），同一状态重复归档得到同一提交号——否则两次导出的 `repo.bundle` 会因提交号不同而字节不同。根检出的未提交状态不在任何分支上，由恢复步 4 的集成线提交承接。

`warnings[]` 的词表（B2）：`agents_dir_unresolved`（YAML `agents_dir` 与控制器 `agents_path` 都解析不到）、`definition_too_large`（`$SKILLS` 根整树超过 64 MiB，不带）、`inner_git_config_may_contain_credentials`（基线种子里的 `.workflow-controller-inner-git/config` 或盘上保留路径含令牌形态；只检查、不改写、不拒绝）、`global_skills_unavailable`（选带全局 skills 而控制器未配 `skills_path`）。没有私有仓的 run（未开启工作区隔离，`traceback.enabled`）**不可带状态导出**：`with_state` 在 POST 时同步 409（原因 `no_workspace`，与 `running` 同一路径），不进归档——工作目录内容不在归档里，无法精确恢复。树拷贝（`program/`、`definition/`、`agents/`、`global_skills/`）不带 `.git` 与 `__pycache__`；软链策略（B2 实测行为）：目录软链丢弃（`os.walk(followlinks=False)` 不跟进）、文件软链取其内容、悬空软链丢弃——归档里因此只有普通文件，恢复侧据此拒绝一切非普通文件条目（§10）。

`git bundle create --all` 会把 `HEAD` 与 `worktrees/<名>/HEAD` 一并写进包；恢复时用显式引用规格 `refs/*:refs/*` 取回，不用 `git clone`（clone 只取 `refs/heads/*`，会丢 `refs/checkpoints/root-seed` 与 `refs/archive/*`）。

## 4. 恢复五步

| 步 | 做什么 | 产品落点（B3，`core/run_restore.py` 的 `RunRestoreService`；入口 `RunCoordinator.restore_run`） |
|---|---|---|
| 1 校验 | `manifest.json` 过 Schema、逐文件 sha256、tar 条目安全、`format_version` 门（§6；graph 段对本机工厂声明的快照版本）、驱动快照 `yaml_path` 须为绝对路径；`repo.bundle` 在一次性空仓里**真取一遍**（`fetch` → index-pack；`git bundle verify` 只核包头，pack 翻一字节照样"okay"），不留仓 | `_validate_files`（在线程里跑：逐文件 sha256 与 Schema 校验是 CPU 段）/ `_unpack_archive` / `_assert_snapshot_version`；`WorkspaceRepository.verify_bundle`；任一不符 `RestoreIncompatibleError`，零写入 |
| 2 定工作目录 | `work_dir` 不存在或为空 → 全新检出；没给 → 记录里的原路径；目录内容相对集成线有未提交改动 → 409（显式 `reset` 才覆盖；集成线上有而目录里缺的文件不算改动）；同目录已有活动 run → 409；永不碰用户 `.git` | `_assert_workdir_free`；私有仓重建后 `root_matches_line(missing_ok=True)` 以临时索引比对，拒绝时连树目录一起清掉 |
| 3 铸新身份 | `uuid4().hex[:12]`；`labels` 并入 `parent_state_id`（归档 sha256）、`restore_paths`（原值，诊断用）、`parent_run_id`、`origin: restored`；成员会话 id 已在本库 → 409 | `_assert_sessions_free`（动盘之前）；`_import` 经 `import_ledger_slice(labels=…)` 落账 |
| 4 重定位并物化 | 私有仓 `init --bare` → 配置同 `repository._init_bare_repo`（`core.hooksPath` 空、`core.autocrlf false`、`info/attributes`、`HEAD` 指集成线）→ `bundle verify` → `fetch <bundle> refs/*:refs/*`；本步的私有仓操作失败（`WorkspaceRepositoryError`、git 子进程失败）一律按"归档不可用"拒绝（`RestoreIncompatibleError`）并回滚；`tree-config.json`（`root_dir` 改写）、`oplog.json` 落树目录；`read-tree -u --reset` 出根检出；`program/`、`definition/`、`agents/`、`global_skills/` 到 run 根；`user_prompt.md` 到 `<work_dir>/.workflow/<新 run_id>/`；`status.json` 按 §7 处理；与新 `user_prompt.md` 一并提交到集成线；活动作用域 `git worktree add <路径> <分支>` 后 `read-tree -u --reset <wip>` + `reset`（WIP 留作未提交改动） | `_plan`（§5.1 八处的旧 → 新映射）；`_materialize_files`；仓操作 `WorkspaceRepository.init_from_bundle` / `checkout_root` / `commit_root_files` / `rebuild_worktrees`（git 子进程只在这里） |
| 5 写记录并恢复运行时 | `BEGIN IMMEDIATE` 单事务写 8 张表并改键（§5；驱动快照先经工厂的 `rebase_snapshot` 钩子改写，非终态落 `paused`）；`recover_run` 重建驱动、登记成员列表、停在暂停态 | `RunStore.import_ledger_slice`（B1）；`RunCoordinator.recover_run` → `_RecoveryService.recover_run`（与 boot 恢复同一实现，"boot 恢复单路径"不破）；重建失败（本机没有该格式的驱动工厂等，`RuntimeError`）由恢复服务包成 `RestoreIncompatibleError`（端点 422）并回滚本次写入 |

journal 条目先于任何落盘（步 4 的私有仓重建起）：此后任何一步失败（含脏目录 409）都回滚本次写入（记录行、run 根、树目录、提示目录），工作目录本身不删；重试按 `<runs_root>/.restore-journal.jsonl`（每行 `{archive_sha256, new_run_id, run_root, work_dir, at}`）清理 run 已不在记录库的死尝试，成功的尝试留作审计。

## 5. 改写表（以 B0 实测为准）

### 5.1 路径字段：八处

| # | 位置 | 改写为 | 说明 |
|---|---|---|---|
| 1 | `runs.work_dir`、`runs.program_ref` | 新 `work_dir`；`program_ref` 按 §6 的拼接公式：有 `definition/` 时 `<run 根>/definition/` + `manifest.entry`，否则 `<run 根>/program/` + `manifest.entry` | 由 `import_ledger_slice` 按 `path_map`（旧前缀 → 新前缀，最长前缀优先、须落在路径段边界）改写 |
| 2 | `run_driver_state.blob` 的 `yaml_path`、`work_dir`、`agents_dir_base`、`user_prompt_path` | `<run 根>/program/<entry>`、新 `work_dir`、`Path(新 program_ref).parent`、`<新 work_dir>/.workflow/<新 run_id>/user_prompt.md` | **修正**：`agents_dir_base` 是相对 `agents_dir` 的解析基准（`plugin.py:267`、`translator.py:276-286`），必须随 `program_ref` 的目录走；设计稿写的 `<run 根>/agents` 会让 `../../../agents` 解析失败。实测改对后 `driver.agents_dir == <run 根>/agents`。B1 只把 blob 原样写回，这几处由 B3 的 `rebase_snapshot` 钩子改 |
| 3 | `blob.state.nodes[*].workspace_path`（`retired_instances[*]` 同理） | `<新 work_dir>/.workflow-controller/scopes/<新 run_id>/workspaces/<作用域名>` | **新增**：节点作用域工作区的绝对路径（`state.py:61`），续跑时作 `RestartSession` 的 cwd（`resume_ops.py:172`）。设计稿七处里没有；同上由 B3 的钩子改 |
| 4 | `sessions.config_json.cwd` | 新 `work_dir` 或节点作用域路径 | 按 `path_map` 改写；同一列里的旁证 `run_id` 换成新 run_id。B0 无成员会话，B5 的假会话夹具覆盖 |
| 5 | `scopes.workspace_ref`、`scopes.root_scope_id` / 根行 `scope_id` / 子行 `parent_scope_id` | 路径段按 `work_dir` / 树目录前缀改写，分支段不动；标识换 `<新 run_id>-root` | 根行的值就是 `work_dir`；子行是 `<树目录>/workspaces/<作用域>\|scope/<作用域>`。活动作用域的目录必须在盘上（`recovery.py:151-166`） |
| 6 | `tree-config.json.root_dir` | `str(Path(blob.work_dir))` | 必须与驱动携带的配置**字符串相等**（`tree_runtime.py:213`），否则树重建拒绝 |
| 7 | `.workflow/status.json` 的 `workflow`、`work_dir`、`user_prompt` | 见 §7 | 工作区文件，不在记录切片里 |
| 8 | `.workflow/<run_id>/user_prompt.md` | 拷到 `<新 work_dir>/.workflow/<新 run_id>/user_prompt.md`，旧的删除 | 目录名嵌 run_id；随第 7 处一并提交到集成线（落账），否则根检出不干净 |

驱动快照的 `variables.WORK_DIR` / `USER_PROMPT` 不是独立的一处：**修正**——快照的 `variables` 只是入参（`engine.py:445`），这两个键在重载定义时由 `work_dir` / `user_prompt_path` 现算（`plugin.py:317-321`），存在才改写。

### 5.2 带 run 标识的非路径字段

`runs.run_id`、`run_sessions.run_id`、`run_driver_state.run_id`、`run_events.run_id`（`id` 让新库重新编号；`handoff_relations.id` 同理）；`runs.labels` 的并入顺序：原 labels → 调用方经 `import_ledger_slice(..., labels=…)` 传入的键（B3 的 `parent_state_id`、`restore_paths`）→ `parent_run_id`（原 run_id）与 `origin: "restored"`（后两者不可被覆盖）；`scopes.root_scope_id`（全部行）、`scopes.scope_id`（根行）、`scopes.parent_scope_id`（子行）→ `<新 run_id>-root`；`scope_checkpoints.root_scope_id`（B1 新增的树根列，全部行）、`scope_checkpoints.checkpoint_id` / `scope_id` / `parent_scope_id` 中出现根作用域标识的部分（只有根行含它）。`new_run_id` 须为 12 位十六进制（与铸号同形）。

漏掉根行的 `scopes.scope_id` 时树重建报"作用域的父引用不在集合内"——B0 原型第一次导入就是这样失败的。

`checkpoint_id` 的**值不变**（`<节点>-w<序号>:<触发>:e<代次>`，根行为 `<run_id>-root:<触发>:e<代次>` 时只换其中的 run 标识）：`node_history` 事件与 `driver/op` 回滚请求里的引用照旧可用。同一实例重复导入不再撞主键——B1 把 `scope_checkpoints` 的主键改成 `(root_scope_id, checkpoint_id)`（`user_version` 7），`CheckpointStore` 按树绑定，一切查询以树根限定。

### 5.3 不改写的内容

`oplog.json`（只有作用域标识、分支名、提交号）；集成线提交信息里的 `integrate <作用域>`（作用域标识是 `<节点 id>-w<序号>`，不含 run 标识，`engine.py:1427`）；`run_events`（历史数据）；`scope_checkpoints.orchestration_state_ref`（`driver-snapshot:<seq>` 指向 A 的快照历史，恢复后不可解析；内核只写不读，回滚不依赖它）。

## 6. 版本门

`format_version = kernel-{SCHEMA_VERSION}/graph-{blob.schema_version}/ws-{WORKSPACE_FORMAT_VERSION}`，恢复只认相等；不匹配 422、零写入。恢复侧的期望值取本 controller 的 `SCHEMA_VERSION` / `WORKSPACE_FORMAT_VERSION` 与**归档快照**的 `schema_version`，清单 `versions` 须与三段逐一相符；graph 段再对本机驱动工厂比对一次——工厂声明了 SDK `RunDriverSnapshotVersion.snapshot_schema_version`（graph 工厂与 `engine.py` 的 `SNAPSHOT_SCHEMA_VERSION` 同源）时归档快照的 `schema_version` 必须相等，没有声明的工厂（非 graph 驱动，`graph-0`）只核 kernel / ws 与归档自身一致。B1 起 `SCHEMA_VERSION = 7`（示例 `kernel-7/graph-1/ws-1`）。`WORKSPACE_FORMAT_VERSION` 定义在 `core/run_state_export.py`（B3 从这里 import）。`workflow.json` 的三个可选块由 `RunExportService` 填写：`data.definition.program.digest` = `sha256:` + sha256(按路径排序的 `<relpath>\0<sha256>\n` 拼接，`program/` 下) 、`.entry` 相对 `program/`；`data.lineage.parent_run_id` 取 `runs.labels`；`data.state{sha256, bytes, format_version}` 是整个 `state.tar.gz` 的事实；原生 run（非恢复产物）的 `workflow.json` 省略 `lineage` 块，即"无父"。

`entry` 的两个拼接公式（恢复侧 `program_ref` 据此定，`yaml_path` 恒指 `<run 根>/program/` 下的冻结副本）：

| 归档形态 | `manifest.entry` 相对 | 恢复后的 `program_ref` | `data.definition.program.entry` |
|---|---|---|---|
| 有 `definition/`（`$SKILLS` 根整树） | `definition/` | `<run_root>/definition/` + `manifest.entry` | 相对 `program/`，仅供回退 |
| 无 `definition/` | `program/` | `<run_root>/program/` + `manifest.entry` | 与 `manifest.entry` 相同 |

前者保证 `realpath(yaml).parents[2]` 落在 `<run_root>/definition/`，`$SKILLS` 解析到包内 skills；`agents_dir_base` 随之为 `Path(program_ref).parent`。

## 7. `status.json` 的处理

graph 重建驱动时会发布 `.workflow/status.json`，三键任一存在且不等即抛"已属于其他工作流或运行"（`plugin.py:70-85`、`:408`）。恢复服务必须在 `recover` 之前处理它：

- **重写三键为新值**（采用）：值与 graph 将要发布的完全一致（`workflow` = 新 `program_ref`、`work_dir` = 快照里的新 `work_dir`、`user_prompt` = 新提示路径），只改文件里已有的键，`_reconcile_existing_status` 直接复用；随集成线提交后根检出干净，回滚不受影响。
- **删除后由 graph 重新发布**（不采用）：`recover` 后文件是根检出里的未跟踪文件，`root_status_clean`（`integration.py:296-307`）为假，此窗口内回滚被拒（`manager.py:818-823`）；要到第一次集成的父侧状态提交才被扫进集成线。

**已知边界**（B3 审查记录，暂不处理）：

- 步 1 失败后 `<runs_root>/.restore-staging/` 空目录留在盘上（每次尝试的子目录已删）；tar 解包没有总量上限（`definition/` 的 64 MiB 上限只在导出侧）。
- 回滚经 `delete_run` 删记录行，`sqlite_sequence` 会多 1–2 行（自增主键的计数器不回退），不是残留数据。
- A 侧 `work_dir` 含软链时（macOS `/var` → `/private/var`）：映射键取自归档里的原值字符串（`runs.work_dir` 原值、`scopes.workspace_ref` 里的旧树目录前缀），不在 B 侧解析，A 侧的软链形态不影响匹配；目标路径一律取 B 侧 `resolve()` 后的值。跨 OS 恢复时 A 侧路径本来就不同，这只影响 `labels.restore_paths` 的诊断值。
- 恢复出的运行时停在暂停轮；若首轮维护 decide 失败（例如定义文件在归档外被改），`restore()` 仍正常返回，run 已由 run 任务按既有路径落 `failed`——这是运行时的既有语义，不是恢复步的失败。端点的 201 回执因此附 `status`（恢复后 `runs.status` 的当前值），调用方不必再查一次就能看到 `failed`。

## 8. 实验结论（B0 spike）

载体：X0 的 `mini-registry` 工作流，跑到 `write-design` 通过、`cp1-hold` 等在闸门上时暂停。测试：`packages/plugins/graph/tests/test_state_restore_spike.py`（B0 时 `_export_state` / `_import_workspace` / `_import_ledger` 是 B2 / B3 / B1 的手工原型；B3 起已切到产品入口 `export_run(with_state=True)` / `restore_run`，七项结论由产品代码原样复现——八处路径的逐处断言、负例与 `rebase_snapshot` 不改入参另见 `test_state_restore_service.py`，内核单测见 `kernel_tests/unit/run_plane/test_run_restore.py`）。

**(a) 需要改写的路径字段**：八处（§5.1），比设计稿七处多出节点作用域工作区路径、少一处误标的 `variables.WORK_DIR`；另有 §5.2 的 run 标识字段。证据：`test_restore_resume_completes` 用 `_export_hits` 扫描导出里所有指向 A 侧路径的字符串位置，断言恰为 `_PATH_FIELDS`；恢复后 `_restored_hits` 为空集。

**(b) `recover()` 接受导入的成员列表与子图实例状态**：`gen_high_water`、`retired_instances` 与各节点的状态 / 代次 / 尝试数 / 作用域标识逐一相同（快照里的 `running` 在 `GraphState` 构造时落成 `stopped` 断点，`state.py:94-99`，与原地 boot 恢复一致）；回滚后的暂停态再导出、再恢复（`gen_high_water = 1`、`retired_instances` 含 `cp1-hold#0`、`gen-branches#0`）也能改设计后续跑完成。证据：两个 test。

**(c) 回滚再续跑的产物与原地回滚一致**：恢复 → 放行 → 续跑至 `gen-branches` 通过 → 暂停 → 回滚 `[cp1-hold, gen-branches]`（带 `expected_root_epoch`）→ `branch_count` 3→2 → 续跑，`dist/` 排除 `env.json`、`op/build.json`、`op/branches/*.json` 后 9 个文件 sha256 与 X0 自测第 2 条逐个相同；回滚后的暂停态再恢复一次，产物同样相同。证据：`test_restore_rollback_matches_baseline`。

**(d) 体量**：`repo.bundle` 3.6 KB，`work_dir` 47 KB（其中 `.workflow-controller/scopes/` 45 KB），bundle 约为 `work_dir` 的 8%。bundle 的大小由基线种子（整棵树 + 用户 `.git` 镜像）决定，与作用域 worktree 的份数无关；本夹具很小，真实项目的绝对值待 X1 测。

**(e) 残留的 `scopes` / `scope_checkpoints`**：B0 时 `delete_run` 后两表原样残留（5 行、7 行），导出须先于删除取齐。**已修（B1）**：`delete_run` 连删该 run 树的两表行。导入时三列要改根作用域标识（§5.2）。`checkpoint_id` 不含 run 标识（`<节点>-w<序号>:<触发>:e<代次>`，`tree_runtime.py`）曾是单列主键：同一份归档往同一实例导第二次 `INSERT` 撞主键（`IntegrityError`），同一实例里两个节点 id 相同的活动 run 也会经 `INSERT OR REPLACE` 互相覆盖检查点行。**已修（B1）**：表增树根列 `root_scope_id`，主键改为 `(root_scope_id, checkpoint_id)`，`user_version` 6 → 7 迁移时按 `scopes` 表回填树根（`traceback-workspace-rollback.md` §7）；`checkpoint_id` 的值不变。证据：`kernel_tests/unit/run_plane/test_checkpoint_scope_isolation.py`（同库两个同名节点的 run 各持其行）、`test_run_store_ledger_slice.py`（同一切片两个 run_id 导入成功）。

**(f) `$SKILLS` 解析**：`program_ref` 指向 `<新 run 根>/definition/mini-registry-invoke/workflows/mini-op-develop.yaml`，`realpath(...).parents[2]` 落在 `<新 run 根>/definition`；续跑后 `op/build.json.skills_root` 以它开头，`env.json.skills_root` 仍是 A 侧路径（历史产物不动）。证据：`_assert_skills_relocated`。

**(g) `status.json`**：重写三键 → `root_status_clean` 为真，回滚成功；删除后重新发布 → 值正确但 `root_status_clean` 为假，对已集成的 `write-design` 请求回滚得到 `failed`，错误含"根检出存在未提交变化"。证据：`test_restore_resume_completes` 后半（产品恢复后把 `status.json` 从集成线上摘掉再让 graph 重新发布，`_probe_rollback`）。

## 9. 对设计稿与后续卡片的修正建议

1. 设计稿 §8.4 第 2 行：`agents_dir_base` 改写为 `Path(新 program_ref).parent`，不是 `<run 根>/agents`；`agents/` 仍物化到 `<run 根>/agents`，由 YAML 的相对 `agents_dir` 解析到达。
2. 设计稿 §8.4 第 3 行改为"节点作用域工作区路径 `state.nodes[*].workspace_path`"；`variables.WORK_DIR` / `USER_PROMPT` 降为"存在才改写"。
3. 设计稿 §2.4 "七处"改为"八处"（上述两处对调）。
4. B1 的改键清单补 `scopes.scope_id`（根行）与 `scope_checkpoints` 四列的根标识；`checkpoint_id` 的唯一性已在内核解决：不把树根纳入 `checkpoint_id`（那会破坏 `node_history` 与 `driver/op` 里的既有引用），而是表增 `root_scope_id` 列并改复合主键（§5.2、§8 (e)）。同一实例可以并存两个节点 id 相同的 run。
5. B3 步 4 的顺序：建空私有仓 → `bundle verify` → `fetch refs/*:refs/*`（校验须在仓内）；`tree-config.json.root_dir` 与 `blob.work_dir` 必须是同一个字符串。
6. 恢复提交会推进集成线（多一个"重绑定 status"提交），各作用域的 `integration_base_commit` 仍是它的祖先，不影响回滚。

## 10. 安全与边界

恢复端点只接受回环请求；`source` 是本机路径；tar 条目拒绝 `..`、绝对路径与一切非普通文件（软链、硬链、设备等），清单 `files[].path` 另有相同的 Schema pattern 且路径唯一；`sessions.config_json` 的 `env_overrides`、`hooks` 不进归档；`.workflow-controller-inner-git/config` 含令牌形态时写进 `manifest.warnings`；环境差异（runner 版本、工具链、全局 skills）不在核对范围。

端点与命令（B4，Experimental）：

- `POST /api/v1/runs/restore`（`api/http/routes/runs_routes.py`）body `{source, work_dir?: {path, reset?}}`。处理顺序：回环检查（`request.client.host` 经 `ipaddress` 判定：127.0.0.0/8、`::1` 与 IPv4-mapped 形态放行；主机名与解析不了的值一律 403，`request.client` 缺失也 403）→ body 校验（`source` 须为非空绝对路径字符串——它由 daemon 而不是客户端解释；`work_dir` 须为对象，`path` 字符串、`reset` 布尔；不符 422）→ `RunAPI.restore_run`（`api/run_api.py`）→ 201 回执 `{run_id, parent_run_id, work_dir, warnings[], status}`。恢复在请求内同步完成（有限步、秒级；B3 的服务内部已把阻塞段与校验的 CPU 段放到线程），不入导出那样的异步任务表，也不是 202 + 轮询。错误映射：`RestoreIncompatibleError`（含 source 下找不到 `state.tar.gz`，以及步 5 驱动无法重建——本机没有该格式的驱动工厂、无快照可恢复、工厂 `restore` 失败，服务层把协调器的 `RuntimeError` 包进来并回滚）→ 422；`RestoreConflictError` / `RestoreWorkdirError` → 409；显式 `work_dir` 落进 run 数据根 → 422（与 `POST /runs` 同规则：`delete_run` 会连 run 根一起删）。错误体一律 `{"detail": "…"}`。
- `workflow-controller restore <目录> [--work-dir <dir>] [--reset] [--url http://127.0.0.1:<port>]`（`__main__.py`）：对运行中 daemon 上述端点的薄 HTTP 客户端——恢复必须写进运行中 daemon 的记录并由它登记运行时，命令不开第二个写记录的进程。只用标准库 `urllib`（不走代理：环境里的 `http_proxy` 会让请求绕道代理，连不上或请求行被改写，回环端点不需要代理）；默认地址 `http://127.0.0.1:18600` 取 `serve` 的默认端口（`DEFAULT_HTTP_API_PORT`）；相对路径在客户端一侧解析成绝对路径。stdout 恰好一行 JSON：成功 = 201 体，失败 = `{"error": {"status": <HTTP 状态码，连不上为 null>, "detail": "…"}}`；stderr 人类可读。退出码：0 成功 / 1 连不上 daemon / 2 用法错误 / 3 daemon 以其他状态拒绝（403、404、5xx）/ 4 不兼容（422）/ 5 冲突（409）。CLI 导入链不加载 `api.http`（`tests/architecture/test_kernel_cli_web_isolation.py`）。
