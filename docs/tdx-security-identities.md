# 证券身份逐码对账

`GET /api/r5/tdx/roster/identities` 是基础名册的只读查询。它只用已发布版本和本地保留的目录页，不刷新、不补录、不读取行情、不改变原有 `/query` 或作业范围。

例如查看深市某代码在指定时点的身份：

```text
GET /api/r5/tdx/roster/identities?day=2026-05-08&as_of=2026-05-08T18:00:00%2B08:00&market=0&instrument=000001
```

`day` 是北京时间日期；`as_of` 必须带时区，不得早于该日。实际截止为二者的较早边界（指定时点、该日日终）。各目录依自身发布可见性在**同一截止**下选取，不能用今天的名称解释昨天，也不把今天新到的历史资料倒签成昨天已知。各来源并非同一物理事务。

## 如何读一行

- 键为 `(market, instrument)`，0 深、1 沪、2 北，六位字符串保留前导零。根集合为三市 SDK 目录、股票生命周期名册（含退市记录）、基金目录和标准行情市场指数目录的并集，不等于在市 A 股数。不同市场同码不合并。
- `directory_name` 和从零开始的 `directory_page` 指向 `coverage.directory.markets[market].pages` 的原始接收时刻与摘要。深沪逐页核 GetCount、GetCode、偏移、末页和重复代码；北京使用单次 GetBJDirectory，没有独立 GetCount。缺损或串批不交付伪完整目录。
- `category_hints`、`sdk_assets` 是 SDK 前缀提示，**不是准入依据**。没有三类提示的目录代码也保留。`catalog_assets` 的股票只取交易所证据判为 ACTIVE 者；基金只认 category 和 fund_type 同为 ETF；指数只取标准市场非本地板块，包括尚未证实官方归属的标准行情目录。分别看 `stock_status`、`category`、`fund_type`、`index_status`、`official_ids`。归属不等于行情可读。
- `stock_name` 与 `directory_name` 独立，日期重要。`name_changes` 限截至该日、当时已知且不早于上市的更名证据。名称观察的变化不自动产生更名事件。旧码仅展示原证据，不合并代码或推断复用链。
- `asset=stock|etf|index` 按两侧任一分类筛选。`difference=sdk_only|catalog_only|conflicts|uncompared` 分别筛目录独有、名册独有、分类冲突及证据不足。例如深市 16 段中实际为 LOF 者不是严格 ETF；沪市 880、881 同时命中 SDK 指数与板块，单列重叠。冲突可与差集重叠。
- `coverage` 报告各版可见时点、目录分母及比较范围。未绑定、未发布、前次版本和缺少完整普查不等于零差异。单券有独立在市有效期证据时，可与完整目录对照；部分普查不能证明未列代码不在市。北证 ETF、无行情市场归属的官方指数、扩展市场行不作为三市标准行情分母。不承诺全量历史沿革或所有官方指数均已映射。

## 分页

`total` 是本次过滤后的键数；`items` 按市场、代码升序。首屏 `offset=0`，`limit` 可取 1–1000。后续请求保持日期、时间与过滤条件，附首屏 `snapshot_id`，按已收行数递增 `offset`，核对累计行数与 `total`。该编号是防混页指纹，不是另存的版本；证据或过滤条件变化时拒绝续页，需从首屏开始。版本和历史明细均取各既有只读入口的可见事实，不新增持久化副本。
