# Unity Git Naming Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**目标** 在 Unity 功能交付的 Git 分支和提交历史中展示简短的任务内容。

**架构** Workspace 先用现有任务分支准备基线。Worker 复用需求定型生成 Git 标题和英文摘要，持久化后重命名本地分支。LoopForge 中继从现有需求定型产物取得冻结分支，Worker 按同一标题创建检查点和合入提交。

**技术栈** Python、Pydantic、SQLite、Git、pypinyin、Codex、LoopForge。

**设计** [Unity 功能交付的 Git 命名设计](../specs/2026-11-28-readable-unity-git-names-design.md)

## 全局约束

- 分支摘要最多 48 个 ASCII 字符，只含小写字母、数字和单连字符。最终分支保留 `ai/task-` 前缀和不带连字符的完整 32 位任务 UUID。
- 中文标题限制为 60 个字符，折叠空白并去掉控制字符，缺失时取需求首个有效行。回退使用无声调拼音和 `unity-change`。
- 新命名仅用于新建的分阶段功能任务。旧任务持久化的分支、Git 历史、已发布 SOP 节点、签名声明和提交 SHA 的用途保持现状。
- 先部署兼容的新中继，再部署 Worker。Git 验证使用独立临时远端。协调 Worker 重启时沿用部署的停机和租约流程。

## 评审重点

- 旧产物缺少 `git_branch` 时仍可验收，见任务 1。
- 同一任务 UUID 下伪造另一个分支时，上下文中继拒签，见任务 1。
- Worker 写入命名意图前后或 Git 重命名后中断，恢复沿用相同分支。目标名被已有本地引用占用时保留该引用，见任务 2。
- 标题为空、过长、含 Markdown、控制字符或已知凭据时，Git 名称仍为有效单行，见任务 2。
- 人工返工、丢失推送响应或直接合入候选恢复，仍指向原有任务分支和固定 SHA，见任务 3。

### Task 1 — 分支校验与旧产物兼容

**文件** 新建 `git_naming.py`，修改 `integrations/loopforge/planning_context.py`，测试使用 `tests/test_planning_context.py`。

**接口** `legacy_task_branch(task_id: str) -> str` 返回 `ai/task-<uuidhex>`。`valid_task_branch(branch: object, task_id: object) -> bool` 校验旧式和带摘要的分支，并要求实际 UUID 匹配。中继读取 `record["clarification"]["git_branch"]` 作为可省略的字符串。

- [ ] 在 `FeatureContextTests` 现有直合产物夹具中增加新式分支用例。对 `ai/task-fix-pause-menu-focus-<uuidhex>` 断言可生成 `commit_sha` 与测试一致的批准声明。替换实现、评审、测试中的分支为同 UUID 的另一个摘要时断言 `ContextError`。断言其它 UUID、非法分支、显式 `null` 被拒绝，原分支且省略 `git_branch` 仍可签名。
- [ ] 运行 `python -m unittest discover -s tests -p test_planning_context.py -v`，确认新命名用例因旧分支约定而失败。
- [ ] 实现两个校验函数，在需求定型产物处决定预期分支。实现检查点必须精确匹配此值。沿用现有产物范围、测试摘要和签名声明校验逻辑。模块导入只用标准库，供中继先行升级。
- [ ] 重跑中继测试，确认旧产物和新产物测试均通过后提交。

### Task 2 — 生成并冻结分支和标题

**文件** 修改 `git_naming.py`、`planning.py`、`development.py`、`git_workspace.py`、`direct_merge.py`、`requirements.txt`，测试使用 `tests/test_planning.py`、`tests/test_workflow_approval.py`、`tests/test_direct_merge.py` 和新建的 `tests/test_git_naming.py`。

**接口** `task_git_names(task_id: str, requirement: str, title: str, slug: str) -> tuple[str, str]` 返回已清理的 `(title, branch)`。现有 `ClarificationResult` 可省略 `git_title` 和 `git_slug`。`GitWorkspace.rename_task_branch(ctx, source: str, destination: str, base: str) -> None` 在原基线提交上确认或完成本地分支重命名。任务字段 `git_naming_version=1` 标记新命名，`pending_git_clarification` 保存未完成切换的定型结果。最终 `clarification` 包含 `git_title` 和 `git_branch`，由现有节点转发。

