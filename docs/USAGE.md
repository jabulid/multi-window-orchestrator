# 使用方法

本指南假设你已经在项目根目录，且 Python 3.10+ 可用（`python -m mwo --help` 能正常输出）。所有命令均可直接执行，不需要启动服务。

---

## 1. 角色与职责

| 角色（默认 ID）         | 所属窗口  | 只做什么                             | 绝不做什么              |
| ----------------- | ----- | -------------------------------- | ------------------ |
| `director`        | 1 个   | 选预设、派单、签发返工、批复下班、最终结单            | 不写业务代码             |
| `worker-1..N`     | N 个   | 领单 → ACK → 在认领范围内完成 → 交付 → 按清单返工 | 不改名册/契约/他人文件、不自行返工 |
| `code-reviewer`   | 1 个常驻 | 代码向只读审查、写报告/问题清单、落结论、汇总退回        | 不修代码、不扩范围          |
| `qa-reviewer`     | 可选常驻  | 实现向实测（浏览器/运行时），fail 必须附证据目录      | 不审代码、不改代码          |
| `assistant`       | 可选常驻  | 复核证据真实性，给出最终验收意见                 | 不派工、不改状态           |
| `issue-assistant` | 可选常驻  | 接收用户问题/需求、汇总、等待用户确认后推总监          | 不进名册、不参与交付链        |

一个窗口一张任务卡；一名 worker 同时最多一个未结单任务。

---

## 2. 启动一轮协作

### 2.1 选预设并建名册

```bash
python -m mwo preset --list
python -m mwo preset --apply minimal --reset-counters
```

`minimal` = 2 worker + 代码审查 + 总监；`standard` 增加实测审查；`full` 再增加复核与问题汇总助理。也可手工调整名册：

```bash
python -m mwo staff --list
python -m mwo staff --add worker-3,worker-4 --status backup
python -m mwo staff --promote worker-3
python -m mwo staff --set-max-tasks worker-1 --max-value 8
```

### 2.2 各窗口后台挂起等待

**每个角色在自己的会话/终端里后台运行对应命令**（宿主需支持「后台进程结束即通知会话」）：

```bash
# director（超时触发巡更与自动改派，也可设 0 常驻）
python -m mwo wait-event --poll 2 --timeout 600

# worker（每个 worker 一个窗口）
python -m mwo wait-assignment --window worker-1 --poll 2

# code-reviewer（常驻）
python -m mwo wait-delivery --poll 2

# standard / full 还需要：
python -m mwo wait-qa-review --poll 2          # qa-reviewer
python -m mwo wait-acceptance --poll 2         # assistant（仅 full）
python -m mwo wait-issue --poll 2              # issue-assistant（仅 full，可选）
```

退出码：`0` 正常唤醒或退休，`2` 参数/协议错误或锁冲突，`3` 等待超时，`130` 手动中断。

### 2.3 提交前预检

```bash
python -m mwo preflight
```

输出 `PREFLIGHT_OK` 才允许派单/交付/落结论；若报 `STANDBY_LOCK ... MISSING`，说明对应窗口没挂起或后台进程已退出。`preflight` 会豁免处于 `assigned/working/in_review` 状态的 worker（他们在干活，不需要待命锁）。

---

## 3. 一轮完整闭环

以 `standard` 预设为例，任务 ID `demo-01`，开工包 `briefs/demo.md`。

### 3.1 总监派单

```bash
python -m mwo assign --task demo-01 --window worker-1 \
  --pack briefs/demo.md --title "示例功能"
```

worker-1 的 `wait-assignment` 退出并输出 `ASSIGNMENT task=demo-01 pack=briefs/demo.md`。

### 3.2 执行方领单与交付

```bash
python -m mwo ack --window worker-1 --task demo-01
# ... 按开工包的写范围/不碰清单完成开发与自测 ...
python -m mwo deliver --task demo-01 --round 1 \
  --summary "完成初版" --request reviews/demo-01/r1/request.md \
  --rollback "改动前备份路径"
```

`deliver` 会校验：存在派工、已 ACK、窗口匹配；N>1 必须存在 `rework-assign-rN.json` 且上一轮结论为 fail。

### 3.3 代码审查

