# Retire Legacy Unity SOPs Implementation Plan

> **For agentic workers** Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task by task. Track the steps with checkboxes.

**Goal** 退役 UAD 的六个旧 SOP 及其专用 Worker 执行模式，完整交付两个简化版。

**Architecture** Worker 与签名中继沿用两个简化版的现有协议。安装器从已发布图或项目凭据初始化简化版。LoopForge 侧通过现有 API 发布和退役工作流。

**Tech Stack** Python、FastAPI、SQLite、Git、LoopForge API、Windows Unity。

**Spec** [退役 UAD 旧 Unity SOP](../specs/2026-12-03-retire-legacy-unity-sops-design.md)

## Global Constraints

- 在隔离 Git 工作树完成测试驱动的源码修改。每个任务验证通过后单独提交。
- 环境基线使用 Worker 仓库现有 Windows 虚拟环境。需要时将候选源树暂存到独立 Windows 目录，用同一解释器先跑当前工作树的测试基线，再执行候选测试。
- Unity EditMode / PlayMode 通过 `require_escalated` 在沙箱外执行，使用 `C:\UnityVersions\2022.3.62f3\Editor\Unity.exe`。
- 两个简化版继续使用现有的 `staged-feature` 模式、检查点、直接合并和签名协议。保留任务、日志、版本历史及池与槽位身份。发布范围为 UAD Worker 与其有效规划中继。
- 真实验收使用隔离 Unity 池和本地测试远端。部署和平台回退复用当前 SQLite 数据与作业收据。将备份与运行证据写到仓库外的受保护目录。

## Review Focus

- 升级数据库中的旧排队作业在分配槽位前终止，后续简化版按正常顺序获得槽位。
- 已经持有租约的历史简化版可按原分支和计划恢复，即使缺少新版本字段。
- 早期 Smoke 作业与日志仍可由通用接口和受保护的日志目录查询。
- 首次安装缺少旧 SOP 或遇到多组同名变量的凭据时，引用来源明确，预览与发布可复核。
- 中继在同一工作区收到旧图与简化版时，仅对合法简化版签名，并保持现有工件与审批绑定。

## Task 1 — Worker 准入、旧运行时和持久队列

**Files**

- `worker.py` 中的 `PlanningTaskRequest`、HTTP 路由、历史日志读取。
- `development.py` 中的任务执行、交付、作业终止和恢复。 `pool_scheduler.py` 中的队列分配。
- `planning.py`、`unity_executor.py`、`pull_requests.py`、`task_store.py` 中旧规划和交付专用代码及状态兼容。
- 删除旧操作脚本 `loopforge_smoke.py` 和 `scripts/approve-delivery.ps1`。
- `tests/test_lite_workflow.py`、`tests/test_pools.py`、`tests/test_mvp.py`、`tests/test_planning.py`、`tests/test_workflow.py`、`tests/test_workflow_approval.py`、`tests/test_storage_api.py`、`tests/test_delivery.py`。

**Interfaces**

- 复用 `lite_planning_profile(project_id, workflow_id)`。新任务必须带匹配的 profile、项目和 workflow ID，以及 `staged-feature`、`publish_checkpoints=true`、`direct-merge`。
- `DevelopmentWorker.create` 与 `workflow_deliver` 沿用现有任务和作业字段。保留 `workflow-deliver` 已签名批准的合并，以及 `cancel`、`recover`、`release`、查询、存储维护。
- 通过现有 Store 事务更新队列。完成退役的排队作业用 `status="cancelled"` 和 `failure_kind="workflow_retired"` 留存作业记录。

