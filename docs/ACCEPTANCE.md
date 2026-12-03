# Windows 与 LoopForge 端到端验收

执行环境使用专用低权限 Windows 账号及独立 Git 远端和 Unity 验收工程。验收配置的 base_branch 指向该独立项目或已批准的测试分支。

## 自动化检查

- 安装 requirements-dev.txt 后运行 python -m unittest discover -s tests -v。Git 集成在当前 Windows 环境需要沙箱外运行，所有推送指向测试创建的本地 bare 仓库。Codex 与 Unity 子进程由测试夹具模拟。
- 以下命令以本机 Unity Editor 运行两个测试模式，确认故意加入的断言失败和语法错误都被阻断。脚本生成全新的 .tmp-test-unity-* 工程，日志和 XML 单独保留。Test Framework 依赖需要 Package Manager 可用。

  ~~~~powershell
  .\.venv\Scripts\python.exe tests/windows_unity_acceptance.py 'C:\UnityVersions\2022.3.62f3\Editor\Unity.exe'
  ~~~~

- 若当前只准备了编译环境，可用 --compile-only 验证正常和故障编译。其他平台上的普通 Python 测试不等同于 Unity 测试。

编译验收使用 Unity 2022.3 的 BatchMode 导入及退出证据。EditMode 和 PlayMode 使用 Test Framework 的 -runTests、-testPlatform 和 -testResults，分别校验 XML。 [Unity 2022.3 Editor 参数](https://docs.unity3d.com/2022.3/Documentation/Manual/EditorCommandLineArguments.html) [Unity Test Framework 1.1 参数](https://docs.unity3d.com/Packages/com.unity.test-framework@1.1/manual/reference-command-line.html)

## Windows Worker 签名直接合入验收

在含 Windows Git、`requirements-dev.txt` 和 Unity Test Framework 依赖的独立检出中运行。命令通过真实 Editor 执行 EditMode 和 PlayMode。使用 Codex 命令工具运行时要求沙箱外执行，避免沙箱阻断 Unity 许可证客户端。

~~~~powershell
$editor = 'C:\UnityVersions\2022.3.62f3\Editor\Unity.exe'
$ocr = 'C:\Tools\opencodereview.exe'
.\.venv\Scripts\python.exe tests/windows_unity_acceptance.py $editor --direct-merge --feature-lite --ocr-exe $ocr
.\.venv\Scripts\python.exe tests/windows_unity_acceptance.py $editor --direct-merge --issue-fix-lite --ocr-exe $ocr
~~~~

每次运行新建一个 `.tmp-test-unity-*` 目录，保留 bare 远端、工程、Worker 数据库、编译日志和测试 XML。进程内 HTTP Worker 使用临时签名密钥。夹具在推送前核对拉取和推送地址，地址改写或增加传输目的地时会停止。规划、实现和评审使用确定性夹具，Git 和 Unity 使用本机可执行文件。慢速机器可加 `--timeout 1200`。

核对合并候选的编译证据、定向 EditMode 和 PlayMode XML、签名绑定的任务 SHA、bare 远端目标 SHA 和槽位归还。验证失败的候选保留任务分支和现场租约，远端目标分支保持在原基线。缺陷验收核对同一定向用例在旧提交红灯、在修复提交绿灯。

## LoopForge 双 SOP 验收

1. 为隔离工程准备专用 Runner、Windows Worker 命名池和验收 bare 远端，记录两个验收任务各自的初始分支 SHA。用普通 Worker Token 从 Windows、WSL2 和 Docker 沙箱读取 `/health`，用无效 Token 验证 401。按接入说明部署中继，再用两个简化版的 `--preflight` 核对 Worker 能力、池、目标和槽位。 [SOP 接入](../integrations/loopforge/README.md)
2. 在目标项目依次预览、发布功能简化版和缺陷简化版。首次安装确认两者 `base_revision` 均为 `0`，缺陷预览的母版 revision 与已发布的功能简化版一致。回读两个已发布的六节点画布、唯一人工审批、打回目标、沙箱和两项凭据。将功能简化版设为默认并确认其他有效预设仍可选。
3. 提交一项由两种测试模式覆盖的小改动。从 `unity-baseline.json` 与 `unity-planning.json` 核对同一任务、池、槽位和初始 SHA，核实 `spec.md` 与 `plan.md` 引用。比对实现和评审产物中的测试作业 ID、用例 XML 和候选 Git 树。
4. 验证评审或人工打回后同一任务留在原槽位，完整反馈生效，任务分支推进并记录新一轮验证。等待人工审批时重启 Worker，确认租约、任务和产物可查阅。断点恢复按原租约继续。
5. 用缺陷简化版验证旧提交能复现缺陷、修复提交上同一测试通过。需要人工复测的运行使用 `复测场景：…` 和 `复测结果：通过` 两行记录。打回时填写 `复测结果：仍复现`。
6. 分别批准两个流程的测试报告所列完整 SHA。用 `merge-report.md`、`unity-delivery.json` 和 Git 远端引用核对签名绑定、实际目标 SHA、必要的候选复验和槽位归还。记录运行 ID、Worker 作业 ID、编译和 XML 证据以及回退快照。

切换时先核对活动作业、Unity permit 和租约，按运行配置更新 Worker 和中继，发布核对过的两个定义并做回读验收。保留已有运行快照、作业和日志。回退使用发布前预览记录的 revision 及对应服务版本。

## 本机证据

- Unity 2022.3.62f3 与 Unity Test Framework 1.1.33 已在独立工程实测。通过正常编译、EditMode 1 个测试、PlayMode 1 个测试。故意失败的断言被分类为 tests_failed，故意的 C# 语法错误被分类为 compile_failed。
- 2026-11-28，直接合入验收在 Unity 2022.3.62f3 上跑完两次签名交付。正确解法的候选 `318812753374cc24801111c855e9f32284c176a7` 通过编译、EditMode 和 PlayMode 各一个定向用例；Worker 确认远端指向该提交并归还槽位。第二个候选的 EditMode 得到 1，预期值为 2，Worker 保留现场租约，远端 `main` 保持在本次交付的基线 `1a6419d066d6e0201cf8b616190df9d2cb8933f1`。
- Codex CLI 0.172.0 的 MXC 权限探针已实测，包含工程内写入、Git 元数据写入阻断、工程外读取阻断和独立审查目录只读。该探针不调用模型。elevated 后备模式需在目标账号的预配环境重新验证。
- Windows 临时 Worker 已通过同一 LoopForge Docker 镜像及 Compose 网络的 `/health` 调用。
- 隔离功能 SOP 通过 LoopForge Runner、签名中继和原生 Windows Worker 跑完八个节点。设计引用已在同一租约的基础提交核实。第一次人工验收打回后，Worker 收到完整意见。第二轮的真实 Unity EditMode 和 PlayMode XML 各通过一个定向用例。一次批准后，隔离的 bare Git 远端任务分支指向交付记录中的提交，其 Git 树与本轮通过测试的树一致，基础分支 SHA 保持原值，Worker 归还槽位。
- 在同一隔离项目回读了发布版，已核对节点重试设置和返工设置，并确认发布前版本的历史快照和项目设置保留。
- 上述功能 SOP 的 Codex 定型、方案、实现和评审输出均来自确定性夹具。Git 推送使用隔离的 bare 远端，交付状态为 `mr_status=pending`。真实模型调用与托管远端的 MR 创建仍待验证。
