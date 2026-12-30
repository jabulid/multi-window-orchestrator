# 配置指导

所有配置都是纯文本 JSON，改完即可生效，无需编译或重启服务。

---

## 1. 目录与状态位置

```text
<项目根>/
├── config/presets.json        # 窗口拓扑预设（手工编辑）
├── briefs/                    # 建议存放任务开工包
├── reviews/<task>/r<N>/       # 建议存放审查报告与问题清单
├── evidence/<task>/           # 建议存放实现向实测证据
└── .mwo/                      # 运行时状态（建议加入 .gitignore）
    ├── signals/<task>/        # 写一次的信号 JSON
    │   ├── delivery-r<N>.json
    │   ├── conclusion-r<N>.json
    │   ├── qa-pass-r<N>.json / qa-reject-r<N>.json
    │   ├── review-return-r<N>.json
    │   ├── acceptance-r<N>.json
    │   ├── rework-request-r<N>.json
    │   └── rework-assign-r<N>.json
    ├── run/                   # PID 锁、窗口状态机、总监游标、退休申请
    │   ├── *.lock
    │   ├── window-state-<window>.json
    │   ├── working-<window>.json
    │   ├── director-cursor.json
    │   └── retire-request-<window>.json
    └── dispatch/              # 名册、派工、ACK、结单、事件、问题汇总
        ├── staff.json
        ├── assignments/<task>.json
        ├── acks/<task>.json
        ├── closed/<task>.json
        ├── reassigned/<时间>/
        ├── events.jsonl
        └── issues/<batch>/
```

运行时状态目录由 `MWO_STATE` 决定，默认为 `<MWO_ROOT>/.mwo`。`MWO_ROOT` 默认是包目录的上级（即项目根），同时是所有 `--pack/--request/--report-dir/--issues/--evidence` 路径的边界：**路径必须落在 `MWO_ROOT` 内**，防止信号指向项目外文件。

---

## 2. 环境变量

| 变量 | 默认值 | 作用 |
|---|---|---|
| `MWO_ROOT` | 包目录的上级 | 项目根；相对路径解析基准与路径围栏 |
| `MWO_STATE` | `<MWO_ROOT>/.mwo` | 信号、锁与派工状态目录；可用绝对路径隔离演练或测试 |
| `MWO_POLL` | `2` | 所有 `wait-*` 的默认轮询秒数 |
| `MWO_ACK_GRACE_SECONDS` | `300` | `assigned` 状态的 ACK 宽限期；期间 `presence`/`auto-recover` 不判掉线 |
| `MWO_MAX_TASKS` | `5` | `staff --add` 时新增执行者的默认单班次任务上限 |

示例（把状态隔离到临时目录做演练，不影响真实数据）：

```bash
MWO_STATE=/tmp/mwo-sandbox python -m mwo status
```

---

## 3. 窗口拓扑预设（`config/presets.json`）

```json
{
  "active_preset": "standard",
  "presets": {
    "standard": {
      "label": "Standard: 3 workers + code reviewer + QA reviewer + director",
      "workers": ["worker-1", "worker-2", "worker-3"],
      "code_reviewer": "code-reviewer",
      "qa_reviewer": "qa-reviewer",
      "director": "director"
    }
  }
}
```

| 字段 | 是否必需 | 影响 |
|---|---|---|
| `active_preset` | 是 | 决定启用哪套拓扑；`preflight`、`conclude`、`accept-confirm` 都读取它 |
| `workers` | 是 | `preset --apply` 同步到 `staff.json`，在岗集合 |
| `code_reviewer` | 建议 | 代码向审查与退回汇总窗口 |
| `qa_reviewer` | 可选 | 启用后 `preflight` 检查 `wait-qa-any.lock`，`accept-confirm` 要求 `qa-pass` |
| `assistant` | 可选 | 启用后 `conclude pass` 不自动结单，`accept-confirm` 要求 `acceptance=pass` |
| `issue_assistant` | 可选 | 仅作角色登记，其等待锁**不进** `preflight` 强制检查 |
| `director` | 建议 | 协调窗口名（文档说明用途，不参与 ACK） |

应用预设：

```bash
python -m mwo preset --list
python -m mwo preset --apply full --reset-counters
```

