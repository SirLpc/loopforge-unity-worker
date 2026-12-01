# Unity Bug Fix Lite Implementation Plan

> **For agentic workers** Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal** 让同一个 Unity Requirement Bot 将缺陷交给六步「Unity 缺陷修复简化版」，用 Superpowers 调查根因，以可复验的证据完成修复和交付。

**Architecture** Windows Worker、项目安装器和签名中继共同识别项目专属的 Bug SOP，复用功能简化版的六个节点和租约。Worker 为 Bug 计划加载系统化调试并校验复现方法，自动化回归沿用现有的先红后绿，人工复测通过现有审批记录和合并检查绑定到候选。

**Tech Stack** Python、FastAPI、Pydantic、Git、LoopForge 项目 API、Unity 2022.3.62f3、OCR Delegate。

**Spec** [Unity 缺陷修复简化版设计](../specs/2026-12-01-unity-bug-fix-lite-design.md)

## Global Constraints

- Worker 实现以 `52ee356` 为基线。沿用该提交的隔离红灯复验，保留原测试名、已批准范围和预期失败断言。
- Bug SOP ID 为 `<project>-issue-fix-lite`，显示名为「Unity 缺陷修复简化版」，分类为 `repair`，规划类型为 `issue-fix`。运行阶段为 `prepare → design → implement → review → accept → merge`。
- 功能简化版是项目默认。Bug 入口复用现有项目角色、明确的工作项绑定及派发确认。
- Worker 保持同一槽位、任务分支、签名与审批证据链。实现、发布和部署材料留在 Unity Worker 的私有接入中，凭据及部署专用配置留在已有受保护位置。
- Unity EditMode 和 PlayMode 使用 `C:\UnityVersions\2022.3.62f3\Editor\Unity.exe`，通过沙箱外的命令执行。端到端测试使用隔离工程及临时 Git 远端。

## Review Focus

- 同项目另一条 SOP 的产物、审批或签名身份不能推进 Bug 任务。任务 1、3 覆盖。
- 自动化计划漏设先测标记，或指定不存在、禁用的夹具时，在规划阶段返回可处理的错误。任务 2 覆盖。
- 合法返工可以纠正用例源码，原失败断言必须在原基线重新失败。轮询、编译和测试基础设施故障不增加修复失败计数。任务 2 覆盖。
- 现场复测依赖当前候选的内容。审批缺少本轮复测记录或主线合并候选变化时保留任务并待人工处理。任务 3 覆盖。
- 初次发布、重复发布和已有 TAPD 缺陷默认选中功能版时，Bug ID 始终明确且只运行一次对应 SOP。任务 4、5 覆盖。

---

### Task 1 · 接入受信的 Bug SOP 身份

**Files** `worker.py`、`development.py`、`integrations/loopforge/worker_client.py`、`integrations/loopforge/feature_client.py`、`integrations/loopforge/planning_context.py`。测试在 `tests/test_lite_workflow.py`、`tests/test_loopforge.py` 和 `tests/test_planning_context.py`。

**Interfaces** `lite_planning_profile(project_id: str | None, workflow_id: str | None) -> str | None` 放在已打包的 `worker_client.py` 公共段，分别将两个同项目 Lite ID 映射到 `feature`、`issue-fix`。常量 `BUG_LITE_SUFFIX = "issue-fix-lite"` 同处定义。`PlanningTaskRequest`、签名中继、脚本和 Worker 交付检查共用该判定。

- [ ] 添加 `test_bug_lite_worker_admission_binds_profile_to_workflow`、`test_bug_lite_script_uses_lite_resume_and_profile`、`test_bug_lite_context_accepts_only_its_project_and_frozen_graph`，复用现有 Worker、脚本和中继测试夹具。断言同项目的 Bug 申请成功，两个 Lite 的错误规划类型、跨项目 ID、错别字及缺少直合检查点时失败。断言 Bug 脚本使用 `reconnect_seconds=90`、`detach_on_timeout=True`，重试恢复同一作业，显式取消使用原 `after_job`。中继接受包含六个预期节点和固定同意文案的 Bug 图，拒绝其他图。
~~~python
self.assertEqual(lite_planning_profile("game", "game-feature-lite"), "feature")
self.assertEqual(lite_planning_profile("game", "game-issue-fix-lite"), "issue-fix")
self.assertIsNone(lite_planning_profile("game", "other-issue-fix-lite"))
self.assertEqual(self.create(workflow_id="game-issue-fix-lite", planning_profile="issue-fix").status_code, 202)
self.assertEqual(self.create(workflow_id="game-issue-fix-lite", planning_profile="feature").status_code, 422)
~~~