code-reviewer 的 `wait-delivery` 输出 `DELIVERY task=demo-01 round=1 ...`，按任务卡核验范围、契约、证据，产出两份文件：

```text
reviews/demo-01/r1/review-report.md
reviews/demo-01/r1/issue-list.md
```

然后落结论：

```bash
python -m mwo conclude --task demo-01 --round 1 --verdict fail \
  --p0 0 --p1 1 --p2 0 --reason "边界条件未处理" \
  --report-dir reviews/demo-01/r1
```

- `pass` 必须 `--p0 0 --p1 0` 且上述两份文件真实存在；
- `fail` 必须给出 P0/P1 或 `--reason`；同时自动写 `rework-request-r1.json`；
- 结论**写一次**，同轮不可覆盖。

### 3.4 显式返工分派（fail 时）

```bash
python -m mwo rework-assign --task demo-01 --round 1 --window worker-2 \
  --note "由 worker-2 按问题清单整改"
```

worker-2 重新执行 `ack` 与 `deliver --round 2`，code-reviewer 再落 `conclude --round 2`。建议单任务最多 3 轮，连续不通过交人工裁决。

### 3.5 实现向实测与最终确认（standard / full）

代码向 `pass` 后，qa-reviewer 被 `wait-qa-review` 唤醒：

```bash
# 通过
python -m mwo qa-review --task demo-01 --round 2 --result pass \
  --evidence evidence/demo-01

# 不通过：必须给出证据目录（截图/日志），只提实现问题
python -m mwo qa-review --task demo-01 --round 2 --result fail \
  --evidence evidence/demo-01 --reason "实测按钮无响应"
```

fail 会写 `review-return-r2.json` + `rework-request-r2.json`，code-reviewer 的 `wait-review-return` 被唤醒汇总整改方案，再由总监 `rework-assign` 分派下一轮。

`full` 预设下 assistant 随后复核：

```bash
python -m mwo accept --task demo-01 --round 2 --result pass
```

最后由总监确认结单（只有真实 pass 才累加 `tasks_done`）：

```bash
python -m mwo accept-confirm --task demo-01 --round 2
```

`minimal` 预设没有后续关卡，代码向 `pass` 即自动结单；`standard` 预设需 qa-pass 后 `accept-confirm`。

---

## 4. 值守与运维命令

```bash
python -m mwo presence                 # 一屏看全部窗口与角色在线状态
python -m mwo auto-recover --dry-run   # 预览掉线改派
python -m mwo auto-recover             # 实际改派（原派工留痕到 dispatch/reassigned/）
python -m mwo watchdog --clean         # 清死 PID 锁并报告 CLEAN
python -m mwo clean-lock               # 仅在确认无等待进程时清全部锁
python -m mwo status                   # 列出信号、派工与锁
python -m mwo events --tail 30         # 查看事件日志
```

下班申请流程：worker 达到 `max_tasks` 时 `wait-assignment` 输出 `RETIRE_REQUEST` 与 `RETIRE`，总监征询用户后批复：

```bash
python -m mwo retire-approve --window worker-1 --decision retire
python -m mwo retire-approve --window worker-1 --decision overtime --max-tasks 7
```

手工取消任务用 `close`，它**不会**累加完成计数：

```bash
python -m mwo close --task demo-01 --note "需求取消"
```



---

## 5. 用户侧问题汇总通道

与生产交付链独立，适合收集实测反馈：

```bash
python -m mwo issue-add --batch b1 --kind problem --text "导出按钮无响应"
python -m mwo issue-add --batch b1 --kind requirement --text "希望增加快捷键"
python -m mwo issue-digest --batch b1 --title "第一轮实测反馈"
# 用户核对汇总后，必须显式确认：
python -m mwo issue-confirm --batch b1 --confirmed-by owner
python -m mwo issue-push --batch b1
```

`issue-push` 未确认会被拒绝；推送后发 `issue_summary_confirmed` 事件唤醒总监开单。`wait-issue` 会对该事件作出响应。

---

## 6. 命令速查

