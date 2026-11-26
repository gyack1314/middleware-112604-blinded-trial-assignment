# 跨站盲实验的配额分配与呈现确认

序列标识由计划端使用，演练消息不代表真实人员或采集。可用性与秒点均以到达顺序解释。

本仓库现在包含一个只依赖 Python 3.11 标准库的分配中间件：

- 按试验组（stratum）和序列名额做保守均衡；
- 持久化“已呈现 + 仍可能呈现的预留”，超时或 `unknown` 不会重发名额；
- 用不可猜测的一次性 `presentation_ref` 接待站点，顺序 `assignment` 编号只留给计划/演练/负责人接口；
- 同一参与者在同一试验、不同站点签到也不会得到第二个有效名额；
- 同一 `request` 重放返回首次决定，包括首次的名额耗尽/站点不可用错误；
- 支持素材暂停、终态冲突冻结、负责人裁定；
- 组结束后按收口范围揭盲，并列出尚缺的终态类别；
- JSON 文件原子持久化，重启后可恢复引用、幂等记录和当前入口；
- 提供 Python API、JSONL 演练执行器和标准库 HTTP 服务。

## 输入消息

每个 JSONL 文件是一段独立输入记录。每行包括整数秒点 `at`、消息名称 `kind` 与对象 `record`。`at` 代表中间件收到消息的时刻，同一秒内按行序提交。业务时间和对应回执引用写在 `record` 中。

- **plan**　declare trial 的每个 stratum 所用 sequences、cap、tie 顺序及站点范围。
- **arrive**　site 为 participant 在 trial 上登记 stratum，request 是签到请求。
- **show**　接待端报告 assignment 已实际呈现。assignment 在同一试验按成功授予编号。
- **return_slot**　接待端声明 assignment 的 state，never 或 unknown。never 表示已证明未呈现。
- **pause**　暂停 sequence 的新安排。
- **end**　运营将指定 stratum 移出接待范围。
- **reveal**　分析方申请 stratum 的最终序列视图。
- **restart**　协调服务重启。
- **inspect**　查站点或试验组。

示例：

- `examples/uncertain-slot-at-close.jsonl`
- `examples/slot-not-reused-across-sites.jsonl`

## 快速验证

```bash
python3 scenario_reader.py examples
python3 -m unittest discover -v

# 输出每条消息对应的 JSON 回执
python3 -m allocation_middleware scenario examples/*.jsonl

# 把持久化状态写到文件，便于真正重启进程
python3 -m allocation_middleware --state /tmp/allocation-state.json \
  scenario examples/uncertain-slot-at-close.jsonl
```

也可以直接使用兼容入口：

```python
from middleware import AllocationMiddleware

service = AllocationMiddleware("allocation-state.json")
service.plan({
    "trial": "trial-local",
    "stratum": "behavior",
    "sequences": {"X": 10, "Y": 10},
    "tie": ["X", "Y"],
    "sites": ["east", "west"],
    # 可选："site_windows": {"east": [[0, 100]]},
    # 可选："analysts": ["analysis-team-a"],
    # 可选："reveal_at": 120,
    # 可选："materials": {"X": {"stimulus": "local-a.json"}},
})

decision = service.arrive(
    trial="trial-local",
    stratum="behavior",
    site="east",
    participant="local-participant-001",
    request="client-request-uuid",
    at=12,
)
ref = decision["presentation_ref"]

service.show(trial="trial-local", presentation_ref=ref, at=20)
service.end_stratum("trial-local", "behavior", at=100)
view = service.reveal("trial-local", "behavior", analyst="analysis-team-a", at=101)
```

`dispatch(message)` / `handle(message)` 可直接处理 JSONL 中的整行对象，并把业务错误转换成：

```json
{"ok": false, "error": {"code": "stratum_quota_exhausted", "message": "...", "details": {}}}
```

常见错误码包括 `missing_information`、`site_unavailable`、`stratum_ended`、
`stratum_quota_exhausted`、`no_allocatable_sequence`、`unknown_assignment`、
`idempotency_conflict`、`unauthorized_analyst` 和 `reveal_not_due`。

## 均衡与名额口径

每个序列的当前负载为：

```text
已实际呈现（shown）
+ 已取号待确认（allocated）
+ 暂无法证明的 unknown
+ 终态冲突冻结（conflict_frozen）
```

只有 `return_slot(state="never")` 被确认从未呈现后，才把该名额移出负载。选择序列时：

