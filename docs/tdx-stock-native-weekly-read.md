# 沪深北股票原生周 K 线本地查询

在股票原生 K 线资产 `mdf.market.tdx.stock.daily.native@r1` 选择日或周。原日线继续使用 `GET /api/r5/tdx/daily/query`，周期缺省为日线，也可显式提供 `period=1d`。

| 查询 | 请求参数 |
| --- | --- |
| 单股某周 | `period=1w&market=1&instrument=600519&day=2026-11-20` |
| 单股周线区间 | `period=1w&market=1&instrument=600519&start=2026-11-16&end=2026-12-04` |
| 单股最近留存周 | `period=1w&market=1&instrument=600519&latest=true` |
| 本地周线横截面 | `period=1w&day=2026-11-20&limit=100`，可选 `market` |

周线仍使用同一个 `/api/r5/tdx/daily/query`，兼容入口为 `/api/r5/tdx/stock/weekly/query`。日期按北京时间所在周关联原生记录，因此同周的周一和周五可以返回同一条周线。市场 `0` 为深市、`1` 为沪市、`2` 为北交所。单股需同时提供市场和六位代码。周线默认按日期倒序，同日按市场和代码升序。

```bash
curl --get "$MDF_BASE_URL/api/r5/tdx/daily/query" \
  --data-urlencode 'period=1w' \
  --data-urlencode 'market=1' --data-urlencode 'instrument=600519' \
  --data-urlencode 'day=2026-11-20' \
  --data-urlencode 'as_of=2026-11-22T10:06:41.188846Z'
```

普通查询按股票和交易周读取在 `as_of` 已可见的留存。新发布只更新它包含的股票交易周。每行的 `version` 是这条行情的实际发布版号，完整结果跨多个发布时顶层 `version` 为空。后续页沿用第一页返回的 `as_of`、原查询条件和每页条数，用 `next_offset` 翻页。只有首次请求明确指定 `version` 时，续页才沿用这个版号。该模式只查询指定发布，仍受 `as_of` 和撤回规则限制。

周线帮助 `GET /api/r5/tdx/stock/weekly/help` 描述请求字段。选择器 `GET /api/r5/tdx/stock/weekly/instruments` 支持按市场及留存代码检索，如 `search=sh600519`，也接受 `as_of` 和 `version`。选择器和横截面使用同一可见性规则，历史名册成员资格由名册接口提供。

行情返回原生 OHLC、成交量、成交额、周起止日期、来源日期、可用时间、原接收时间和是否收周。已核实为千分之一元、手和千分之一元的字段分别提供元价、手与股数、元成交额。单位以行级证据为准。未收周保留实际观测日期。

服务通过 `--tdx-stock-weekly-public-schema` 指定已有股票公开读取 schema，在可重复读只读事务内使用 `weekly_at`。接口返回 `provider_requests=0`。缺少符合查询条件的本地事实时返回空行。

## 隔离安装与留存发布

在已初始化的隔离 `PostgresLedger` 命名空间中，使用该库所有者和显式连接设置运行
`python scripts/install_tdx_stock_weekly_access.py --schema <canonical_schema> --apply`。
脚本读取 `MDF_TDX_STOCK_WEEKLY_PG_DSN`，在同一事务内安装 `db/tdx_stock_weekly/`
的投影、可见性查询与 `mdf_stock.weekly_at`。已部署的函数须绑定到指定的兼容留存表。
安装保留原有留存数据和读取授权。新装服务由库所有者按需授予读取角色
`mdf_stock` 的 `USAGE` 及 `weekly_at(timestamptz,integer,text,date,date,text,integer,integer)`
的 `EXECUTE`。具名行级溯源另需对既有留存表、规范记录及新可见性视图的只读访问。

在放开周 K 写入前，对目标 `PostgresLedger` 单独运行只读的 `tdx_stock_weekly_projection.prepare_publish`。它核验周发布投影、可见性视图、`mdf_stock.weekly_at` 的绑定及 `track_commit_timestamp`。与日 K 同步升级时，日 K 只读检查和旧查询对照也须通过。见[安装与回退顺序](tdx-stock-daily-corrections.md#安装与写入放行)。

启用 `track_commit_timestamp` 后，可在空闲连接上调用
`historical.tdx_stock_weekly_publish.publish_stock_weekly`。传入稳定的 `identity`、留存的
`<code>-<offset>-main/capture.jsonl` 路径及所选周的完整交易日 `sessions`。
相邻的 `complete.json` 须匹配原始文件摘要、股票 Type5 模式和请求参数。
返回的 `Publication.request.version.identity` 用于固定版本查询，同号重试使用相同参数。
旧固定版时间维持原值。新发布在逻辑可用时间与已验证的 PostgreSQL 提交时间均已到达后可见。
具名溯源中的 `publication.usable_at` 为逻辑时间，带标记发布同时提供
`publication.checked_available_at`。