- [ ] 运行 `python -m unittest discover -s tests -p test_lite_workflow.py -k bug_lite_worker_admission`，以及 `test_loopforge.py`、`test_planning_context.py` 各自的 `-k bug_lite`。预期旧代码在 Bug ID 测试上失败。
- [ ] 实现共同 ID 判定。`PlanningTaskRequest.staged_feature_requires_project` 在新 Bug ID 上要求现有的 `staged-feature`、`issue-fix`、检查点和 `direct-merge`。保留旧 `issue-fix` 的提前规划请求和旧功能交付。`FeatureStage` 及 `feature_main` 由共同判定启用现有 Lite 逻辑。`feature_order` 识别两条 Lite 并保留图和门禁校验。`workflow_delivery_action` 校验存储的项目、工作流和规划类型，沿用当前候选签名校验。
- [ ] 以 `python -m unittest discover -s tests -p test_loopforge.py`、`test_planning_context.py`、`test_lite_workflow.py` 分别运行三个模块。在已有可用的本地 TestClient 环境运行。预期三个模块通过。
- [ ] 提交 Task 1 的代码和测试。

### Task 2 · 调查、最小修复和回归证据

**Files** `planning.py`、`codex_executor.py`、`development.py`、`unity_executor.py`、`unity_tdd.py`、`integrations/loopforge/feature_client.py`。测试在 `tests/test_lite_planning.py` 和 `tests/test_lite_workflow.py`。

**Interfaces** `BugReproduction` 包含 `method: Literal["test", "manual"]`、`expected`、`actual`、非空 `steps`、`hypothesis` 和 `evidence`。`BugLitePlanResult(LitePlanResult)` 增加 `reproduction: BugReproduction | None`。计划产物字段 `reproduction` 与现有 `plan_digest` 一起冻结。审核输入读取 Worker 当前计划、红灯及实际测试结果。Worker 保存 `bug_failed_candidates: list[str]`，每项为一个具名原缺陷断言失败的候选 Git 树。

- [ ] 添加 `test_bug_lite_plan_loads_debugging_and_requires_a_reproduction_method` 和 `test_bug_lite_plan_requires_red_for_automated_reproduction`。断言设计使用已安装 `systematic-debugging/SKILL.md` 的 SHA-256 摘要，问题项可进入 `planning_input_required`，完整计划缺证据失败，`method="test"` 需要 `test_before_implementation=True` 和现有可运行范围，`method="manual"` 需要实际复测步骤和原因。功能规划保留可选的先测标记。
- [ ] 添加 `test_bug_lite_revalidates_the_same_cases_after_fixture_correction` 和 `test_bug_lite_stops_after_three_verified_failed_repairs`。断言同一具名断言从原基线失败到候选通过，符合现有规则的测试源修正可在隔离基线重新取证。三个不同候选的原缺陷断言持续失败后进入人工调查，重复报告、编译失败和普通验证故障不增加计数。
~~~python
self.assertEqual(plan["reproduction"]["method"], "test")
self.assertTrue(plan["test_before_implementation"])
self.assertEqual(proof["cases"], original_proof["cases"])
self.assertEqual(after_third_failure["failure_kind"], "bug_investigation_required")
~~~

