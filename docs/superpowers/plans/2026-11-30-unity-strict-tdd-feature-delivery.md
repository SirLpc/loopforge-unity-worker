# Unity 功能交付严格 TDD 实施计划

**目标**　让 Unity Worker 在开发节点执行完整的红绿流程，独立评审检查同一候选的代码和测试，随后进入人工确认。开发与返工同时加载 Superpowers 和 Ponytail。

**阶段**　需求定型 → 方案设计 → 开发实现 → 独立评审 → 人工验收 → 合入主线或发起 MR → 交付汇总。

1. **开发技能**。配置 `superpowers_skills` 与 `ponytail_skill`。Ponytail 选择已安装的 `SKILL.md`，在开发、返工和测试准备会话加载默认 full 指导。Worker 日志记录技能摘要。 [Ponytail 技能](https://github.com/DietrichGebert/ponytail/blob/main/skills/ponytail/SKILL.md)
2. **开发作业**。Windows Worker 以批准的测试程序集及夹具为范围，用 Codex 写测试并比较改动前后的 Git 树。实际 Unity XML 必须出现指定的预期断言失败，随后才能进入实施。Worker 复用现有 `run` 入口执行编译与正式测试。相同用例和定向回归范围通过后记录 `verification.test_job_id`。每轮的证据绑定 Git 树及候选提交。
3. **独立评审与签名**。七节点功能 SOP 的开发产物传递编译、TDD 和测试记录。OCR 评审核对当前版本的代码及覆盖。评审通过后的产物传递测试报告和签名审批所需的同一测试作业 ID。明确的 `request_changes` 由中继打回一次。编译和测试的修正留在开发作业内。
4. **验证与部署**。使用本机 Python 跑 Worker 回归。按项目约定从沙箱外执行 Unity 2022.3.62f3 的 Windows 直合验收，核对两种模式的红绿 XML 和 Git 远端结果。上线时一起发布新版 Worker、中继和七节点 SOP，从新运行验证。

开发和返工的证据不跨候选复用。只增加测试覆盖的返工可以保留此前的红灯，Worker 核对现有文件并重新运行当前候选的全部正式测试。合入时如果生成新的候选树，继续按签名交付流程复验。

[接入说明](../../../integrations/loopforge/README.md) · [验收方式](../../ACCEPTANCE.md)