1. 跳过已暂停素材池；
2. 跳过已达到 `cap` 的序列；
3. 选择当前负载最小者；
4. 负载相同则按计划 `tie` 顺序，再按计划声明顺序。

顺序 `assignment` 仅在 trial 内按成功授予递增，供演练消息、运营检查和负责人定位使用。正常站点 HTTP 响应与站点引用查询只返回：

- `presentation_ref`：本地生成、不可猜测的一次性引用；
- `material`：计划提供或本地生成的中性素材描述；
- 当前状态、是否可呈现和后续入口。

站点引用查询只返回该 `site` 自己的引用。

## 幂等与跨站签到

`arrive` 的 `request` 是幂等键。相同 trial/stratum/request 与相同业务内容重放时，始终返回首次决定；即使首次是“组名额耗尽”或“站点不可用”，之后名额被释放/站点开场，同号重放也不会变成新决定。相同 request 但业务内容不同会返回 `idempotency_conflict`。

同一 `(trial, participant)` 只要还有非 `never_presented` 分配，就在本试验只有这一个有效分配；换站点、换请求编号再次签到不会创建第二个名额。原名额被确认从未呈现后，才允许该参与者重新签到。已经 `shown` 的记录永久保留，退出也不会释放或再安排一次。

## 暂停、unknown 与冲突

- `pause_sequence(trial, sequence)`：停止该序列的新分配；已 `shown` 的记录不变。
- `return_slot(..., "unknown")`：记录“暂无法证明”，名额继续计入保守负载，揭盲时缺少确定终态。
- `show` 后又收到 `never`，或 `never` 后又迟到 `show`：分配进入 `conflict_frozen`，等待 `resolve_conflict(..., resolution="shown"|"never")`。
- 冻结名额仍计入占用，不会变成“新的剩余”；其他序列/素材池继续分配。

## 揭盲范围

`end_stratum` 只关闭接待，不代表账目已经收口。`reveal(trial, stratum)` 返回：

- `final: true`：没有待确认、`unknown` 或冻结占用，给出完整 assignment → sequence 视图；
- `final: false`：只给已经形成确定终态的 closed scope，并通过 `pending`、`missing_terminal_states` 说明欠的是：
  - `presentation_confirmation`：需要 `show` 或 `return_slot(never)`；
  - `definitive_terminal_state`：unknown 后需要确定的呈现/从未呈现终态；
  - `owner_conflict_resolution`：冲突冻结，需要负责人裁定。

省略 `stratum` 调用 `reveal(trial)` 时，已能独立收口的组在 `ready_strata` 中揭盲，未决组在 `blocked_strata` 中说明原因。

## 重启与 HTTP 入口

启动服务：

```bash
python3 -m allocation_middleware serve --host 127.0.0.1 --port 8000 \
  --state ./allocation-state.json
# 或 python3 server.py（读取 ALLOCATION_STATE_PATH/PORT）
```

常用 JSON 入口：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/healthz` | 健康检查 |
| GET | `/v1` | 当前可用入口清单 |
| POST | `/v1/plans` | 发布计划 |
| POST | `/v1/arrivals` | 站点签到/取引用 |
| POST | `/v1/presentations` | 呈现确认（支持 `presentation_ref`） |
| POST | `/v1/returns` | never/unknown 终态 |
| POST | `/v1/pauses` | 暂停素材池 |
| POST | `/v1/endings` | 结束组接待 |
| POST/GET | `/v1/reveals` | 授权揭盲视图 |
| POST | `/v1/messages` | 提交完整 `{at,kind,record}` 演练消息 |
| GET | `/v1/sites/{site}/references` | 重启后查询本站点已取引用 |
| GET | `/v1/trials/{trial}/strata/{stratum}` | 运营检查组态 |

设置 `ALLOCATION_OPERATOR_TOKEN`、`ALLOCATION_ANALYST_TOKEN` 后，写操作和揭盲需要 Bearer Token；未设置时仅适合本地演练。计划中的 `analysts` 名单仍会约束具体分析身份。

状态文件通过同目录临时文件 + `os.replace` 原子写入，并尽量设置为 `0600`，因为其中包含真实序列映射。

## 读取演练资料

运行环境为 Python 3.11，只使用标准库。在根目录运行以下命令可核对文件格式及读取接口。

```bash
python3 scenario_reader.py examples
python3 -m unittest discover -v
```

资料读取器会按文件统计各类参与方消息的数量。演练记录只描述各参与方交给系统的输入。
