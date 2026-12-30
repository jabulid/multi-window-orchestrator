# Multi-Window Orchestrator（多窗口联动）

> 把「多个 AI 对话窗口 / 多代理并行干活」从口头约定变成**可执行的协作协议**。
> 纯 Python 标准库实现，无需数据库、消息队列或第三方依赖；以原子文件信号 + 后台等待唤醒驱动闭环。
>
> 配套只读实时监控台：[**mwo-live**](https://github.com/jabulid/mwo-live) —— 一屏查看窗口状态、派工、信号流与待命锁，零侵入读取本工具的 `.mwo` 状态目录。

## 为什么需要它

同时开多个对话窗口并行推进任务时，最常见的翻车点不是模型能力，而是协作失控：

- 两个窗口同时改同一个文件，互相覆盖；
- 接口/字段没冻结就各自开发，联调时对不上；
- 自测通过被当成验收通过，问题流到下一环；
- 窗口会话结束、后台等待进程残留，导致「无锁但还在干活 / 有锁却已掉线」误判；
- 派单后长时间无响应，整条流水线卡死。

本方案把这些风险拆成一层薄而硬的运行时：**单写者 + 任务卡认领 + 契约冻结 + 写一次的信号文件 + 业务状态机 + 显式返工分派**。它不接管业务代码，只负责窗口之间的信号、锁、状态与事件。

## 核心特性

| 能力 | 做法 |
|---|---|
| 无中间件联动 | 信号落盘 → 后台 `wait-*` 进程按条件退出 → 宿主发「任务完成通知」唤醒对应窗口 |
| 原子信号协议 | 临时文件 + `os.replace`，写一次、不可覆盖；轮次与结论顺序强校验 |
| 残留进程自愈 | 独占 PID 锁 + 每轮 `guard_lock` 自检；`clean-lock` 后旧进程 1 个轮询周期内自杀 |
| 业务状态机 | `idle → assigned → working → in_review → idle` 原子落盘，不靠进程启停推断在线 |
| 三道关审查 | 代码审查 → 实现/实测审查（需证据）→ 复核；fail 只提实现问题，退回统一汇总 |
| 返工统一分派 | 任何 fail 只生成返工申请，由协调窗口评估后显式分派下一轮，禁止自行返工 |
| 掉线保底 | `preflight`、`presence`、`auto-recover`、`watchdog` 四件套；ACK 宽限期内绝不误改派 |
| 用户侧输入通道 | 问题/需求 → 逐条记录 → 汇总 → **用户显式确认** → 推送协调窗口，与交付链隔离 |
| 可插拔拓扑 | `minimal` / `standard` / `full` 三套预设，一键同步名册 |

## 架构速览

```mermaid
flowchart LR
  U[用户] --> D[director 协调窗口]
  D -->|assign| W[worker 执行窗口]
  W -->|ack / deliver| S[(signals 目录)]
  S -->|wait-delivery 唤醒| CR[code-reviewer]
  CR -->|conclude| S
  S -->|wait-conclusion 唤醒| W
  CR -->|pass 后转实测| QR[qa-reviewer]
  QR -->|fail + 证据| S
  S -->|wait-review-return| CR
  CR -->|汇总整改意见| D
  D -->|rework-assign| W
  QR -->|pass| AS[assistant 复核]
  AS -->|accept pass| D
  D -->|accept-confirm 结单| S
  S -.只读采集.-> L[mwo-live 实时监控台]
```

详细原理见 [设计原理](docs/DESIGN.md)。

## 快速开始

```bash
# 1. 查看并选择窗口预设（默认 standard）
python -m mwo preset --list
python -m mwo preset --apply minimal --reset-counters

# 2. 各窗口分别后台挂起（run_in_background=true，由宿主任务完成通知唤醒）
python -m mwo wait-event --poll 2 --timeout 600       # director
python -m mwo wait-assignment --window worker-1      # worker-1
python -m mwo wait-assignment --window worker-2      # worker-2
python -m mwo wait-delivery --poll 2                 # code-reviewer

# 3. 提交前预检，然后派单
python -m mwo preflight
python -m mwo assign --task demo-01 --window worker-1 --pack briefs/demo.md

# 4. 执行闭环
python -m mwo ack --window worker-1 --task demo-01
python -m mwo deliver --task demo-01 --round 1 --summary "首次交付"
python -m mwo conclude --task demo-01 --round 1 --verdict pass \
  --report-dir reviews/demo-01/r1
```

完整角色流程、命令速查与排错见 [使用方法](docs/USAGE.md)；目录、预设、环境变量与自定义见 [配置指导](docs/CONFIGURATION.md)。

## 配套工具：mwo-live

想要一屏实时查看窗口在线状态、派工、信号流与待命锁？配套只读监控台 **[mwo-live](https://github.com/jabulid/mwo-live)** 直接读取本工具落盘的 `.mwo` 状态目录，只读、零侵入、仅监听 `127.0.0.1`。

- [mwo-live 仓库主页](https://github.com/jabulid/mwo-live)
- [使用手册](https://github.com/jabulid/mwo-live/blob/main/docs/USAGE.md) · [配置指导](https://github.com/jabulid/mwo-live/blob/main/docs/CONFIGURATION.md) · [一键部署口令](https://github.com/jabulid/mwo-live/blob/main/README.md#一键部署口令)

```bash
# 两个仓库放在同一父目录：先初始化主包预设，再启动监控台
cd ../multi-window-orchestrator && python -m mwo preset --apply standard --reset-counters
cd ../mwo-live && python -m mwo_live --state ../multi-window-orchestrator/.mwo
# 浏览器打开 http://127.0.0.1:17645/
```

![mwo-live 主视图：窗口状态板、预检、派工与事件流](https://raw.githubusercontent.com/jabulid/mwo-live/main/docs/screenshots/overview.png)

## 目录结构

```text
.
├── mwo/                  # 运行时核心（纯标准库）
│   ├── core.py           # 路径、原子写、PID 锁、状态机、事件日志
│   ├── signals.py        # 信号协议、等待循环、问题汇总通道
│   ├── dispatch.py       # 派工、名册、preflight、presence、auto-recover
│   ├── watchdog.py       # 陈旧锁巡检
│   ├── preset.py         # 窗口预设应用
│   └── cli.py            # 统一命令行入口
├── config/presets.json   # 窗口拓扑预设
├── templates/            # 任务卡、审查请求/报告、问题清单、交接模板
├── docs/                 # 设计原理、使用方法、配置指导
└── tests/                # 端到端闭环与负向校验测试
```

## 运行测试

```bash
python -m unittest discover -s tests -v
```

测试在临时目录中运行，覆盖：派工 → ACK → 交付 → fail → 显式返工分派 → 通过结单、结论写一次约束、pass 硬校验、问题汇总用户确认闸门、陈旧锁自愈、手工关闭不计数。

## 安全与边界

- 工具只读写状态目录（默认 `<项目根>/.mwo`）与项目内的审查报告目录，**不碰业务代码**；
- 信号文件只放任务 ID、轮次、路径、摘要与结论计数，**禁止写入密码、Token、Cookie 等敏感值**；
- `conclude --verdict pass` 强制 `p0=0、p1=0` 且审查报告与问题清单实际存在；
- 同一轮结论不可覆盖；N>1 交付必须持有上一轮 fail 与协调窗口签发的 `rework-assign`；
- 自动循环不替代人的最终验收，不自动跳过确认门。

## 许可

采用 **AGPL-3.0 + 商业双许可**，详见 [LICENSE](LICENSE) 与 [许可与商业授权](LICENSING.md)。

- **开源使用**：按 [AGPL-3.0](LICENSE) 免费使用、修改与分发（含商业用途）；衍生作品须同样开源，通过网络提供服务时须按第 13 条提供对应源码。
- **商业授权**：需要闭源集成、专有部署或不承担 AGPL 开源义务时，请发邮件至 **benjamin96@sina.com** 单独申请授权，范围与费用另行约定。
- 自愿赞赏不构成商业授权，详见下方「赞赏作者」。

## ☕ 赞赏作者

如果这个工具帮你省下了协调窗口的折腾，不妨请作者喝杯咖啡 ☕。你的每一份支持，都是我持续维护与更新的动力。

![微信赞赏码](docs/donate-wechat.jpg)
