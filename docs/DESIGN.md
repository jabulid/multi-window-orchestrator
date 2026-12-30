# 设计原理

本文解释这套联动方案「为什么这样设计」，而不只是「怎么用」。实现集中在 `mwo/`，协议约束在命令行与信号校验中强制执行，而不是靠提示词自觉。

---

## 1. 问题定义

把工作拆给多个对话窗口并行执行，本质上是一个**无共享内存的分布式协作问题**，只是节点换成了聊天会话：

| 约束 | 后果 |
|---|---|
| 会话上下文有限 | 单窗口不能无限期干到底，必须短单快换、可随时交接 |
| 会话可能被用户关闭 | 「在线状态」不能依赖进程是否启动过，必须有原子落盘的业务状态 |
| 宿主只能通过「后台任务完成通知」唤醒会话 | 需要一个能阻塞等待、条件达成即退出 0 的信号机制 |
| 窗口之间不能互相信任自述 | 交付、审查、返工、验收必须由只读产物与写一次的信号交叉印证 |
| 文件与配置存在并发写风险 | 必须有单写者、写范围认领与部署/迁移串行 |

设计目标按优先级排序：**① 不互相覆盖 ② 不放过问题 ③ 不卡死流水线 ④ 最小运维成本**。

---

## 2. 六条核心原理

### 2.1 单写者原则（Single-Writer Principle）

同一时刻，一个文件只有一个写者窗口。每张任务卡必须同时写明「写范围（认领）」与「不碰清单」，共享文件由固定 owner 合并，其他窗口不得顺手改。接口签名、响应字段、配置项键名、表结构在并行实现前**先冻结**，后续变更走变更请求（CR）并通知受影响窗口。

> 并行只读是安全的；并行写必须串行。很多事故的根因不是并发读慢，而是「A 读旧值 → B 写新值 → A 整段写回」把 B 的修改抹掉。

### 2.2 文件信号 + 后台等待唤醒

宿主环境通常提供「后台命令结束 → 通知对应会话」的能力。方案把这一能力变成通用的事件总线：

```text
写信号（原子） ──► 后台 wait-* 检测到条件、退出 0 ──► 宿主发任务完成通知 ──► 会话被唤醒
```

- 信号按 `<任务>/<阶段>-r<轮次>.json` 分文件存放，**写一次、不可覆盖**；
- 写入一律「临时文件 + `os.replace`」，读者永远不会看到半截 JSON；
- 等待进程不轮询业务状态、不改业务文件，只消费信号；
- 所有等待循环带 `--poll`（默认 2s）与 `--timeout`（0 表示常驻），由宿主决定后台运行。

这样既不需要常驻服务，也不需要端口或权限；代价是秒级延迟（由 `--poll` 控制），对「人在回路」的协作完全够用。

### 2.3 PID 独占锁与残留进程自愈

每个等待循环启动时在 `run/` 创建 `O_CREAT | O_EXCL` 的 PID 锁。异常退出可能留下锁或孤儿进程，因此引入两层防护：

1. **自检（`guard_lock`）**：每轮轮询核对「锁文件存在且其中 PID 等于自己」，否则输出 `STALE_LOCK_EXIT` 并立即退出 0。于是 `clean-lock` 删除锁后，旧进程最多一个轮询周期就自杀，不会误吃后续信号。
2. **释放只删自己的锁（`release_lock`）**：比对 PID，防止多进程交接时误删新进程的锁。
3. **`watchdog`**：比对锁中 PID 与存活进程，输出 `OK / NO_PID / DEAD_PID`，`--clean` 只清死 PID 锁，`--kill` 只列进程供人工核对。

### 2.4 业务状态机，而非「有锁=在线」

执行任务时等待进程会退出、派工锁会释放，此时若用「锁是否存在」判断在线，会把正在干活的人误判为掉线。方案把窗口状态独立出来，由调度动作**原子写入**：

```mermaid
stateDiagram-v2
    [*] --> idle: 名册初始化
    idle --> assigned: assign / rework-assign
    assigned --> working: ack
    working --> in_review: deliver
    in_review --> idle: conclude pass / accept-confirm
    assigned --> idle: close（手工关闭，不计数）
    assigned --> assigned: auto-recover 改派
    working --> retired: 达上限且用户批准
    retired --> [*]
```

要点：

