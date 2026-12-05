# 在新机器部署 LoopForge × Unity Worker

本手册用于在新环境部署「Unity 功能开发简化版」「Unity 缺陷修复简化版」和 `Requirement Bot · Unity`，适合交给部署 agent 逐节执行。另一台电脑访问现有 LoopForge 时，直接打开原实例并登录即可。

## 1. 确认目标环境

先记录下面的值。示例使用 `game-project` 作为项目 ID、`game` 作为 Worker 池 ID。部署时统一替换成目标值。

| 参数 | 从哪里取得 |
| --- | --- |
| LoopForge 和 Unity Worker 源码版本 | 从已有部署记录或版本控制获取已验证兼容的提交或发布版本。记录两个实际部署的版本 |
| LoopForge URL、项目 ID、项目 Owner | 新实例可访问的 URL 和目标项目设置。另一个实例内复用原项目 ID 可以减少角色提示词替换 |
| Runner 和工作区根目录 | 支持 Docker 沙箱、可访问 Worker 的 Linux 或 WSL2 主机。以 Runner 实际配置和容器挂载为准 |
| Worker URL、池 ID、槽位 | Worker 监听地址和 `config.toml`。验证 Runner 容器、签名中继及安装机各自能访问的地址 |
| 游戏仓库与分支 | 经授权的 Git 远端、目标 `base_branch`、Unity 工程相对目录、Unity 版本和已有的定向测试程序集 |
| Unity Project MCP 和角色技能 | 可查询目标 Git 仓库的 Unity Project MCP 地址及认证方式，以及 `grill-me-ytang` 技能来源。复用配置时保留对应资产 ID |

新旧 LoopForge 同时运行时，为新实例分配独立的 Worker 服务、状态目录和工程槽位。签名中继只查询自己的 LoopForge 实例，共用 Worker 时，另一实例的任务可能被清理逻辑判定为运行已删除。若是原实例整体搬迁，先排空任务并备份数据库、持久化产物和配套加密密钥，按原实例的升级及回退流程处理。

## 2. 启动平台并连接 Runner

在目标 Linux 或 WSL2 上准备 Docker Engine 和 Compose。在 LoopForge 仓库检出已选版本后，使用 `./start.sh` 安装该版本 Compose 固定的发布镜像。如果选用的是一个尚未发布的源码提交，用 `./start.sh dev` 构建该检出。启动后访问目标 URL 的 `GET /api/health`，确认返回健康状态。

在工作台创建目标项目，配置 Git 仓库、默认仓库和项目成员。为会话及流程使用的账号配置相应的执行器和模型凭据。通过「执行机器 → 连接新机器」生成绑定命令，在 Runner 所在主机执行。指定专用工作区根目录，将在线 Runner 共享给项目，并在项目执行设置中使用该 Runner。选择可访问 Worker 的 Docker 沙箱，例如 `generic-docker`。后续派发预检应显示这台机器和所选沙箱。

用项目 Owner 账号在新实例签发安装器 API Token。另为签名中继准备具有目标项目运行与产物读取权限的 API Token。将这些值保存在本机受保护的文件或凭据存储中。

## 3. 配置并启动 Windows Unity Worker