- [ ] 在现有 Lite 夹具中添加 `test_retired_creation_paths_reject_without_creating_tasks`。断言 `/jobs` 和无工作流身份的 `/api/v1/tasks` 创建返回 404，只有合法新 Lite 任务可入库。给同一合法请求测试缺字段、错误 profile 和跨项目 ID，断言 422。覆盖历史 `/api/v1/jobs/{id}` 和旧 Smoke 日志回读。
- [ ] 在 Worker 池夹具添加 `test_dispatch_retires_old_queue_before_assigning_lite`。插入旧队首作业和合法 Lite 作业，断言旧作业 `(status, failure_kind) == ("cancelled", "workflow_retired")`，旧任务没有新增租约，Lite 获得槽位。用带未完成历史 Lite 的 SQLite 状态跑已有命名、失败红灯和恢复测试，断言原任务 ID、分支和归还能力。
- [ ] 逐项运行新测试确认在当前实现失败。用 `python -B -m unittest discover -s tests -p test_lite_workflow.py -k test_retired_creation_paths_reject_without_creating_tasks` 及对应的 `test_pools.py` 用例，确认断言因旧入口或旧队列行为而失败。
- [ ] 收紧 `PlanningTaskRequest` 后退役旧创建、Smoke、非签名审批、提交和 MR 入口。保留 `/health` 的健康、占用和 Library 状态。旧任务继续接受通用查询与已有的安全恢复、取消和归还。历史 Smoke 日志使用现有安全路径和脱敏读取。对无活动任务的历史数据读取复用原来的处理。
- [ ] 用现有事务在 `PoolScheduler.dispatch` 分配槽位前关闭旧排队作业，为 `DevelopmentWorker.check_action` 和签名交付设置相同的 Lite 边界。保留 `Store._bind_pools` 的策略摘要输入、早期 Lite 回执和分支数据。旧 MR 配置沿用相同的规范化身份以兼容未完成任务。移除仅供旧图使用的规划、旧 Unity 启动分支、非签名交付和 MR 执行。
- [ ] 迁移仍验证共用行为的旧 API 测试，以 Lite 夹具覆盖 Git、许可证、鉴权、失败、重试、状态、恢复和归还。将旧执行端点测试改成拒绝契约。运行 `python -B -m unittest discover -s tests`，按后续任务负责的测试范围记录尚未迁移的客户端或安装用例，验证此任务拥有的 Worker 用例通过，再提交。

## Task 2 — 安装器独立安装与文档

**Files**

- `integrations/loopforge/install_sops.py`，包含图生成、预览、版本校验、凭据和项目默认绑定。
- `tests/test_sop_install.py`、`tests/test_planning_context.py` 的图夹具。
- `integrations/loopforge/README.md`、`README.md`、`docs/ACCEPTANCE.md` 的当前命令和验收说明。

**Interfaces**

- `feature_lite_workflow(target, worker_credential, context_credential, pool_id)` 构建六节点图。 `issue_fix_lite_workflow(target, source, pool_id)` 从已发布的功能简化版生成缺陷简化版。
- 安装入口保留 `--feature-lite`、`--issue-fix-lite`、`--preflight`、`--publish --expected-revision` 和功能简化版的 `--set-default`。首次安装按项目凭据变量集合挑选，并支持 `--worker-credential-id` 与 `--context-credential-id` 指定选择。
- 两个图沿用 `<project>-feature-lite` 和 `<project>-issue-fix-lite`。功能简化版首次安装以 `--sandbox-profile` 为准。现有定义使用其沙箱与凭据引用。

- [ ] 用当前安装器 API 夹具写 `test_feature_lite_first_install_does_not_fetch_retired_workflow`。以旧 `<project>-feature` 为 404 的新项目预览并发布，断言旧路由从未读取，Sandbox 及两个凭据引用与目标项目一致。写 `test_first_install_requires_explicit_ambiguous_credential`，在一组变量对应多个凭据时断言拒绝预览和写入，指定有效 ID 后可预览。运行新测试确认失败。
- [ ] 建立使用指定或唯一匹配凭据 ID 的安装流程。Worker 凭据为自定义类型，变量集合为 `UNITY_WORKER_URL` 与 `UNITY_WORKER_TOKEN`。上下文凭据为自定义类型，变量集合为 `UNITY_PLANNING_CONTEXT_TOKEN`。保留预检、候选预览比较、母版 revision、发布回读和并发保护。
- [ ] 退役旧安装模式与图生成器。更新现用文档为简化版安装、健康及池预检、隔离 Unity 编译、定向用例与签名交付。保留归档设计及验收记录。确保默认入口安装命令沿用项目其他有效预设。后续任务再收紧渲染器可接受的命令。
- [ ] 运行 `python -B -m unittest discover -s tests -p test_sop_install.py`、`python -B -m unittest discover -s tests` 和 `git diff --check`。复核所有退役 CLI 选项、首次安装的双 SOP 发布及写入前版本冲突行为，提交此任务。

## Task 3 — Lite 节点客户端与签名中继

**Files**

- `integrations/loopforge/worker_client.py`、`feature_client.py`、`planning_context.py`。
- `tests/test_loopforge.py`、`tests/test_planning_context.py`。

**Interfaces**

