# 用 systemd 定时启动飞书需求接入

在能访问 LoopForge 的 Linux 或启用了 systemd 的 WSL2 主机上运行。定时器每五分钟通过 LoopForge API 启动已经发布的「飞书需求接入」LOOP，等本轮结束后在日志记录运行 ID、状态和采集计数。扫表、读取回复和定时启动不经过 AI 助手。需要 Unity 澄清的记录继续由采集 LOOP 启动原来的澄清流程。

## 准备

- Linux 或 WSL2 的 systemd 用户服务，以及 Python 3.11 或更高版本。在命令行用 `systemctl --user status` 确认用户管理器可用。
- 在 LoopForge 找到目标项目和已发布采集 LOOP 的 ID。迁移到新的 LoopForge 实例时，先在目标项目部署采集及澄清 LOOP，检查飞书表、目标群和项目凭据。以新实例里的实际 ID 为准。
- 从 LoopForge 签发一个能读取该项目和运行、并能启动采集 LOOP 的 API Token。把 Token 保存为只包含一行的本地文件，仅允许部署账号读取。调度端只用 LoopForge API Token。飞书凭据由采集 LOOP 从项目凭据读取。
- 同一个采集 LOOP 只保留一处调度。启用此定时器前，在 LoopForge 的「AI 定时任务」停用原飞书采集任务，并等待已启动的采集结束。

## 安装和试跑

用运行定时器的账号，从 Unity Worker 仓库根目录执行。将 `/path/to/platform-token` 替换成这台机器上受保护的 Token 文件路径。升级时直接更新脚本和单元文件，保留已有 `config.toml`。

~~~bash
intake_cfg="$HOME/.config/loopforge-feishu-intake"
intake_lib="$HOME/.local/lib/loopforge-feishu-intake"
intake_units="$HOME/.config/systemd/user"
install -d -m 700 "$intake_cfg" "$intake_lib"
install -d "$intake_units"
install -m 644 integrations/loopforge/feishu_intake_timer.py "$intake_lib/"
install -m 644 integrations/loopforge/systemd/loopforge-feishu-intake.{service,timer} "$intake_units/"
install -m 600 /path/to/platform-token "$intake_cfg/platform-token"
test -e "$intake_cfg/config.toml" ||
  install -m 600 integrations/loopforge/systemd/feishu-intake.example.toml "$intake_cfg/config.toml"
~~~

编辑 `~/.config/loopforge-feishu-intake/config.toml`，填写三个字段。

| 字段 | 填写内容 |
| --- | --- |
| `platform_url` | 调度机器能访问的 LoopForge 基础地址。同机部署可用 `http://127.0.0.1:8090`，跨机器时使用目标实例的 HTTPS 地址 |
| `project_id` | 采集 LOOP 所属的项目 ID |
| `workflow_id` | 已发布的「飞书需求接入」采集 LOOP ID |

先手动验收一次。

~~~bash
systemctl --user daemon-reload
systemctl --user start loopforge-feishu-intake.service
journalctl --user -u loopforge-feishu-intake.service -n 30 --no-pager
~~~

确认采集成功后，启动五分钟定时器。

~~~bash
systemctl --user enable --now loopforge-feishu-intake.timer
systemctl --user list-timers loopforge-feishu-intake.timer
~~~

日志中的 `Started collector run` 后面是 LoopForge 运行 ID，可以到运行列表核对。如果同一采集 LOOP 已有活动运行，本轮记录跳过并结束。网络错误和运行失败会记录到 journal。启动请求结果不明确时，本轮停止并由下次定时重新检查活动运行。

## 改时间、暂停和迁移

修改 `~/.config/systemd/user/loopforge-feishu-intake.timer` 的 `OnCalendar`。默认 `*-*-* *:00/5:00` 每五分钟执行，将 `5` 改为 `10` 即为每十分钟执行。保存后重新加载并重启定时器。

~~~bash
systemctl --user daemon-reload
systemctl --user restart loopforge-feishu-intake.timer
~~~

| 操作 | 命令 |
| --- | --- |
| 查看下次运行 | `systemctl --user list-timers loopforge-feishu-intake.timer` |
| 立即采集 | `systemctl --user start loopforge-feishu-intake.service` |
| 暂停后续触发 | `systemctl --user stop loopforge-feishu-intake.timer` |
| 恢复 | `systemctl --user start loopforge-feishu-intake.timer` |
| 停用并取消开机自启 | `systemctl --user disable --now loopforge-feishu-intake.timer` |
| 跟踪日志 | `journalctl --user -fu loopforge-feishu-intake.service` |

需要在账号退出后继续运行时，检查 `loginctl show-user "$USER" -p Linger`。如果显示 `Linger=no`，由主机管理员为运行账号启用 linger。WSL2 实例本身也需要处于运行状态。

换机器时，可以先在新机器安装并核对配置。停用旧机器的 timer，等正在运行的采集结束，再在新机器试跑和启用。切回 LoopForge 后台调度时，先停用 systemd 定时器，再在平台启用原 AI 定时任务。
