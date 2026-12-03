# A 股名册上市与退市日期

`mdf_stock.roster_lifecycle` 提供按名册快照读取的 SQL 日期字段。先从同一历史截止的 `GET /api/r5/tdx/roster/query` 取得 `snapshot_id`，再使用该快照身份对账。

```sql
SELECT market, instrument, name, listing_date, delist_date,
       lifecycle_valid_through, observed_at, available_at
FROM mdf_stock.roster_lifecycle
WHERE snapshot_id = '<snapshot_id>'
  AND available_at <= TIMESTAMPTZ '2026-12-02 03:11:00+08'
  AND market = 0 AND instrument IN ('000001', '000004')
ORDER BY instrument;
```

`listing_date`（上市日）、`delist_date`（退市或终止上市的首个排除日）和 `lifecycle_valid_through`（该份生命周期证据截至日）是 SQL `date`。HTTP 名册查询返回同名的 ISO 日期字符串。日期缺失时为 NULL。查询仍以相同已发布名册、可用时间和来源原件为准。目录未列入或缺少退市日期均不能判定交易所状态。北交所特殊上市日期口径和更名证据仍可由原有 `evidence` 复核。

部署使用 `python -m scripts.install_tdx_roster_lifecycle --apply-dev`，事务内安装只读视图。安装前，`odin_dba` 需已有 `p0_members` 的 `snapshot_id, market, instrument, name, evidence` 和 `p0_universes` 的 `snapshot_id, observed_at, available_at` 查询权限。缺少任一列权限时，安装会在创建视图前退出。安装器授予视图查询权限，底表权限沿用现有配置。停用该入口时可单独撤销 `odin_dba` 的视图查询授权。应用回退与视图互相独立，既有名册发布和原件无改写。
