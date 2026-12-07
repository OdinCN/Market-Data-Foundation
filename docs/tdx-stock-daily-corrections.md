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

安装需要已为 `odin_dba` 开放查询的 `mdf_stock` schema，以及 `mdf_tdx_daily` 中的原生日 K 更正与提交可见性视图。由对这两张关系已有 SELECT 权限的两个 schema 所有者，在已配置的 MDF DEV 连接上执行 `python -m scripts.install_tdx_stock_daily_correction_access --apply`。安装可重复执行，授予 `odin_dba` 该函数的执行权，底表权限沿用现有配置。回退时可单独删除该函数签名。

升级股票日 K 写入前，先完成 P0 迁移，再重装上述更正函数，然后执行只读检查：

```sh
python -m scripts.check_tdx_stock_daily_upgrade
```

检查通过才启用候选写入。若更正函数仍在使用旧定义，检查以非零状态退出，股票日 K 写入也会在保存事实前返回 `tdx_p0_daily_corrections_upgrade_required`。已安装函数的签名与授权沿用原契约。

```sql
DROP FUNCTION IF EXISTS mdf_stock.daily_corrections_at(
    timestamptz,integer,text,date,date,text,integer,integer
);
```