- [ ] 对 `test_lite_planning.py` 和 `test_lite_workflow.py` 分别运行 `python -m unittest discover -s tests -p <模块文件> -k bug_lite`，预期前置证据及失败上限用例先失败。
- [ ] 在 `CodexExecutor.design_lite(ctx, briefing)` 按受信类型选择 schema 和技能。Bug 追加已配置的 `systematic-debugging/SKILL.md`，提示注明实际表现、正常路径、一次假设和需观测的值。`investigate_lite(ctx)` 验证复现类型与原有先测范围，保持 `planning_input_required` 到设计节点的重试。`DevelopmentWorker.brief(task)` 传递复现证据给修复和 OCR，`FeatureStage.design` 将结构化证据及原始、准备后的 SHA 纳入原产物。
- [ ] 在现有回归失败路径保存可审计的失败候选。`read_test_results` 产生已选回归用例的具名断言失败证据。Worker 仅在 `method="test"`、候选有修复改动且失败对应原具名断言时记录候选 Git 树，每个树只记一次。第三次给出 `bug_investigation_required`，保留证据及租约。自动修正提示先读取最新日志并重新验证根因。人工复测仍复现时，在既有退回理由记录具体证据并按同样的调查节奏处理。`prepare_red`、`revalidate_red` 及绿灯检查沿用最新 Lite 实现。
- [ ] 运行 `python -m unittest discover -s tests -p test_lite_planning.py` 和 `python -m unittest discover -s tests -p test_lite_workflow.py`。预期新增用例及 `52ee356` 的隔离复验用例通过。
- [ ] 提交 Task 2 的代码和测试。

### Task 3 · 将人工复测绑定到实际交付

**Files** `integrations/loopforge/planning_context.py`、`integrations/loopforge/feature_client.py`、`development.py`。测试在 `tests/test_planning_context.py` 和 `tests/test_lite_workflow.py`。

**Interfaces** `feature_context` 从当前设计产物读取 `reproduction.method`，从当前 `accept` 决策产物读取人类复测说明。`verify_merge(ctx, candidate)` 复用签名中的 `revision` 作为已经验收的树。

- [ ] 添加 `test_manual_bug_approval_requires_a_current_retest_note`。断言人工 Bug 的普通批准文本不足以签发交付授权，当前审批尝试的说明包含实际复测场景和结果后签发。自动化 Bug 和已有功能审批按现行方式校验。
- [ ] 添加 `test_manual_bug_changed_merge_tree_never_reaches_push`。在临时远端验证自动化 Bug 的变化候选可运行同一组回归，人工 Bug 的匹配文件树可交付，变化候选进入阻塞且远端主线未被 Worker 更新。核对合并作业和原验收 SHA 仍可查。
~~~python
self.assertEqual(merge_job["failure_kind"], "manual_retest_required")
self.assertEqual(git(self.remote, "rev-parse", "refs/heads/main"), target_before_merge)
~~~

- [ ] 对 `test_planning_context.py` 和 `test_lite_workflow.py` 分别运行 `python -m unittest discover -s tests -p <模块文件> -k manual_bug`，预期旧签名及合并路径未返回人工阻塞。
- [ ] `FeatureStage.review` 在现有 `test-report.md` 显示需复测场景和审批说明要求。`feature_context` 只对人工 Bug 要求本次 `decision.md` 中已有 `人工补充上下文` 段落为直接签发的依据，同时保留当前决定摘要和测试产物绑定。`verify_merge` 对人工 Bug 的变化树报告 `manual_retest_required`，包含获批与候选树和候选提交，使用现有阻塞和接手路径。
- [ ] 运行 `python -m unittest discover -s tests -p test_planning_context.py` 与 `python -m unittest discover -s tests -p test_lite_workflow.py`。预期审批、候选变化和回放用例通过。
- [ ] 提交 Task 3 的代码和测试。

### Task 4 · 生成和发布独立 SOP

**Files** `integrations/loopforge/install_sops.py`、`development.py`、`integrations/loopforge/README.md`。测试在 `tests/test_sop_install.py`。

**Interfaces** 在现有安装器增加 `--issue-fix-lite`，使用同一预览、`--publish --expected-revision` 和 `--preflight` 流程。Worker 能力名为 `staged-issue-fix-lite`。

- [ ] 添加 `test_issue_fix_lite_preview_and_publish_use_current_feature_lite_as_source` 和 `test_issue_fix_lite_rejects_stale_source_or_incompatible_worker`。断言源图来自已发布的同项目功能简化版，Bug 节点顺序、重试、退回、审批文案和产物同源。目标名称、ID、分类和脚本属于 Bug 版，角色和项目默认设置保持原值。Worker 无新能力、母版 revision/池配置改变、Bug ID 被其他资产占用时拒绝写入。
~~~python
self.assertEqual(bug["id"], "game-issue-fix-lite")
self.assertEqual(bug["sopLane"], "repair")
self.assertEqual([n["id"] for n in bug["nodes"]], [n["id"] for n in source["nodes"]])
self.assertEqual(bug["edges"], source["edges"])
self.assertEqual(project_after["workflowId"], "game-feature-lite")
~~~