- 状态文件 `run/window-state-<window>.json` 带时间戳与当前任务；
- `assigned` 有可配置的 **ACK 宽限期**（默认 300s），宽限期内绝不判掉线、绝不改派；
- `presence` 汇总全部窗口与角色在线情况；`auto-recover` 只把「异常窗 + 未 ACK + 超宽限期」的任务改派给在线待命窗，且原派工文件移入 `dispatch/reassigned/<时间>/` 留痕并记录 `originalWindow`，不污染完成计数。

### 2.5 三道关与显式返工

「开发者自测通过」不等于「验收通过」。方案把审查拆成职责清晰的关卡：

```mermaid
sequenceDiagram
  participant W as worker
  participant CR as code-reviewer
  participant QR as qa-reviewer
  participant AS as assistant
  participant D as director

  W->>CR: deliver-rN
  CR->>CR: 代码向审查 + 报告/问题清单
  alt 代码向 fail
    CR-->>W: conclusion=fail + rework-request
    D->>W: rework-assign（显式分派 rN+1）
  else 代码向 pass
    CR-->>QR: conclusion=pass
    QR->>QR: 实现向实测 + 截图/日志证据
    alt 实现向 fail
      QR-->>CR: review-return（scope=implementation_only + evidence）
      CR-->>D: 汇总整改方案 → rework-request
    else 实现向 pass
      QR-->>AS: qa-pass
      AS-->>D: accept pass（或 fail → review-return）
      D->>D: accept-confirm 结单并累加 tasks_done
    end
  end
```

设计上刻意做了三件事：

- **实现向 fail 只提交实现问题与证据，不审代码、不改代码**；退回信号由代码审查角色独占汇总，避免多渠道重复返工；
- **任何 fail 都不直接唤醒原窗口返工**，只产出 `rework-request`，由协调窗口评估工作量与归属后签发 `rework-assign`；下一轮 `deliver` 若没有对应 `rework-assign` 会被硬拦截；
- **`conclude pass` 是硬校验**：`p0=0`、`p1=0`，且审查目录里 `review-report.md` 与 `issue-list.md` 必须真实存在；同一轮结论不可覆盖。

最终结果不是「约好不改」而是「想改也改不了」。

### 2.6 用户侧输入通道与权限门

问题汇总通道（`issue-add → issue-digest → issue-confirm → issue-push`）与生产交付链**完全隔离**：不进执行者名册、不参与 `deliver/conclude/accept`，只有用户显式 `issue-confirm` 产出 `digest-confirmed.json` 后才允许 `issue-push` 发出事件。自动循环永不跳过最终验收，永不自行扩大写范围或修改协作规则本身。

---

## 3. 失败模式与对策

| 失败模式 | 检测方式 | 对策 |
|---|---|---|
| 两个窗口写同一文件 | 任务卡写范围重叠、哈希不符 | 单写者 + 共享文件 owner + `preflight` |
| 信号写到一半崩溃 | 读者解析 JSON 失败 | `os.replace` 原子写 + 临时文件 |
| 等待进程残留、锁已清理 | `watchdog` 报有进程无锁 / 有锁无进程 | `guard_lock` 自杀 + `watchdog --clean` |
| 派单后窗口掉线 | 超 ACK 宽限期无状态 | `auto-recover` 留痕改派 / `HOLD` 告警 |
| 审查 pass 但报告缺失 | `check_review_artifacts` | 拒绝落 pass 结论 |
| 自行发起下一轮返工 | `deliver` 校验 `rework-assign-rN` | 硬拦截，exit 2 |
| 手工关闭污染完成计数 | `close_task(count=False)` | 只有真实 pass 结单才累加 `tasks_done` |
| 敏感信息随信号外泄 | 信号字段白名单化 | 只存 ID/路径/摘要/计数；上下文提示禁止明文凭据 |

---

## 4. 取舍与适用边界

- **适合**：多对话窗口/多代理并行开发、需要人工最终验收、希望零基础设施的自组织团队。
- **不适合**：毫秒级实时调度、跨机器大规模节点、要求强一致事务的场景——那种需求请用消息队列与正式数据库。
- **有意不做**：自动拉起已关闭的聊天会话（属于宿主 GUI 层能力）；`auto-recover` 只能改派给在线窗口并告警，不能凭空恢复窗口。
- **刻意保持薄**：工具只处理信号、锁、状态与事件；写范围、契约冻结与最终验收由窗口协议与人的确认保证。
