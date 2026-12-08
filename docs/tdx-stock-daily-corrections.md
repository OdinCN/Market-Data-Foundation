# A 股原生日 K 更正查询

在 `mdf_stock.daily_corrections_at` 中，每行表示某一批已发布更正里实际改变的一个字段。同一行情日的连续更正分别保留。用市场、代码和日期选日 K，用 `new_source` 与 `new_batch_id` 定位更正批次，用 `field` 区分具体变化。市场 0 为深市、1 为沪市、2 为北市，证券代码是六位文本。

| 字段 | 含义 |
| --- | --- |
| `field` | `open` 开盘、`high` 最高、`low` 最低、`close` 收盘、`volume` 成交量、`amount` 成交额 |
| `old_value`、`new_value` | 实际更正前后的原生整数 |
| `unit` | 价格与成交额用千分之一元（`0.001 CNY`），成交量用手（`hand`） |
| `old_available_at`、`new_available_at` | 原值及更正值所在的实际可用批次时刻 |
| `available_at` | 整条更正明细首次可见时刻，取上述较晚者 |
| `old_received_at`、`new_received_at` | 前后值的源端回包接收时刻 |
| `old_changed_at`、`new_changed_at` | 写入行情值的准入时间 |
| `old_source`、`new_source`、`old_batch_id`、`new_batch_id`、`old_digest`、`new_digest`、`reason` | 前后值的来源、批次、摘要与原更正原因 |

用 `odin_dba` 按代码和交易日查询。以下示例查询给定截止时点已发布的沪市更正。

```sql
SELECT market, instrument, trading_day, field, old_value, new_value, unit,
       old_available_at, new_available_at
FROM mdf_stock.daily_corrections_at(
    cutoff => TIMESTAMPTZ '2026-12-01 16:00:00+08',
    target_market => 1,
    target_instrument => '601086',
    start_day => DATE '2026-11-30',
    end_day => DATE '2026-11-30'
);
```

省略 `cutoff` 时取该 SQL 语句时点。起止日都包含在范围内，`target_field` 可筛选一项，分页用 `page_offset` 和 `page_limit`。同一截止的结果按可用时刻、业务日期倒序，再按市场、代码、来源、批次、字段顺序排列。截止前两边的真实发布都须可见，同值确认及未被采纳的候选不会生成更正行。函数从既有更正表读取，历史和值随原事务发布，不做额外回填。

## 安装与写入放行

升级前暂停股票日 K 和周 K 写入。确认在途发布及未知提交已对账，保存一致的写前备份、日周公开函数的定义、属主及授权，并记录旧历史截点和固定版本的查询结果。写入需要开启 PostgreSQL 的 `track_commit_timestamp`。

1. 以所有者连接执行 P0 迁移，建立提交凭据及发布可见性视图。为 `odin_dba` 保留 `mdf_stock` 的查询访问，再执行 `python -m scripts.install_tdx_stock_daily_correction_access --apply`。安装可重复执行，保留接口签名与底表访问边界。
2. 安装股票周 K 的投影、可见性视图和公开函数。所用连接及命名空间见[周 K 安装说明](tdx-stock-native-weekly-read.md#隔离安装与留存发布)。
3. 日 K 运行只读检查 `python -m scripts.check_tdx_stock_daily_upgrade`，核验实际安装的日 K 更正函数及可见性视图。周 K 以目标账本另行运行 `tdx_stock_weekly_projection.prepare_publish`，核验周发布投影、`weekly_at` 的目标绑定和提交时间跟踪。两项检查和旧版查询对照各自通过后，才开放联动升级后的写入。
4. 放行后核对日周各自首笔发布的提交凭据。在实际提交前一微秒和提交点回查，并对照旧历史截点和固定版本。

日 K 更正函数还在使用旧定义时，日 K 检查以非零状态退出，日 K 写入在保存事实前返回 `tdx_p0_daily_corrections_upgrade_required`。周 K 装配失败时也继续暂停整个联动升级的写入。

## 回退

- **确认首次新式写入尚未落笔时**，保持日周写入暂停。原位恢复已变更的旧函数定义、属主及授权，保留旧接口签名。用旧读取端核验原有历史截点、固定版本和更正结果后，可恢复旧读取服务。隔离演练中，周安装锁超时后恢复了旧日 K 函数，旧周函数和旧查询保持一致。
- **已有新式写入，或提交状态尚未查清时**，暂停写入，保留已升级的读端、函数、已发布数据和提交凭据。隔离演练中，旧日 K 读取端会在实际提交前的截点暴露新版，旧周 K 函数会丢失新固定版本。需要恢复时，使用含日周凭据的升级后备份，在空库恢复并核对旧版、新固定版和提交边界。读验通过后可恢复读取，重新放开写入须再次核验提交时间跟踪和两项发布检查。

删除 `daily_corrections_at` 会移除现有查询接口。升级前保存的旧定义及授权才是写前恢复所需的输入。