- [ ] 运行 `python -m unittest discover -s tests -p test_sop_install.py -k issue_fix_lite`，预期新增模式和预检测试失败。
- [ ] 给 `install_staged_feature` 增加 `issue_fix_lite: bool = False`。该模式验证已发布母版的图、沙箱、项目及凭据引用，沿用现有 Worker 预检、备份和版本比较。用现有 `render` 为复制的五个脚本节点重新打包客户端，保留母版的有效参数和节点设置。将母版 revision 包含在预览中，写入前重读母版和目标。发布新 Bug ID 后回读核对，目标已发布且内容匹配时回读复用该记录。
- [ ] Worker 在 Lite、OCR 和技能资源预检通过时报告 `staged-issue-fix-lite`。在私有安装说明中记录新模式、验收和回退。
- [ ] 重跑 `test_sop_install.py`，预期新旧安装、重复发布与失败路径通过。
- [ ] 提交 Task 4 的代码、测试和说明。

### Task 5 · 六步验收和 Bot 接入

**Files** `tests/windows_unity_acceptance.py`。沿用本地 Worker 发布、签名中继及安装器。Bot 是项目现有的 `Requirement Bot · Unity` 角色，正常确认和派发继续使用 Main Bot。

**Interfaces** Windows 验收在现有脚本新增 `--issue-fix-lite`，配合 `--direct-merge --ocr-exe`。项目入口通过既有工作项 API 的 `workflowId` 明确选择项目的 Bug ID，纯报障按现有机制先保存。

- [ ] 扩展临时工程验收，向已存在的测试程序集加入能重复触发的行为错误。验证同一个 NUnit 用例的 XML 在原基线上含预期失败断言，在修复候选上通过。校对 `UnityExecutor` 的测试替身和验收适配器都使用传入的 `cwd`。验证独立审查、批准证据、提交合入临时远端和释放槽位。
- [ ] 执行 `python -m unittest discover -s tests`，核对相关 Worker、客户端、中继、安装器和旧工作流。之后用沙箱外的 Windows 命令执行 `python tests/windows_unity_acceptance.py "C:\UnityVersions\2022.3.62f3\Editor\Unity.exe" --direct-merge --issue-fix-lite --ocr-exe "$UNITY_OCR_EXE"`。使用已安装 OCR 路径，保留退出状态及真实编译、测试与 Git 回执。
- [ ] 提交验收用例。
- [ ] 在隔离 LoopForge 项目和测试池中预览、发布并运行 Bug SOP。验收两条 Lite 的审批隔离、从设计补资料和再跑同一作业。隔离验收后按已有本地发布方式升级 Worker 和中继，核对新能力和现有运行的租约状态，再使用安装器预览和发布项目的 Bug 版。
- [ ] 读取该项目中唯一同名角色的完整定义并在受保护的本地目录备份。把 Bug 澄清与交接补进现有角色提示。用户报告已有行为异常或提供缺陷记录时调查 Bug。新增行为走功能澄清，类型未定时一次追问最影响分流的信息。核对相同角色 ID、项目、技能、工具权限和功能引导。已有缺陷先查关联工作项，未导入的 TAPD 走现有导入。记录预期、实际、复现条件和证据。纯登记的新本地缺陷用 `kind=issue` 和 `sopMode=none` 保存，避免被定时拾取。Main Bot 在明确修复授权后于建单、导入或派发指定 Bug 版 `workflowId`，已有活动运行提供现有继续入口。发布前重读角色确认没有竞争修改，更新后回读核对。
- [ ] 通过同一入口验证功能需求、只登记、明确启动的新 Bug、已有 TAPD Bug 和信息不足五个场景。预期登记只产生一张工作项，明确启动后创建的 run 指向新 Bug 版，已有单和运行按原身份接续，功能版为项目默认。验收记录只保存真实结果和必要标识。需要回退入口时用备份恢复角色提示，已创建的运行继续使用冻结的定义。