`--apply` 会把 `active_preset` 写回 `config/presets.json` 并同步 `staff.json`（自动备份为 `staff.json.bak-preset-<时间>`），不动派工、信号与完成历史；`--reset-counters` 额外清零 `tasks_done` 并把 `max_tasks` 恢复默认。窗口 ID 规范为 2–40 位 ASCII 字母、数字、`_`、`-`，且首字符为字母或数字。

### 自定义拓扑建议

- 只有 1 个代码审查角色时，把 `qa_reviewer` 留空即可退化为「派工 → 交付 → 审查 → 结单」两级链路；
- 需要人工最终验收时启用 `assistant`，让 `accept-confirm` 卡在最后一道门；
- 想把 worker 改成 `agent-a, agent-b`，在预设的 `workers` 里直接换名，但 `preflight`、`presence`、`auto-recover` 默认识别 `worker` 前缀，改名前请同步调整 `dispatch.py` 中的前缀判断。

---

## 4. 名册文件（`dispatch/staff.json`）

```json
{
  "staff": [
    {
      "window": "worker-1",
      "status": "active",
      "max_tasks": 5,
      "tasks_done": 0,
      "createdAt": "2026-01-01T09:00:00+08:00"
    }
  ],
  "preset": "standard"
}
```

`status` 取值：`active`（可派）、`backup`（需 `--promote`）、`pending_retire`（已提下班申请，不再接新单）、`retired`（不可派）。同一窗口同时只能有一个未结单任务；只有 `conclude pass` 触发的结单会令 `tasks_done + 1`，`close` 只留痕。

---

## 5. 信号格式（仅由工具写入，禁止手改）

`.mwo/signals/<task>/delivery-r1.json` 示例：

```json
{
  "type": "delivery",
  "task": "demo-01",
  "window": "worker-1",
  "round": 1,
  "ts": "2026-01-01T09:30:00+08:00",
  "summary": "完成初版",
  "request": "reviews/demo-01/r1/request.md",
  "rollback": "改动前备份路径",
  "tags": []
}
```

`.mwo/signals/<task>/conclusion-r1.json` 示例：

```json
{
  "type": "conclusion",
  "task": "demo-01",
  "round": 1,
  "reviewer": "code-reviewer",
  "verdict": "fail",
  "p0": 0,
  "p1": 1,
  "p2": 0,
  "reason": "边界条件未处理",
  "reportDir": "reviews/demo-01/r1",
  "issues": "reviews/demo-01/r1/issue-list.md",
  "ts": "2026-01-01T09:45:00+08:00"
}
```

字段只放任务 ID、轮次、路径、摘要与问题计数。**禁止写入密码、Token、Cookie、完整敏感配置**。

---

## 6. 模板与策略挂钩

`templates/` 提供五份可复制改写的 Markdown 模板：

- `task-card.md`：写范围、不碰清单、依赖契约、验收标准、回滚点；
- `review-request.md`：基线、改动哈希、自测证据、已知限制；
- `review-report.md`：范围核查、逐项验收、证据索引与遗留风险；
- `issue-list.md`：P0/P1/P2 问题单列，每条含复现、期望与验收方法；
- `handoff.md`：班次/窗口交接快照与在途任务清单。

`deliver --tags "foo,bar"` 会把标签写入交付信号，便于按团队策略做外部校验或统计；当前版本不对标签内容做强制拦截，可在 `cmd_deliver` 中加入自定义硬闸门（例如提交前清零检查、对照表存在性检查）。

---

## 7. 跨平台与注意事项

- **Windows**：`watchdog` 用 `tasklist` 列进程，PID 存活检测调用 `OpenProcess`；
- **Linux / macOS**：使用 `os.kill(pid, 0)` 与 `ps`；
- **窗口必须保持打开**：关闭会话会终止后台等待，恢复时先看 `status`/`presence` 再重挂对应 `wait-*`；
- **常驻等待不要设很短的 `--timeout`**：默认 `0` 表示不限；超时返回 `3` 需人工恢复；
- **审查角色轮换**：在 `.mwo/run/retire-reviewer.flag` 写入原因，`wait-delivery` 下个轮询周期输出 `RETIRED` 并释放锁；新角色启用前删除该标志；
- **清理锁之前务必确认没有等待进程**：否则旧进程虽会自检退出，仍建议按 `presence → watchdog --clean → clean-lock` 的顺序收口。
