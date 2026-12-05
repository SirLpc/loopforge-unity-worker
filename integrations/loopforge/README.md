# LoopForge Unity SOP 接入

在同一项目发布「Unity 功能开发简化版」和「Unity 缺陷修复简化版」。两者使用同一个 Windows Worker 命名池和六节点画布。项目默认入口选功能简化版，Requirement Bot 的缺陷交接显式选缺陷简化版。

[跨机器部署手册](../../docs/LOOPFORGE-DEPLOYMENT.md)包含完整安装顺序、Bot 配置和部署验收步骤。

定时接入飞书需求时，可选用 [systemd 调度部署指南](../../docs/LOOPFORGE-FEISHU-SYSTEMD.md)，直接启动已发布的采集 LOOP。

## 项目、池和签名中继

1. 在 LoopForge 项目中创建两条已启用的自定义凭据。一条包含变量 `UNITY_WORKER_URL` 和 `UNITY_WORKER_TOKEN`，URL 须能从 Runner 容器访问，Token 使用普通 Worker Token。另一条只包含 `UNITY_PLANNING_CONTEXT_TOKEN`，与中继的上下文 Token 相同。上下文 Token 使用独立的至少 32 字符随机值。安装器只读取凭据元数据，并将凭据 ID 绑定到两个 SOP。
2. 选择能访问 Worker 的 Docker 沙箱。设置 Worker 命名池的 `direct_merge = true`、目标 `base_branch` 和 `remote_identity`，并配置定向测试程序集。池、槽位和远端配置见 [Worker 目录池](../../README.md#目录池)。
3. 为中继和 Worker 配置同一份独立的交付签名密钥。Windows Worker 从 `start_worker.ps1 -CredentialDirectory` 指定目录里的 `UNITY_WORKER_WORKFLOW_APPROVAL_KEY.dpapi` 读取密钥。中继从受保护的文件读取。签名密钥、平台中继 Token 和上下文 Token 分别保存，签名密钥只交给中继和 Worker。
4. 在专用 LoopForge Runner 主机运行下列中继。该账号需要读取 Runner 容器元数据及实际挂载到容器 `/workspace` 的宿主机目录，工作目录下应有 `runs/<run-id>/workspace`。通过中继校验当前运行、候选提交和审批产物后，Worker 才能执行已签名的合并。

~~~bash
python3 -m integrations.loopforge.planning_context \
  --project-id GAME-PROJECT \
  --platform-url http://127.0.0.1:8090 \
  --platform-token-file /protected/path/platform-token \
  --context-token-file /protected/path/planning-context-token \
  --approval-key-file /protected/path/workflow-approval.key \
  --runner-workspaces /path/to/dedicated-runner/workspaces \
  --worker-url http://WINDOWS-HOST:8765 \
  --worker-token-file /protected/path/worker-token
~~~

`--worker-url` 使用中继主机能够访问的地址。中继用它轮询当前项目的任务，处理评审返工，并在 LoopForge 确认运行取消或删除后取消待执行作业、等待终止并请求归还。遇到权限或网络故障时中继保留租约并重试。槽位存在 Unity 锁、未归档的 Git 修改或处于 `recovery_required` 时，按 [Worker 工作区与恢复说明](../../README.md#工作区与恢复)处理。

## 预检、预览和发布

从 Worker 仓库根目录运行。让 Windows 和 Runner 容器都能用普通 Worker Token 读取 `GET /health`。在安装器进程中安全注入 `UNITY_WORKER_TOKEN`，将项目 Owner API Token 注入 `UNITY_FORMAL_STUDIO_TOKEN`。预检只需要普通 Worker Token，检查 Worker 能力、命名池、目标分支、远端指纹和槽位状态。已租赁但健康的槽位可以通过预检，准备节点会排队等候。

~~~powershell
$workerUrl = 'http://WINDOWS-HOST:8765'
$probeUrl = 'http://127.0.0.1:8765'
$installArgs = @('--config', '.\config.toml', '--project-id', 'GAME-PROJECT',
                 '--api-url', 'http://LOOPFORGE-HOST:8090', '--worker-url', $workerUrl,
                 '--probe-url', $probeUrl, '--pool', 'game', '--output-dir', '.\state\loopforge')

.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @installArgs --feature-lite --preflight
.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @installArgs --issue-fix-lite --preflight
~~~

`--probe-url` 是安装器所在主机可访问的地址。省略它时使用 `--worker-url`。省略 `--pool` 时使用 Worker 配置的默认池。首次安装功能简化版时用 `--sandbox-profile` 选择目标沙箱，默认 `generic-docker`。每种凭据有一个匹配项时自动选择。有多个匹配项时，用 `--worker-credential-id` 或 `--context-credential-id` 指定已启用的对应凭据。预览和发布用相同的凭据选择参数。

~~~powershell
$featureArgs = $installArgs + @('--feature-lite', '--sandbox-profile', 'generic-docker')
$feature = .\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @featureArgs | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Feature Lite preview failed' }
$feature.preview
# 核对候选文件后，再单独执行发布命令。
.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @featureArgs --publish --expected-revision $feature.base_revision
~~~

先发布 `<project>-feature-lite`。再从该项目当前已发布的功能简化版生成 `<project>-issue-fix-lite`，沿用同一套节点和池。已有目标定义更新时沿用自身的固定沙箱和凭据绑定。

~~~powershell
$bugArgs = $installArgs + '--issue-fix-lite'
$bug = .\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @bugArgs | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Issue Fix Lite preview failed' }
$bug.preview
# 核对候选文件后，再单独执行发布命令。
.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @bugArgs --publish --expected-revision $bug.base_revision
~~~

预览仅写本地文件。检查输出 `preview` 指向的文件，核对 Worker ID、地址、池、基础分支、远端指纹、沙箱、凭据 ID、节点脚本和审批文案。首次发布的 `base_revision` 为 `0`。发布时沿用同一个输出目录，安装器比较完整候选并重新预检 Worker。缺陷简化版还校验母版 revision。收到并发冲突或配置变化时，重新预览并核对。发布输出的 `revision` 可在 Studio 版本历史中回读。

~~~powershell
.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops --feature-lite --set-default `
  --project-id GAME-PROJECT --api-url 'http://LOOPFORGE-HOST:8090' --output-dir '.\state\loopforge'
~~~

设置默认入口会保留项目其他预设及其绑定。配置缺陷角色时选择同项目已发布的缺陷简化版。在隔离项目通过 [端到端验收](../../docs/ACCEPTANCE.md#loopforge-双-sop-验收) 后再应用到目标项目。

## 节点与签名交付

| 节点 | 产物 |
| --- | --- |
| 准备分支与 Unity 基线 | `baseline.md`、`unity-baseline.json` |
| Superpowers 设计与计划 | `design.md`、`spec.md`、`plan.md`、`unity-planning.json` |
| 开发与验证 | `implementation.md`、`unity-implementation.json` |
| OCR Delegate 独立审查 | `review.md`、`test-report.md`、`unity-review.json` |
| 人工审批 | 当前审批产物和对应测试记录 |
| 合并主线 | `merge-report.md`、`unity-delivery.json` |

准备节点在领取的槽位检查 Unity 版本、导入、编译和退出日志。Worker 用同一租约完成规划、定向 EditMode/PlayMode 验证及独立评审。评审要求修改或人工打回后，原任务在同一分支生成新的检查点和验证证据。任务分支由英文摘要和任务 ID 组成，报告列出完整提交 SHA。

在「待审交付物」打开测试报告，对照待验收的分支和 SHA。缺陷流程需要人工复测时，在评论中分别写两行 `复测场景：实际验证的场景` 和 `复测结果：通过`。仍复现时填写 `复测结果：仍复现` 并打回。中继将审批与当前候选和测试记录绑定后签名。Worker 将批准的提交合入池配置的目标分支，核对远端回执并归还槽位。合并候选变化时，按计划重新编译并执行定向测试。简单 C# 冲突还需要独立评审，须人工复测的缺陷在候选变化时等待处理。

Worker 拒绝合并或归还时，从节点输出查任务和作业 ID。可用客户端 `status`、`failure` 或带任务 ID 的 `cancel`、`release` 查看和处理原任务。取消后等待作业终止，再确认槽位可以归还。

## 回退

暂停启动新运行。如果发布输出的 `base_revision` 为 `0`，且 `backup` 文件内容为 `null`，该 SOP 是首次安装。若已将其设为默认入口，用 `*-default-before.json` 中保存的项目设置恢复原默认入口和预设绑定。清除所有指向该新 SOP 的项目绑定，再移除该定义。

回退已有 SOP 的更新时，在 Studio 用发布输出的 `base_revision` 和 `backup` 比对发布前定义，恢复并重新发布原有版本。若更改过默认入口，也根据 `*-default-before.json` 恢复相应项目绑定。平台发布端点缺少 revision 条件，安装器会比较发布响应和实际回读。收到不一致时先检查版本历史。同步恢复对应的 Worker 和中继版本，从新运行验证。已有运行可继续查阅冻结的图和产物。
