# mini-registry：registry 工作流的确定性镜像

镜像 cannbot registry 的算子开发流程（`ops-registry-invoke` 的 `dsl-op-develop.yaml`）的
**结构与内容**——skills 经 `$SKILLS` 引用、CP1–CP3 门、分支子图、agents——但 10 个节点全是
确定性的 bash + 脚本验收，只用 Python 3 标准库，不依赖模型与网络。

它是导出/恢复实验的共同载体：axcor 侧的恢复对照实验、run 平面端到端，以及本机双 daemon
的跨机续跑实验（手工步骤见下文）都跑这一个工作流。

## 目录布局与 `$SKILLS`

布局对应 cannbot 的 plugin_root。graph 把入口 yaml 的绝对路径发布到
`<work_dir>/.workflow/status.json`，registry 工作流据此推导
`$SKILLS = realpath(status.json["workflow"]).parents[2]`，本目录让这一推导正好落在 `skills/`：

```text
examples/mini-registry/                       ← plugin_root
├── agents/                                   ← agents_dir: ../../../agents（相对 workflows/）
│   ├── mini-architect.md
│   └── mini-reviewer.md
└── skills/                                   ← $SKILLS = realpath(入口 yaml).parents[2]
    ├── mini-registry-invoke/                 ← 入口 skill（parents[1]）
    │   ├── skills.json                       ← cannbot 约定的依赖清单：skills.native 列出三个兄弟 skill
    │   ├── workflows/mini-op-develop.yaml    ← 入口（parents[0]）
    │   └── scripts/check_design.py           ← CP 校验器：env / design / review
    ├── mini-build-system/{SKILL.md, scripts/build.py}
    ├── mini-blackbox-tester/{SKILL.md, scripts/run_cases.py}
    └── mini-design-template/{SKILL.md, templates/design.md}
```

兄弟 skills 都在入口 yaml 所在目录（冻结程序目录 `workflows/`）之外，只经 `$SKILLS` 到达——
换机器恢复时 `program_ref` 必须指到一个"上一级有兄弟 skills"的位置，否则节点找不到脚本。

## 工作流（`mini-op-develop.yaml`）

| 节点 | 做什么 | 门 |
|---|---|---|
| `preflight` | 核对 `status.json` 在位，`check_design.py env` 把 `$SKILLS` 解析结果写进 `env.json` | 重新推导一遍，与 `env.json` 逐字节一致 |
| `write-requirements` | 写 `requirements/spec.md` | 非空 |
| `write-design` | 用 `mini-design-template` 渲染 `design/DESIGN.md`，写 `design/design.json`（`branch_count: 3`） | **CP1** `check_design.py design` |
| `cp1-hold` | 等根检出出现 `.workflow/release/cp2`，上限 5 分钟 | 文件在 |
| `gen-branches` | generator：按 `branch_count` 写子图 `build-branch-b0…`，各跑 `mini-build-system` | 子图文件在 |
| `merge-branches` | 合并分支产物到 `op/op.txt`，`op/build.json` 记录 `$SKILLS` | 行数 == `branch_count` |
| `gen-golden` | 从 `design.json` 独立重算 `tests/golden.json` | 文件在 |
| `run-blackbox` | `mini-blackbox-tester` 逐行核对，写 `tests/report.json` | **CP2** `failed == 0` |
| `code-review` | 写 `review/review.md` | **CP3** `check_design.py review` |
| `deliver` | 拷贝到 `dist/`，写 `dist/manifest.json`（逐文件 sha256） | manifest 列全且 sha 相符 |

几点与 axcor 实际行为对齐的约定：

- **两个 WORK_DIR**：`$WORK_DIR` 是环境变量，指节点自己的作用域工作区（`traceback.enabled`
  开启后每个节点在自己的工作区里跑）；`{{WORK_DIR}}` 是模板变量，指 run 的根检出。评审者放行
  （`touch` 放行文件）、改设计都在根检出，所以 `cp1-hold` 看的是 `{{WORK_DIR}}`。
- **子图节点 id 不含 `/`**：graph 按 `node=<id>/<相位>` 关联回执，含斜杠的 id 收不到建区结果，
  节点会一直挂着。卡片里的 `build-branch/b0` 因此写成 `build-branch-b0`。
- **`status.json` 只在某个节点字面提到它时才发布**（建驱动时静态判定），`preflight` 负责提到。
- **确定性**：产物不含时间戳与随机数；同一机器上两次运行的 `dist/` 逐字节相同。`op/build.json`、
  `op/branches/*.json`、`env.json` 含绝对路径或本机 Python 版本，跨机器会不同；其余产物逐字节
  相同。前两者记录的 `skills_root` / `script` 就是"$SKILLS 实际解析到哪里"，这是跨机实验要看的证据。

## 单机自测

```bash
uv run pytest -q packages/plugins/graph/tests/test_mini_registry_baseline.py
```

两条用例，直接从仓内入口 yaml 起 run（真 git、假会话）：

1. 全程跑到尾，断言 `$SKILLS` 落到 `examples/mini-registry/skills/`、CP 门放行、
   `dist/manifest.json` 15 个文件列全；再跑一次，`dist/` 逐文件 sha256 相同。
2. 原地回滚对照：`gen-branches` 通过后暂停 → 回滚 `cp1-hold` + `gen-branches` → 在根检出把
   `branch_count` 改成 2（`DESIGN.md` 与 `design.json` 一起改）→ 续跑 → `op/op.txt` 2 行、
   子图只剩 2 个分支、`dist/` 13 个文件。

回滚须连 `cp1-hold` 一起，而且改动只能在回退之后做：根检出有未提交变化时拒绝回退；新建的
作用域工作区从集成线头检出，根检出的改动只有经下一次集成才上线，`cp1-hold` 是 `gen-branches`
之前的那次集成。已完成的 run 不能直接回滚（重开会立刻再完成），回滚要在暂停态做。

## 跨机实验手工步骤（占位，X1 填）

本机起两个 daemon 当 A / B：A 有夹具，B 没有、`HOME` 为空、`work_dir` 不同。A 跑到 CP1 暂停
→ `export {with_state: true}` → B `restore` → 放行 → `resume`；回滚一段按单机自测的顺序：
暂停态 → 回滚 `cp1-hold` + `gen-branches` → 再改 `design.json` 与 `DESIGN.md` 里的 `branch_count`
→ `resume`。逐步断言留待 X1 补齐。已知的坑：

- `status.json` 随基线进入工作区，里面是 A 的绝对路径；B 上重建驱动时 graph 会重新发布它，
  与旧值冲突会报"已属于其他工作流或运行"，恢复服务得先处理。
- 冻结程序目录是入口 yaml 所在的 `workflows/`，不含 `skills.json`；按 `program/skills.json`
  判断"要不要带 `definition/`"的规则需要另找标记。
- 回滚对照要比 `dist/` 时，含绝对路径的那几个文件是预期的跨机差异。
