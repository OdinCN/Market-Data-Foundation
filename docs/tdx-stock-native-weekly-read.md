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

首次查询的响应给出可见截止 `as_of` 和周行情发布身份 `version`。后续页保持原查询条件、这两个值和每页条数，使用 `next_offset` 续页。周线帮助 `GET /api/r5/tdx/stock/weekly/help` 描述请求字段。选择器 `GET /api/r5/tdx/stock/weekly/instruments` 支持按市场及留存代码检索，如 `search=sh600519`，也接受 `as_of` 和 `version`。选择器和横截面反映所选发布的留存，历史名册成员资格由名册接口提供。

行情返回原生 OHLC、成交量、成交额、周起止日期、来源日期、可用时间、原接收时间和是否收周。已核实为千分之一元、手和千分之一元的字段分别提供元价、手与股数、元成交额。单位以行级证据为准。未收周保留实际观测日期。

服务通过 `--tdx-stock-weekly-public-schema` 指定已有股票公开读取 schema，在可重复读只读事务内使用 `weekly_at`。接口返回 `provider_requests=0`。缺少符合查询条件的本地事实时返回空行。
