# Unity 功能开发简化版实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use checkbox syntax for tracking.

**Goal**　把简化版作为同项目的六步 SOP 上线，并切为默认入口。

**Architecture**　在现有分阶段任务内用工作流 ID 区分简化版。Worker 负责槽位、分支、提交、测试与合入。LoopForge 中继校验运行快照并复用现有交付签名。

**Tech stack**　Python、FastAPI、Git、Unity 2022.3.62f3、LoopForge Script 和 Approval。

**Spec**　[设计](../specs/2026-12-01-unity-feature-lite-design.md)

## 全局约束

- 工作流 ID 为 `unity-ai-development-feature-lite`，六个节点依次为 `prepare`、`design`、`implement`、`review`、`accept`、`merge`。
- `base_commit` 记录原始远端基线，`working_commit` 记录本地操作起点。测试与审批绑定实际 Git 树和候选提交。
- 复用本地部署的受保护凭据，Unity 测试在沙箱外运行。

## 审查重点

- 找不到与资产对应的历史元数据，或恢复会造成 GUID 冲突时，节点 1 阻塞。
- 阶段中断后，重试复用已记录提交或报告。
- PlayMode 独立范围和明确只有导入编译的计划可交付。
- OCR 要求修改、人工拒绝和工具故障分别走返工或原节点重试。
- 主线合入后重试恢复报告和槽位归还。

### Task 1: Git 基线和工作起点

**Files**　`git_workspace.py`、`tests/test_lite_git.py`。

**Interfaces**　`task_checkout(task) -> str` 取 `working_commit` 或 `base_commit`。`GitWorkspace.prepare(ctx, branch, *, repair_baseline=False)` 在简化模式允许先检出。`GitWorkspace.repair_baseline_asset_meta(ctx, commit) -> list[str]` 核对全部恢复项后写入，失败抛 `baseline_asset_metadata`。`confirm_checkpoint` 接受回执可选字段 `previous_remote`，空字符串表示尚未发布分支。

- [x] 加 Git 测试，覆盖可信历史恢复、无相同资产记录、重复 GUID、工作起点与差异基线分离。
- [x] 运行 `python -m unittest discover -s tests -p test_lite_git.py -v`，确认新契约缺失。
- [x] 复用旧元数据扫描规则，恢复可确认的原 GUID。快照、提交采用和远端比较使用各自起点。
- [x] 重跑 Git 与 Worker 回归，提交改动。

### Task 2: SuperPowers 方案

**Files**　`planning.py`、`codex_executor.py`、`tests/test_lite_planning.py`。

**Interfaces**　`investigate_lite(ctx) -> dict` 返回 `requirement_summary`、`spec`、`plan`、`acceptance_criteria`、`source_evidence`、`test_selection`、`manual_validation`、`baseline`。`validate_lite_test_selection(selection, allowed, manual_validation) -> None` 验证固定范围。`CodexExecutor.design_lite(ctx, briefing)` 只读加载 brainstorming 和 writing-plans。

- [x] 加规划测试，覆盖出处、白名单、仅 PlayMode、编译加人工验证，以及缺失关键输入。
- [x] 运行 `python -m unittest discover -s tests -p test_lite_planning.py -v`，确认规划入口缺失。
- [x] 实现简化版规划，记录可信技能证据。开发加载执行计划、调试和验收技能，与现有 TDD 和 Ponytail 共用。
- [x] 验证新旧规划路径，提交改动。

### Task 3: LoopForge 接入

**Files**　`integrations/loopforge/feature_client.py`、`planning_context.py`、`install_sops.py` 及相应测试。

**Interfaces**　任务使用 `workflow_mode="staged-feature"`，附加 `workflow_id`。准备作业使用 `prepare`，阶段输出包括 `task.prepared_commit` 和 `task.baseline`。设计使用 `plan`，结果在 `task.planning`，包含 `documents={"commit_sha": sha, "spec": {"path": ..., "sha256": ...}, "plan": {...}}`。节点 6 接续直合和 release，各用独立回执。

- [x] 加测试覆盖六步画布、默认预设保留、两个 Markdown 产物、签名和两类返工，以及已合并后继续归还。
- [x] 跑新接入测试，确认缺少简化版路由。
- [x] 分别识别六节点和七节点快照。复用 Worker 原作业、交付签名和 API，加入独立发布和切换默认的安装入口。
- [x] 验证新旧接入路径并提交。

### Task 4: Worker 阶段编排

**Files**　`development.py`、`worker.py`、`tests/test_lite_workflow.py`。

- [x] 用 API 测试验证准备、文档提交、编译后测试再发布候选、旧审批拒绝。运行 `python -m unittest discover -s tests -p test_lite_workflow.py -v`，预期旧版拒绝新字段。
- [x] 校验简化版工作流、池和直合的组合。复用 `prepare`、`plan`、`accept-plan`、`run`、`review`、`workflow-deliver` 和 `release`。
- [x] 持久化准备、修复和文档提交回执，隔离 Git 审查基线和本地操作起点。按冻结范围运行实际测试，通过后发布候选。要求 OCR Delegate，通过签名交付当前运行的对应候选。
- [x] 验证合并、归还、重入及旧模式，运行完整套件并提交。

### Task 5: 验收和上线

- [x] 跑完整 Worker 回归和独立代码审阅，修复阻塞问题。
- [x] 在隔离 Git 远端和 Unity 工程验证 EditMode、PlayMode、返工和合并冲突。
- [x] 更新兼容两种流程的 Worker、中继和可信技能包。核对 Worker 能力和目录池。
- [x] 发布六步 SOP，核对图和产物，验收通过后切换项目默认。确认原入口和其他预设可用。

## 上线结果

- 本机 Worker 和签名中继运行发布提交 `2a833d8`。
- `unity-ai-development-feature-lite` 已发布为第 2 版，并切换为项目默认。原功能交付保持第 24 版并可从预设选择。
- Windows 实机验收覆盖 EditMode、PlayMode、可自动解决的冲突和复验失败时阻止推送。原生 Codex 会话生成了设计与计划。两类返工及批准合入通过隔离 Worker API 验证。
- Linux 全量测试中的 14 项失败或错误均已在原提交复现。Windows 规划测试中缺少测试程序集的既有问题也已在原发布版本复现。