- [ ] 写单元测试断言模型输出 `修复暂停菜单焦点` 和 `fix-pause-menu-focus` 生成设计中的框架。增设同摘要两个 UUID、48 字符限制、60 字符限制、无效模型字段的无声调拼音回退、纯符号回退 `unity-change`、多行输入和控制字符的用例。沿用匹配配置凭据的 fixture 断言没有凭据进入 Git 元数据。
- [ ] 在 `PlanningTests` 用本地 Git 检查定型后 `task_branch == clarification["git_branch"] == git(project, "branch", "--show-current")`。在重命名前和重命名后注入失败，断言已保存名称可复用、成功前不能开始方案节点、基线不变。测试当前分支意外变化及目标分支预已存在时拒绝覆盖。通过旧任务夹具断言原格式保留。
- [ ] 增加新分支推送和直合 pin 用例。断言推送绑定到任务自己的 UUID，两个摘要不会改变同一个任务冻结的分支。新式分支仍使用 `refs/unity-worker/direct-merge/task-<uuidhex>`，旧任务可恢复原 pin。
- [ ] 分别运行 `python -m unittest discover -s tests -p 'test_git_naming.py' -v`、`python -m unittest discover -s tests -p test_planning.py -v`、`python -m unittest discover -s tests -p test_workflow_approval.py -v` 和 `python -m unittest discover -s tests -p test_direct_merge.py -v`，看到新用例失败后再实现。
- [ ] 实现名称清理和回退，Worker 仅在需要拼音时调用 `pypinyin.lazy_pinyin`。把命名字段加入现有定型提示和结果模型。先对需要发布的数据脱敏，再清理和持久化。
- [ ] 在新分阶段功能任务中标记命名版本。完成定型后保存命名意图，再使用 Git 重命名，验证 HEAD、干净状态、基线以及源和目标引用。重复操作只接受已经完成的同一个重命名。Worker 保存最终 `task_branch`，随成功作业公布 `clarification` 并删除待完成字段。沿用原有未完成定型时的方案门禁。
- [ ] 工作分支推送和直合入口使用共享分支校验，检查任务 UUID 及已冻结分支，保留远端和目标分支保护。直合 pin 只依赖 UUID，继续支持原引用和合入恢复。
- [ ] 重跑四组测试，再运行 `python -m unittest discover -s tests -p test_workspace.py -v`。通过后提交。

### Task 3 — 实现检查点和主线提交标题

**文件** 修改 `git_naming.py`、`development.py`、`direct_merge.py`，测试使用 `tests/test_workflow_approval.py` 与 `tests/test_direct_merge.py`。

**接口** `task_commit_message(task: dict, action: str, *, attempt: int | None = None) -> str | None` 返回带 `实现：` 或 `合入：` 的标题及含任务 UUID、可选实现轮次的正文。无新标题时交给调用者的原消息。

- [ ] 扩展本地 Git 的检查点及直合测试。在普通实现、二次实现、直合及冲突直合后用 `git log -1 --format=%s` 检查精确中文标题。用 `%b` 检查任务 ID 和检查点轮次。补测显式提交信息仍具有优先权以及旧任务保持旧标题。
- [ ] 扩展现有重复编译、丢失推送回执和合入恢复用例。断言重试用已记录的 SHA，标题和正文保持初次生成时的内容。
- [ ] 运行 `python -m unittest discover -s tests -p test_workflow_approval.py -v` 和 `python -m unittest discover -s tests -p test_direct_merge.py -v`，确认新断言失败。
- [ ] 在三个提交入口使用任务标题。普通交付先用显式消息，检查点和合入候选继续用当前的 Git 创建提交方式和既有恢复记录。合入冲突路径从核验过的任务记录取标题。
- [ ] 重跑两个测试模块，确认旧任务和新任务均可交付后提交。

### Task 4 — 回归与部署验证

**文件** 在 `integrations/loopforge/README.md` 补充实际切换顺序和 Git 示例。

- [ ] 在独立副本的虚拟环境安装 `requirements-dev.txt`，执行 `python -m unittest discover -s tests -v` 和 `git diff --check`。记录运行数、失败和平台特有的跳过项。
- [ ] 用测试 Worker 和独立 bare 远端执行定型、编译检查点、测试、人工验收后直接合入的入口，使用 `git for-each-ref` 和 `git log` 对照最终分支、标题和两个父提交。Windows Unity EditMode/PlayMode 验收如运行，使用指定的 Unity 2022.3.62f3 路径在沙箱外执行。
- [ ] 核对当前部署位置及活动作业，先更新兼容中继，再更新 Worker 和依赖。仅在已有部署入口可用且活动作业允许重启时切换。通过 Worker 健康状态和 LoopForge 只读回查确认部署版本及已发布流程。用隔离测试远端记录实际验收结果。