| 分组    | 命令                                                                                                     |
| ----- | ------------------------------------------------------------------------------------------------------ |
| 预设与名册 | `preset --list/--apply`、`staff --add/--list/--promote/--retire/--set-max-tasks`                        |
| 派工    | `assign`、`ack`、`wait-assignment`、`wait-event`、`retire-approve`、`close`                                 |
| 交付与审查 | `deliver`、`conclude`、`qa-review`、`accept`、`rework-assign`、`accept-confirm`                             |
| 等待循环  | `wait-delivery`、`wait-conclusion`、`wait-qa-review`、`wait-review-return`、`wait-acceptance`、`wait-issue` |
| 问题通道  | `issue-add`、`issue-digest`、`issue-confirm`、`issue-push`                                                |
| 运维    | `preflight`、`presence`、`auto-recover`、`watchdog`、`status`、`events`、`clean-lock`                        |
| 自测    | `python -m unittest discover -s tests -v`                                                              |

---

## 7. 排错

| 现象                                            | 原因                                    | 处置                                                                |
| --------------------------------------------- | ------------------------------------- | ----------------------------------------------------------------- |
| `PREFLIGHT_FAIL ... MISSING`                  | 对应角色没后台挂起，或进程已退出                      | 回到该窗口重挂对应 `wait-*`                                                |
| `lock busy`                                   | 同角色重复挂起                               | 每个角色只挂一个 `wait-*`；确认旧进程结束后再清锁                                     |
| `PRESET_APPLIED` 后仍派不出单                       | 名册状态为 `backup/retired` 或达 `max_tasks` | `staff --promote` 或 `retire-approve --decision overtime`          |
| `WATCHDOG ISSUES`                             | 残留陈旧锁                                 | `watchdog --clean`，若仍有活进程无锁则人工核对 PID                              |
| `no assignment` / `has not been acknowledged` | 跳过了派工或 ACK                            | 按 `assign → ack → deliver` 顺序执行；独立模式可给 `deliver` 加 `--standalone` |
| `round N>1 requires ...`                      | 自行发起下一轮                               | 先由审查/实测产出 `rework-request`，再由总监 `rework-assign`                   |
| `pass requires p0=0 and p1=0`                 | 未关闭阻断项                                | 修复问题后重审，禁止调低计数绕过                                                  |
| 窗口关闭/工作台重启                                    | 后台等待被终止                               | 恢复后运行 `status`/`presence`，按未处理信号重新挂起对应 `wait-*`                   |

> 纪律提醒：不要让「信号已写」替代实际产物；结论的权威依据是 `reviews/<task>/r<N>/review-report.md` 与 `issue-list.md`。

---

## 8. 一键部署口令

把下面这一句话直接发给你的 AI 编码助手 / Agent 工具，它会按本指南自动完成安装、自检与各角色窗口挂起：

```text
请把 Multi-Window Orchestrator 仓库放到当前工作目录，先读 README.md、docs/USAGE.md 和 docs/CONFIGURATION.md，然后按 standard 预设执行 `python -m mwo preset --apply standard --reset-counters` 和 `python -m unittest discover -s tests -v`，为 director、worker、code-reviewer、qa-reviewer、assistant 各自开独立后台会话并用 run_in_background=true 挂起对应的 `python -m mwo wait-*` 等待循环（收到唤醒通知后严格按 USAGE.md 的角色职责继续闭环），最后执行 `python -m mwo watchdog --clean`、`python -m mwo preflight`、`python -m mwo presence` 自检并汇报预设名、各窗口在线状态与派单入口；全程只操作状态目录和文档/模板，不改业务代码，不跳过任何确认门。
```

- 想用更轻或更全的拓扑，把口令中的 `standard` 换成 `minimal` 或 `full` 即可；
- 若 agent 只支持单会话，它会退化为「挂起主等待循环 + 按需执行单轮闭环」，此时按第 2、3 节手工分窗更稳妥；
- 口令中的仓库名可按你实际克隆的目录名替换，状态目录可通过 `MWO_STATE` 指定（见 [配置指导](CONFIGURATION.md)）；
- 需要一屏实时观测窗口状态、信号流与待命锁时，可搭配配套只读监控台 [mwo-live](https://github.com/jabulid/mwo-live)：`MWO_STATE=<状态目录> python -m mwo_live`，浏览器打开 `http://127.0.0.1:17645/`（只读，不影响本工具闭环）。
