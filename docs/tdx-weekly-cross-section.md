# 本地派生周截面

指数、ETF 和普通 TDX 板块的现代单周横截面可读取已预计算的本地代际。单标在正式日线全生命周期和来源已核实，并向对应 `*_kline_session` 显式传入 `daily_derivation_enabled=True` 后，走日 K 即时合成；默认未装配时沿用现役原生读。旧周 K 路径、显式 `weekly_source=native` 和已有原生版本固定请求保留原生语义。

| 查询入口 | 派生截面范围 |
| --- | --- |
| `/api/r5/tdx/index/kline/query` | `period=1w&mode=cross-section&date=YYYY-MM-DD`，按截止可见的目录、覆盖版本和已准入路线。 |
| `/api/r5/tdx/etf/daily/query` | `period=1w`、未指定标的、日期同周。按截止可见 ETF 目录，历史成员完整性保留待核。 |
| `/api/r5/tdx/sector/daily/query` | `period=1w`、未指定标的、日期同周且分类为 `all`。分母为周末日期对应的普通板块去重目录，统计板块排除。 |

预计算读成功返回 `projection_state=ready`、派生版本、输入截止和 PostgreSQL 实际提交时间。未装配源变更追踪时返回 `unbound`。无符合查询截止和版本条件的代际时返回 `missing_or_stale`。两种状态均明确标记已返回的原生留存。

## 构建与发布绑定

使用储存层的 `WeeklyCrossSection` 和各族的只读日 K 输入。仅在已确认目录、日历和本地关系都存在的独立环境，通过已有授权的数据库连接显式初始化或构建。

```python
from datetime import date, datetime

from market_data_foundation.historical.tdx_weekly_cross_section import board_source
from market_data_foundation.storage.tdx_weekly_cross_section import (
    WeeklyCrossSection,
    install,
)

with connector() as owner:
    install(owner, "mdf_tdx_daily")

sections = WeeklyCrossSection(connector)
week = date(2026, 11, 16)
cutoff = datetime.fromisoformat("2026-11-23T09:00:00+08:00")
receipt = sections.refresh("sector", week, cutoff, board_source("mdf_sector"))
page = sections.read("sector", week, receipt["published_at"], limit=100)
```

只有完整可见的交易周日历且已过当周末交易日收盘确认点，才允许构建。代际记录目录、日历证据和实际输入的日线版本。缺数保留明确的覆盖状态。重复提交同一输入保留同一代际，较早的固定派生版按实际提交时间可回查。

现代查询默认关闭自动派生截面。完成正式 writer 装配后，在每个影响日 K 的发布、更正、撤销或恢复事务中，对受影响的周调用 `invalidate(connection, schema, family, week_start, source_identity)`，并在提交后按输入凭证族 `INPUT_FAMILY` 独立封存时钟。使用真实且唯一的变更事件身份。只有已验证该事务钩子的族，才向对应 `*_kline_session` 传入 `WeeklyCrossSection(tracked_since={family: verified_start})`。自动读需要代际输入截止晚于或等于追踪装配时间，同时匹配当前截止可见的目录、覆盖和日历证据。固定派生版本的只读回查保持历史可见路径。