- `python integrations/loopforge/worker_client.py render <action>` 生成可独立运行的脚本，参数前缀保持 `SOP_ARGS = ...`。支持 `feature-prepare`、`feature-design`、`feature-implement`、`feature-review`、`feature-merge`。
- `feature_order(workflow, project_id)` 对两个正确六节点图返回 `("prepare", "design", "implement", "review", "accept", "merge")`，其他图返回空元组。
- `publish_workspace_contexts` 沿用既有工作区归属、TTL、工件和审批签名。保留 Worker 预检、操作员状态、恢复、释放和运行回收能力。

- [ ] 写入 `test_retired_commands_cannot_render_sop_nodes`，对旧 `plan`、`develop`、`feature-clarify`、`feature-mr`、`feature-delivery` 断言 CLI 拒绝。对五个 Lite 命令断言渲染内容可编译。添加 `test_relay_only_signs_lite_in_shared_workspace`，断言混入旧四步 Windows 图或七节点图时，签名记录只包含匹配的 Lite 容器，已验证的工件摘要不变。运行对应测试确认旧行为被检测到。
- [ ] 清除仅供旧执行图使用的命令与协议。保留两条 Lite 的候选验证、评审返工、审批签名、合并和幂等归还。移除 `run_context` 旧图回退路径，继续使用 `feature_context`、`reconcile_worker_tasks` 与当前操作回执。
- [ ] 运行 `python -B -m unittest discover -s tests -p test_loopforge.py` 和同样方式的 `test_planning_context.py`。验证人工复测、自动评审退回、审批失效、运行删除后归还、同一工作区 TTL 的既有断言，提交此任务。

## Task 4 — 真机验收、切换与 LoopForge 清理

**Files and operations**

- 沿用 `tests/windows_unity_acceptance.py` 的真实 Unity 与隔离 bare Git 夹具。将 `--direct-merge` 约束为搭配一个 Lite 模式和 `--ocr-exe`，保留编译与独立测试入口。
- 使用实际 UAD 的版本化 Worker 启动入口和生效的 systemd 签名中继配置。使用已有 LoopForge API 和安装器，证据写入仓库外。

- [ ] 用同一 Windows 虚拟环境建立对照。分别运行 `python -B tests/windows_unity_acceptance.py "C:\UnityVersions\2022.3.62f3\Editor\Unity.exe" --direct-merge --feature-lite --ocr-exe <已安装OCR>` 和 `--issue-fix-lite` 版本。对比切换前后编译、EditMode、PlayMode、候选 Git 树、审批提交、实际远端和槽位归还。
- [ ] 通过隔离 LoopForge 项目和可达的候选 Worker，用安装器发布两条真实节点图并从 `POST /api/runs` 以两个已发布 workflow ID 发起运行。使用签名审批将通过验证的提交合入隔离目标，断言 LoopForge 运行成功，Worker 已归还。核对缺陷复现红灯及修复绿灯。记录两条运行 ID、测试 XML 和远端回执。
- [ ] 只读核对 UAD 的当前定义、预设、定时任务、未关闭 Issue、其他工作流引用和非终态运行。确认 Worker 旧队列、当前 Lite 租约、正在执行 Unity 作业与 permit 状态，记录失败任务证据。备份 8 个定义、项目绑定和当前服务发布入口。核对定义及默认项，隔离测试有阻断时优先修复和复验。
- [ ] 在正常停机检查通过后部署候选 Worker 与中继。核对健康、池与新旧 Lite 协议，再用安装器为两个现有 ID 分别进行预检、预览、带 revision 的发布和回读，随后在隔离项目复核有效服务。遇到回退时用原有服务版本、定义及当前状态库复原。
- [ ] 通过 `PUT /api/projects` 移除只绑定旧 SOP 的 `feature`、`ui`、`product` 三个预设，保持 `feature-lite` 默认。在重新核对引用和 revision 后，调用 `DELETE /api/workflows/{id}` 清理设计列出的六条定义，父 SOP 先于子 SOP。对依赖尚存的定义等依赖解除后再退役。
- [ ] 刷新 UAD 项目工作流查询并仅计其专属定义，断言 `unity-ai-development-feature-lite` 和 `unity-ai-development-issue-fix-lite` 均已发布，其他六个 ID 的定义查询为 404。核对旧运行快照和工作日志仍可读，验证两条简化版端到端证据并核对当前槽位。对已通过审查的源码在指定 Worker 仓库做本地快进集成，记录运行和提交信息。