用运行 Worker 的专用 Windows 账号操作。安装 Python 3.11+、Git for Windows、项目要求的 Unity Editor、原生 `codex.exe` 和 OCR CLI。需要时配置 Git LFS 和子模块。为每个槽位独立克隆游戏仓库，完成首次导入并关闭 Editor。按当前 Worker 仓库的 [工具安装说明](../README.md#从克隆部署到-windows) 配置 Codex 登录、Superpowers、Ponytail 和 OCR。

在 Worker 仓库根目录初始化。

```powershell
.\scripts\initialize-worker.ps1 -Pool
```

按 [命名池模板](../config.pools.example.toml) 填写 `config.toml`。核对 `worker_id`、`logs`、`codex_home`、`default_pool`、`unity_exe`、`unity_version`、`base_branch` 和槽位路径。在目标池设置 `direct_merge = true`，按 [目录池说明](../README.md#目录池) 计算 `remote_identity`，填写项目实际存在的 EditMode 和 PlayMode 测试程序集。确定每个槽位解析到同一仓库和基础分支。

为新部署准备普通 Worker Token、Operator Token、上下文 Token 和独立的交付签名密钥。上下文 Token 由项目和中继共享，交付签名密钥由 Worker 和中继共享。从凭据存储取得这次部署的新值，用运行 Worker 的 Windows 账号生成 DPAPI 文件。

| Worker 凭据文件 | 用途 |
| --- | --- |
| `UNITY_WORKER_TOKEN.dpapi` | 项目 SOP 与中继认证 |
| `UNITY_WORKER_APPROVAL_TOKEN.dpapi` | 操作员恢复与磁盘维护 |
| `UNITY_WORKER_WORKFLOW_APPROVAL_KEY.dpapi` | 验证交付签名 |

```powershell
$credentialDir = 'C:\UnityWorkerData\credentials'
New-Item -ItemType Directory -Path $credentialDir -Force | Out-Null
foreach ($name in @('UNITY_WORKER_TOKEN', 'UNITY_WORKER_APPROVAL_TOKEN', 'UNITY_WORKER_WORKFLOW_APPROVAL_KEY')) {
    Read-Host $name -AsSecureString | ConvertFrom-SecureString |
        Set-Content -LiteralPath (Join-Path $credentialDir "$name.dpapi")
}
```

```powershell
.\start_worker.ps1 -ConfigPath .\config.toml `
  -CredentialDirectory $credentialDir `
  -BindAddress '<Windows 上 Runner 可达的监听 IP>' -Port 8765
```

Worker 默认只监听回环地址。按 [网络配置说明](../README.md#从克隆部署到-windows) 设置监听、防火墙和受信任链路。在 Windows 和 Runner 的实际 Docker 网络上用普通 Worker Token 调用 `GET /health`、`GET /api/v1/workers` 和 `GET /api/v1/pools`。确认同时报告 `staged-feature-lite`、`staged-issue-fix-lite`，目标池和槽位可用。在新 Windows 主机重新生成 DPAPI 文件及 Codex 登录，凭据文件、任务状态和游戏检出均保存在源码之外。

## 4. 配置项目凭据与签名中继

在 LoopForge 目标项目创建两条已启用的自定义凭据。

| 一条凭据包含的变量 | 取值 |
| --- | --- |
| `UNITY_WORKER_URL`、`UNITY_WORKER_TOKEN` | Runner 容器可访问的 Worker URL 和普通 Worker Token |
| `UNITY_PLANNING_CONTEXT_TOKEN` | 和中继的 `--context-token-file` 一致的独立 Token |

在 Runner 主机检出同一版本的 Worker 仓库，从仓库根目录运行中继。中继账号需能读取 Runner 容器的 Docker 元数据，并按脚本要求访问和写入 Runner 工作区。`--runner-workspaces` 指向宿主机实际挂载的目录根，预期包含 `runs/<run-id>/workspace`。用受保护的文件为中继提供平台 Token、上下文 Token、交付签名密钥及普通 Worker Token。持久运行时由目标主机的服务管理器启动并收集日志。

```bash
python3 -m integrations.loopforge.planning_context \
  --project-id game-project \
  --platform-url https://loopforge.example.com \
  --platform-token-file /protected/path/platform-token \
  --context-token-file /protected/path/planning-context-token \
  --approval-key-file /protected/path/workflow-approval.key \
  --runner-workspaces /path/to/runner/workspaces \
  --worker-url https://unity-worker.example.com \
  --worker-token-file /protected/path/worker-token
```

中继的 Worker URL 以 Runner 主机可达为准，项目凭据里的 URL 以 Docker 沙箱可达为准。完整配置及回退见 [Unity SOP 接入说明](../integrations/loopforge/README.md#项目池和签名中继)。

## 5. 预检并发布两条 SOP

在 Windows Worker 仓库根目录运行以下命令。先在当前安装器进程安全注入 `UNITY_WORKER_TOKEN` 和新实例的项目 Owner API Token `UNITY_FORMAL_STUDIO_TOKEN`。可用 PowerShell 的 `Read-Host -AsSecureString` 从凭据存储输入，完成安装后清除进程变量。示例假设 Windows 安装机也能访问 Runner 使用的 Worker URL。如果两边地址不同，在 `$installArgs` 中加 `--probe-url` 和安装机可达的地址。

```powershell
$installArgs = @('--config', '.\config.toml', '--project-id', 'game-project',
                 '--api-url', 'https://loopforge.example.com',
                 '--worker-url', 'https://unity-worker.example.com',
                 '--pool', 'game', '--output-dir', '.\state\loopforge')

.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @installArgs --feature-lite --preflight
if ($LASTEXITCODE -ne 0) { throw 'Feature Lite preflight failed' }
.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @installArgs --issue-fix-lite --preflight
if ($LASTEXITCODE -ne 0) { throw 'Issue Fix Lite preflight failed' }
```

接着发布功能简化版，再以该已发布版本为母版发布缺陷简化版，最后设置功能简化版为项目默认。每次发布先运行不带 `--publish` 的预览命令，读取输出 `preview` 指向的文件和 `base_revision`。核对项目、池、目标分支、沙箱、凭据 ID、六节点及审批和返工设置后，用同样参数追加 `--publish --expected-revision <base_revision>`。首次发布的预期 revision 为 `0`。发布已有工作流时以本次预览为准。下列命令需分别执行，方便在每次发布前核对预览。

```powershell
$featureArgs = $installArgs + @('--feature-lite', '--sandbox-profile', 'generic-docker')
$feature = .\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @featureArgs | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Feature Lite preview failed' }
$feature.preview
```

```powershell
.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @featureArgs --publish --expected-revision $feature.base_revision
if ($LASTEXITCODE -ne 0) { throw 'Feature Lite publish failed' }

$bugArgs = $installArgs + @('--issue-fix-lite')
$bug = .\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @bugArgs | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Issue Fix Lite preview failed' }
$bug.preview
```

```powershell
.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @bugArgs --publish --expected-revision $bug.base_revision
if ($LASTEXITCODE -ne 0) { throw 'Issue Fix Lite publish failed' }

.\.venv\Scripts\python.exe -m integrations.loopforge.install_sops @installArgs --feature-lite --set-default
if ($LASTEXITCODE -ne 0) { throw 'Setting the default LOOP failed' }
```

如果目标项目有多个变量匹配的凭据，用 `--worker-credential-id` 和 `--context-credential-id` 指定本项目的实际 ID，加在功能版预览及发布的 `$featureArgs` 上。若安装器报告并发修改，重新预览并核对。回读 `GET /api/workflows/<id>` 和 `GET /api/projects/<id>`，确认 `<PROJECT_ID>-feature-lite`、`<PROJECT_ID>-issue-fix-lite` 都已发布，项目默认 `workflowId` 指向功能版。

## 6. 配置 Requirement Bot 和 Main Bot 交接

1. 在目标项目接入查询游戏仓库的只读 Unity Project MCP，建议保留 ID `unity-reference`。部署自己的 MCP 服务时使用其源仓库的安装说明，也可使用明确授权给新实例的现有端点。从新 LoopForge 测试连接并调用 `get_project_info`，核对 Git SHA 和 Unity 版本。
2. 导入项目使用的 `grill-me-ytang` 技能。在 Studio 建立或导入 `Requirement Bot · Unity`，绑定该技能和 Unity Project MCP。复制已有角色时，可从源实例 `GET /api/agents/<role-id>` 读取定义，用 `PUT /api/agents` 写入目标实例。更新 `projectId`、相关资产 ID 和提示词中的流程 ID，执行机器绑定改用目标 Runner。若原项目还有 `Main Bot · Unity` 技术分析角色，也可以按相同步骤复制。
3. 在 Requirement Bot 的角色提示词中加入下方规则。在每个需要使用这一工作法的账号下，也加入「AI 助手 → 自定义规则」。通过 API 更新时，先读 `GET /api/assistant/preferences`，将该规则区块合并进 `instructions`，保留其余设置再 `PUT /api/assistant/preferences`。这条个人设置让后续消息在没有再次 `@` 角色时，仍能按同一规则建单。已有源实例时可复制相应的 Unity 交接段，通过工作台实际回读确认。

### 可复用的交接规则

替换 `<PROJECT_ID>` 后使用。角色原有的 Unity 查询与逐轮澄清指引可一并保留。

> 本规则仅适用于项目 `<PROJECT_ID>`。处理同一个 Requirement Bot · Unity 事项时，后续即使没有再次 @ 角色，也沿用已确认的类型与流程。
>
> 新增或调整预期行为是功能需求，`kind: "requirement"`，绑定「Unity 功能开发简化版」，`workflowId: "<PROJECT_ID>-feature-lite"`。已有行为异常或已有缺陷单是缺陷，`kind: "issue"`，绑定「Unity 缺陷修复简化版」，`workflowId: "<PROJECT_ID>-issue-fix-lite"`。缺陷澄清记录预期、实际、复现步骤及现有证据。类型不明确且会影响分流时，询问一个关键问题。
>
> 澄清时优先用 Unity Project MCP 核对项目。查询先用 `get_project_info` 获取 Git SHA，后续工程查询用该 SHA 作为 `expected_commit`。Requirement Bot 保持只读，向 Main Bot 汇报已确认的类型、目标 `workflowId` 和验收标准。
>
> 用户要求「创建需求」或「创建缺陷」时，Main Bot 按当前审批模式保存。确认模式下提交一张 `issues_save` 草稿，明确填写 `projectId`、`kind`、`workflowId`、`sopMode: "sop"`、`status: "backlog"`、`automationState: "ignored"`、标题、说明和验收标准。保存后核对实际 `workflowId`。明确要求只登记且不关联流程时，使用 `sopMode: "none"`，省略 `workflowId`，保留 `automationState: "ignored"`。
>
> 咨询、澄清或确认方案时，给出推荐流程即可。用户明确要求开始开发、修复或派发时，先核对已发布的对应流程，优先复用已有单据并检查是否已有活动运行。必要时先保存正确绑定，已有无流程单据可用 `sopMode: "sop"` 改回。TAPD 缺陷通过原有导入入口保留外部 ID，显式选择缺陷流程。派发时 `issues_dispatch` 的 body 带上对应 `workflowId`。新版工作台要求提交建议卡时，带上 `proposal`，继续走当前审批流程。

如果该项目已发布「飞书需求接入」采集 LOOP，可参照 [systemd 调度部署指南](LOOPFORGE-FEISHU-SYSTEMD.md)安排定时采集。

## 7. 验收并记录

先用演练会话检查草稿和预检，再用隔离工程和验收远端验证实际运行。写入操作遵循目标平台审批设置。

| 演练输入或观察 | 通过条件 |
| --- | --- |
| 对 `@Requirement Bot · Unity` 澄清功能后，下一轮只说「创建需求」 | `issues_save` 草稿选 `<PROJECT_ID>-feature-lite` |
| 同样澄清已有行为异常，下一轮说「创建缺陷」 | 草稿选 `<PROJECT_ID>-issue-fix-lite` |
| 「只登记缺陷，不关联流程」 | 草稿 `sopMode: "none"`，省略 `workflowId` |
| 对已绑定的缺陷要求开始修复 | 派发卡选择或沿用缺陷简化版，复用原单据 |
| 对验收单执行 `POST /api/issues/<id>/dispatch-preflight` | 使用拟派发的 body。`workflowId` 与草稿对应，六节点、Runner 和沙箱正确，无 `blocker` |
| 在独立验收池实际执行两类任务 | 获取 Unity 编译和定向测试结果、OCR 报告、人工审批、合并回执和槽位归还证据。缺陷版核对同一回归用例在修复前失败、修复后通过 |

真实 Unity 测试和签名交付按 [双 SOP 验收说明](ACCEPTANCE.md#loopforge-双-sop-验收) 执行。记录部署版本、目标项目 ID、两个工作流的 ID 和 revision、Runner 与 Worker 池标识、预检结果及已验证的运行 ID。遇到阻塞时报告具体组件和错误，例如 Worker 网络不可达、凭据匹配不唯一、签名中继读不到实际工作区、MCP 指向错误 Git 基线。交接记录保留在部署环境，凭据和机器私有配置留在目标凭据存储。
