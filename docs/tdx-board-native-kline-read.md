# 通达信普通板块原生 K 线本地读口

资产 `mdf.market.tdx.sector.daily.native@r1` 使用一个工作台查询原生日 K 和原生周 K。可从板块名录已验证的普通板块跳转，查询使用完整身份，例如 `tdx:board:sh:880302`。统计指数的字段含义见板块名录详情。

- `GET /api/r5/tdx/sector/daily/query` 接受 `period=1d|1w`，支持单板块和横截面。提供成对的 `start`、`end` 时按闭区间查询，两者相同可查一个日期。周 K 将日期映射到所处交易周，保留原生周起止、原生日、实收时刻、发布时点和收周状态。周线 `day` 可作周内单日期别名，同时给出区间时须与该日一致。
- `GET /api/r5/tdx/sector/daily/instruments` 查询普通板块选择器。筛选分类可用 `all`、`industry`、`concept`、`style` 和 `region`。
- 带时区的 `as_of` 是行情和名录共同的可见截止。后续页沿用首查截止、`board_version` 及返回的行情版本。当日线结果跨发布时使用行级发布身份和首查截止实现稳定翻页。周线使用同一已选原生发布。
- `identity_evidence=published_directory` 表示所钉名录可证该行的身份和名称。 `retained_identity` 表示普通行情关系留存该原生代码，所钉名录没有对应证据，名称留空。行情横截面覆盖本地行情留存。
- `GET /api/r5/tdx/sector/daily/help` 提供请求和返回字段说明。工作台显示实际请求、curl、原始响应、HTTP 状态、耗时和北京时间完成时刻。

价格单位有证据时按原整数除以 1000 展示指数点。已确认成交量单位为手，原成交额按千分之一元转换。无证据的量额和单位保持空值或原语义。以 `is_final` 标记是否收周。

服务显式指定 `--tdx-board-kline-public-schema` 后，使用获准的关系连接读取已存在的 `members_at`、`daily_at` 与 `weekly_at`。查询在可重复读只读事务内完成，来源请求为零。本地无留存时如实返回空行。统计观测、行情回源、采集、部署和生产授权由其他事务处理。

## 普通板块原生周 K 兼容读口

在同一个 `board_kline_router` 恢复以下 GET 路由，复用同一 `read_session`、`BoardKline` 和 `PostgresBoardKlineStore`，不另建行情读取、重新聚合日线或访问来源：

| 路由 | 实际合约 |
| --- | --- |
| `/api/r5/tdx/sector/weekly/query` | 默认 `period=1w`，兼容 `week`；仅普通板块。 |
| `/api/r5/tdx/sector/weekly/instruments` | 返回 `code`（如合成代码 `sh889901`）、`market=1`、六位 `instrument`、名录证据及本地留存范围；增加可固定的截止、版本和分页。 |
| `/api/r5/tdx/sector/weekly/help` | 保留 `family=sector`、`period=1w`、`wire_period=5`、查询地址；未装配的 jobs/plan/strategy 为 null。 |

旧查询支持 `market=1&instrument=889901` 或 `sector_id=tdx:board:sh:889901`。单传 `instrument` 需要 `market`；有 `sector_id` 时隐含沪市，同时提供的身份必须一致。不带标的的 `market=0/2` 返回空行情，不把沪市数据冒充其他市场。`security_type` 只接受 `sector`，`basis` 只接受 `native`，`latest` 只接受 `false`。分类限 `all/industry/concept/style/region`，已核实统计身份在查询和选择器中均拒绝，横截面也排除统计行。

旧路由的 `start/end` 可以单侧提供，均省略时返回所选发布全部留存周。适配层将开放边界转换为既有读取合约的日期边界（1990-01-01 至 2100-12-31）。主入口 `/sector/daily/query?period=1w` 仍要求成对日期，默认仍为最新留存周横截面。旧路由的 `day` 将周内任意日期定位到同一周；与 `start/end` 同传时必须同日，否则返回 400，避免静默覆盖冲突日期。

`as_of` 必须带时区，控制行情及名录的本地发布可见性。`version`/`snapshot_id` 固定所选周发布，两者同传必须一致；`board_version` 固定名录。截止前不可见或不存在的显式固定版返回 400，不能证明空发布的版本身份时也不冒充成功。默认没有符合截止的行情发布可返回空页。固定版缺某周时保持空行，不回退另一发布。续页沿用响应 `as_of`（亦返回 `search_as_of`）、`board_version`、`version` 和原筛选条件；按行情日 asc/desc、同行情日板块身份升序，排序后分页。行情 `limit=1..1000`，选择器 `limit=1..100`，`offset=0..2147483647`。

