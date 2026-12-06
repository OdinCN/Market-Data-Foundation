# 统一 A 股交易日历 GET 兼容

本切片基于 `4a88bedfb5f5193dc56e815825b1cf63a9d63040`，对照参考实现
`2b51df4d` 的日历读投影及 GET 路径清单；参考 HTTP parity 文件未包含日历
响应逐字段比较，因此不将其当作日历响应等价证据。所有新增测试使用合成日历、
SQL 结果及任务回执，不包含生产样本。

## 实际读合约

资产固定为 `mdf.market.ashare.trading-calendar`，单一全市场安排，不接受市场筛选。
公共 `create_timeseries_preview(..., calendar_read_host=...)` 始终登记以下 GET：

| 路径前缀 `/api/r5/tdx/calendar` | 参数与结果 |
| --- | --- |
| `/query` | 必需 `start/end`，可选 `as_of/offset/limit`；保留 `asset/revision/start/end/as_of/provider_requests/rows/total/offset/limit/next_offset/summary/years/history_error` |
| `/preview` | 只接受 `start/end`，当前截止、`limit=1`，汇总仍覆盖完整区间，不读取成交证据 |
| `/status` | 当前上海年份的默认区间、实际已发布年度、独立策略观测；本切片 `write_eligible=false` |
| `/help` | 资产、官方绑定和来源说明，无需数据绑定；明确只读 |
| `/jobs` | 已绑定目录的原 JSON 回执列表，按原 `created_at/request_id` 倒序 |
| `/jobs/{identity}` | 规范 UUID 对应的原回执；不重写状态、编号或时间 |
| `/strategy` | 显式只读回调提供的原策略观测，固定策略 ID `ashare-calendar-official`，本装配写资格为 false |

日期闭区间为 1990-01-01 至 2100-12-31；分页从 0 开始，默认 100、最大 1000。
未知参数与重复参数为 400；必需参数缺失及 FastAPI 整数解析失败为 422。
`as_of` 必须带时区，年度发布在 `available_at <= as_of` 时可见；同一年度先选
截止时最新版本，再核定其官方来源。`revision=r1` 是读协议修订，不是年度版本号；
年度身份继续由 `year + available_at` 表达。翻页须固定区间与返回的 `as_of`。

沿用旧读投影：年度官方证据与追加安排、跨年休市覆盖分别处理；无官方年度时
`is_open=null`，不按周末推定休市。每行保留 `day/is_open/reason/evidence_state/
available_at/history_state/markets_with_positive_volume`。`summary` 汇总整个区间，
不随分页变化；`years` 保留年度证据、来源、确认状态与年交易日数。跨年休市可由下一
年度发布拥有，但 `years` 仍只列请求区间年度，这是原读合约的限制。

正成交量核验独立使用 `PgStore.market_trade_counts` 的已发布、纠错及现金股票范围选择，
仅查询当前输出页，沿用同一 `as_of`。计数按 `sz/sh/bj` 返回，分别得到
`CONFIRMED_OPEN/PLANNED_CLOSED_WITH_TRADES/OBSERVED_OPEN_NO_PLAN`；无成交证明为
`UNVERIFIED`，不会把无成交当作休市。缺成交绑定时仍返回官方安排，
`history_error=calendar_history_read_not_configured`；已绑定读取失败仅返回异常类名，
不泄露原始异常消息。空页不打开成交输入。

## 公共装配和惰性输入

`CalendarReadHost` 分别接收 `calendar_scope/history_scope/jobs/strategy_reader/clock`。
前两个是上下文管理器工厂，构造 host 和登记路由时不读取数据。旧惰性日历对象可在
`calendar_scope` 进入时才获取；需提供 `trading_calendar_publication(year, as_of=...)`
与 status 使用的 `published_calendar_years(as_of=...)`。只有布尔交易日映射的输入
不足以满足年度证据合约，不能从日线运行时默认为它补配另一命名空间。

`calendar_pg_host(connector, history_connector=..., jobs_directory=...,
strategy_reader=...)` 复用公共 `PgStore`。连接器均由 Host 显式传入，没有默认地址、
凭据、目录或备用 provider。年度读取在同一 `REPEATABLE READ READ ONLY` 事务中执行，
绑定 `mdf_tdx_daily.p0_trading_calendar`；成交连接器独立授权，其读方法已有只读事务。
即使两个连接器相同，也必须分别显式提供才启用两种能力。

本读投影复用年度 `year_sessions`，不自动把任何已安装 `mdf_calendar.days_at` 当作
年度证据绑定。若旧惰性输入来自其他日历命名空间，Host 应提供对应年度读 scope。
现有 `lookup_calendar_day` lineage 的 installed-function 绑定及原件核验保持原契约，
本次没有新增 lineage 路由，也没有把 `revision` 伪造成 UUID。

现有 launcher 增加可选 `--calendar-read-factory module:factory`，从受信模块加载
一个返回 `CalendarReadHost` 的无参工厂；模块负责持有合法读绑定，加载不应启动执行器。
不传该参数时无日历读依赖，不要求 `--tdx-state-directory`、驱动或上游 endpoint。
模块名经语法校验，未使用私有绝对导入路径。

任务目录绑定只使用 `CalendarJsonJobs`：不创建目录、不写配置、不加锁、不恢复作业；
只枚举 UUID JSON，忽略配置等非回执文件；回执身份/资产不匹配、损坏或软链接返回读取失败。
现有目录中的无记录编号为 404，非法 UUID 为 400。
策略只有显式 `strategy_reader` 才可用；没有 systemctl 探测、默认启用推断或旧定时器装配。

缺年度、任务或策略绑定时，对应 GET 返回 `503 + classification`，help 仍可读。
年度可读但策略缺失时，status 返回 200 与年度事实，嵌套 `strategy` 明确记录不可用原因，
`capability_enabled=null`，不伪造能力已启用。绑定后的存储故障返回分类 503；不回显
凭据、路径或原始驱动错误。所有作业/策略 POST 均未登记，公共边界返回 405。

## 验证范围与不足

确定性回归覆盖正常 GET、发布与更正截止前后一微秒、成交可见边界、分页/空页、
跨年休市、未知年度、参数错误、绑定缺失和读取失败、原 JSON 回查、策略独立观测、
公共装配与 launcher 可选传参。使用真实公共 PgStore 方法和合成 SQL 结果，禁止网络连接。

本检出完成 `ruff check .`、`ruff format --check .`、含未跟踪文件的 repository hygiene
和 `git diff --check`。相关 pytest 结果为 **248 passed**，其中新增日历回归 24 项；
其余覆盖已有日历发布/lineage/replay、公共装配、只读 host、名册、板块统计和股票周线。
测试使用 uv 管理的 Python 3.14.8，锁文件及依赖未改变。

本沙箱的默认 TestClient 在启动 portal 时挂起，最小 FastAPI 示例及未改动的既有 HTTP
测试均可复现。上述通过结果使用测试进程内的临时 runner：将
`selectors.EpollSelector.select` 的等待上限设为 1 ms，再调用 `pytest.main`；
不改变其返回结果、ASGI 请求或存储逻辑。未将此环境适配写入产品或测试全局配置，
不声称默认 runner 已正常通过。

此切片没有作业 POST、旧写执行器、定时器控制、生产绑定配置、部署或运行服务。
依照本任务限制，没有访问实际数据库/上游，也没有启动浏览器或进行在线工作台验收；
SQL 执行权限、真实 schema、原件可读性及实际策略观测仍需后续显式授权环境验证。
未新增 UI 入口或采集按钮，现有 lineage 仅运行合成回归，不声称实库等价。
