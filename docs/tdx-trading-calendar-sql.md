# 统一 A 股逐日日历 SQL

在 Navicat 的 MDF DEV 只读连接中，`odin_dba` 可按北京时间民用日期查一日或一个闭区间。单日调用可省略 `end_day`。截止时间带时区，默认以语句开始时间查询。

```sql
SELECT *
FROM mdf_calendar.days_at(
    start_day => DATE '2026-12-01',
    as_of => TIMESTAMPTZ '2026-12-02 03:35:00+08'
);

SELECT day, is_open, reason, evidence_state, publication_year, source, available_at
FROM mdf_calendar.days_at(
    DATE '2026-12-30',
    DATE '2027-01-05',
    TIMESTAMPTZ '2026-12-02 03:35:00+08'
)
ORDER BY day;
```

- `is_open` 是截至给定时点看到的官方开闭市安排。缺少已发布年度时为 `NULL`。
- `evidence_state` 为 `EXCHANGE_CONFIRMED`（交易所已确认）、`PREARRANGED`（国务院预排）或 `MISSING`（尚无官方安排证据）。`publication_year` 指生成该日安排的年度，下一年的元旦公告可以修正上一年 12 月。
- `available_at` 是原年度证据发布给 MDF 读方的时间。年度公告和追加公告的优先顺序与 18768 `/api/r5/tdx/calendar/query` 一致。每日结果由既有年度发布即时投影，后续发布自动可查。
- 18768 的同一区间接口还提供正成交量等历史核验。SQL 的 `is_open` 仅表示公告中的日程，即使没有实际成交佐证也会保留该安排。

发布由日历数据 schema 的所有者使用实际绑定的 `calendar_schema`，通过 `scripts.install_tdx_calendar_access.install(conn, calendar_schema)` 原子安装。脚本也可用显式连接工具调用，执行参数为 `--calendar-schema <已核实的 schema> --apply`，从环境读取 `MDF_TDX_CALENDAR_PG_DSN`。安装可重跑。安装角色须能读取既有年度公告表。读者角色仅需 `mdf_calendar` 的 USAGE 和 `mdf_calendar.days_at` 的 EXECUTE，安装器会拒绝拥有年度表直接访问权限的读者角色。撤回时由所有者执行 `DROP FUNCTION mdf_calendar.days_at(date,date,timestamptz)` 即可，年度证据与 18768 查询仍从既有存储读取。