两条周查询都返回六位 `instrument`，保留原有 `sector_id`、`quote_code`、原生六项数值、原生日、周边界、实收时间、首次可用时间、选中快照时间及可取得的摘要。累计发布沿用原行时，`first_available_at/available_at` 不提升为累计版的 `snapshot_available_at`。原生单位分别核实后才换算；旧路由完整单位标记为 `go-v1.0.0-native-weekly-r1`，主路保留原标记。没有单位证据不换算，没有完成状态证据不宣称已收周。关系若给出原 `is_complete/bar_state`，保留原事实，不用收周状态覆盖。

公开证据字段采用白名单：关系提供的 `memberships`、观测时点、来源标签、请求偏移/数量、`native_context_checks/native_context_summary`、`daily_reconciliation` 可以透传；缺失则为 null，绝不读私有原包或复制整个 `extra/provenance`。选择器 `memberships` 仅包含所钉名录当前选中且证实的归属，不能当作完整历史归属列表；`retained_identity` 无名录证据时返回空列表和空名称。`directory_versions` 仅映射本次名录 `sector-list`，无名录时为空对象。`query_defaults.end` 是本页选择器行情最近留存日期，无行情时为 null；尚未装配旧服务基于交易日历的默认周末逻辑。

旧响应保留以下执行/缺口外壳，但现有公版关系没有作业计划与执行范围绑定：

```json
{
  "coverage": null,
  "execution_scope": null,
  "execution_request_id": null,
  "missing": {
    "assessed": false,
    "rows": [],
    "total": 0,
    "offset": 0,
    "limit": 100,
    "next_offset": null
  }
}
```

`missing_offset/missing_limit` 接受相同分页边界（缺口页上限 1000），但 `assessed=false` 下的 0 不是缺口已清零。`request_id`、`directory_versions` 查询参数明确返回 `400 tdx_weekly_execution_not_assembled`，不能忽略原任务约束，也不能伪造兼容执行号。`as_of/version/snapshot_id` 查询返回 `read_mode=restricted_local`，其他查询为 `local_only`。所有读取，包括 `local_only=false/0`，均只读本地、`local_only=true`、`provider_requests=0`；旧服务的临时补源能力未移植。

OpenAPI 登记具体三个旧路径；查询和选择器声明实际接收的可选参数、200 页结构、400 参数/固定版错误及 503 未装配/读取失败。旧读口错误体为 `status=NOT_AVAILABLE`、`classification`、`provider_requests=0`，不带原始异常消息。未知参数、重复参数及空参数严格拒绝；合法空搜索除外。手工校验失败为 400，不沿用原动态 family 路由自动生成而这里不会产生的 422。主入口原错误合约不变。上述 JSON 读响应禁止缓存，写方法返回 405。

## 离线复验与边界

兼容依据为参考实现 `2b51df4d` 以及已提供的 HTTP 对照中旧周线缺路由、新周线缺 `instrument` 的观察；没有复制业务样本或参考服务的运行配置。合成回归 `tests/test_tdx_board_kline_compat.py` 从旧 URL 进入真实 router、`BoardKline` 和公版 SQL 构造，模拟 `members_at/weekly_at` 的留存返回；测试期间禁止数据库及来源连接。覆盖发布前一微秒、发布截点、固定版与冲突版、同周日期、单侧范围、累计版旧行首次可用、未收周、排序分页、选择器、统计隔离、证据缺失、单位未证实、OpenAPI 与实际 200/400/503、405 及脱敏失败。

复验命令（uv 管理的 Python 3.14.8，无 live_provider/postgres_integration）：

```sh
uv run --offline --frozen ruff check .
uv run --offline --frozen ruff format --check .
uv run --offline --frozen python scripts/check_repository_hygiene.py --include-untracked
uv run --offline --frozen pytest -q tests/test_tdx_board_kline.py tests/test_tdx_board_kline_compat.py tests/test_tdx_board_roster.py tests/test_tdx_board_statistics.py tests/test_lineage_market_board.py tests/test_lineage_market_board_weekly.py tests/test_lineage_board_daily.py
```

这些测试验证 Python/HTTP 合约和 SQL 构造，未在真实 PostgreSQL 执行 SQL，未复核实际留存内容或运行服务的 HTTP/浏览器行为。线上同址目录入口、按钮、部署、采集、实库和上游验收均不在本次离线交付的已验证范围。交易日历默认值、完整目录归属、作业证据与旧服务补源仍有上述明确差异。
