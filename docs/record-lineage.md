# 业务记录溯源

在配置好 MDF-DEV 数据库及归档的环境中，按业务键和带时区的截止时间查询已发布记录。查询使用 PostgreSQL 可重复读的只读事务。原件核验通过既有 Garage 绑定或显式允许的本地归档根目录读取留存内容。

核验同时返回记录定位。`verified` 表示留存原件字节的 SHA-256 与记录摘要一致。A 股日 K 更正还会先解码行情回包，核对原始交易日、值和批次。

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of 2026-12-02T08:00:00+08:00 --verify-originals \
  macro cpi CUSR0000SA0 2026-09

uv run --locked python -m scripts.mdf_record_lineage \
  --as-of 2026-12-02T08:00:00+08:00 --verify-originals \
  --archive-root "$MDF_RETAIL_ARCHIVE_ROOT" retail 2026-10 44X72 SM --revision 2
```

| 数据族 | 核验原件 | 记录定位 |
| --- | --- | --- |
| BLS CPI | Garage 中留存的 HTTP 响应字节 | 系列、年、月 |
| Census 零售销售 | 本地响应封装中 `raw` 的 UTF-8 字节 | JSON Pointer 指向原表格单元 |

默认选择截止时点可用的版本。`--revision` 可固定一个已发布修订。省略 `--verify-originals` 可只检查记录和原件定位。输出包含采集批次、观测时间、发布可用时间、原件摘要和核验结果。退出码 `0` 表示找到记录且通过所请求的核验，`1` 表示截止时点无记录，`2` 表示参数错误，`3` 表示记录已找到但原件核验未全部通过。

其他数据族见 [BLS 与 BEA](lineage-macro-agencies.md) 和 [初请、M3 与金融日频](lineage-macro-releases.md)。

## A 股日 K 单行

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_TDX_CUTOFF" --verify-originals \
  --archive-root "$MDF_TDX_ARCHIVE_ROOT" \
  stock-bars "$MDF_TDX_MARKET" "$MDF_TDX_CODE" "$MDF_TDX_DAY" --period 1d
```

市场为 `SH`、`SZ` 或 `BJ`，日期为 `YYYY-MM-DD`。默认沿用日线 PIT 读侧选择截止点已发布的可见值；`--revision` 接受值批次号或 `来源/值批次号`，仍须通过截止点发布门。仅再次证明相同值的批次不能作为值版本。输出包含六项原生整数值、值摘要、批次摘要和请求证据；只有请求身份、Type9 原帧、唯一交易日原行、六项值及摘要逐项匹配后，原件才能为 `verified`。定位包含请求内容、JSON Pointer 和文件、帧及解压后原行的半开字节区间。原件缺失或绑定失败保留已发布值并列出 `evidence_gaps`，核验退出码为 `3`。命令只读取已有数据库与显式允许的本地归档，不获取上游。

同一入口支持原生股票周 K：将 `--period` 改为 `1w`，可用 `--revision "$MDF_TDX_WEEKLY_VERSION"` 固定周线发布版本。发布选择和业务行读取复用公版 `PostgresStockWeekly` / `mdf_stock.weekly_at`，同一交易周内任意交易日定位同一周行；截止点不可见的版本不会提前返回。`revision`、`publication_id` 标识本次可见快照，`evidence_revision`、`evidence_publication_id` 和 `evidence_ordinal` 标识该行实际采集证据最早所在的发布。快照沿用旧采集时两者分别返回；`available_at` 是该行首次可用时间，`version_available_at` 是当前快照可用时间。

周线采集元数据只在既有只读可重复读事务内，按公版选出的版本与行号补读。程序从已部署公版函数唯一的 `weekly_facts_at` 绑定解析补读 schema，不另建私有读侧或另选发布。绑定无法唯一解析、元数据缺失或权限不足时保留业务行并给出证据缺口。公版选择本身失败以 `stock_weekly_public_read_unavailable` 拒绝查询，业务行解析失败以 `stock_weekly_public_row_invalid` 拒绝，不冒充截止点无记录。

周线本地根目录须覆盖采集记录 `external_receipt` 下的 `<市场前缀代码>-<offset>-main/complete.json` 和 `capture.jsonl`。只读取这两个确定位置，两者解析后的真实路径都须位于显式 `--archive-root` 内，拒绝越界软链接；不扫描主机或访问归档服务。核验连接 checkpoint 的模式、请求参数和归档文件摘要，按 `raw_sha256` 找到唯一采集回执，再验证 Type5 请求市场、代码、offset、数量、协议和响应身份，定位唯一交易周原行，核对原生日期及六项整数值。完整接收时间字符串须与公版行、采集元数据逐字一致，同时核对 PostgreSQL 微秒投影及全精度时序。仅 SHA-256 匹配不能成为 `verified`；错帧、错行、错值、时钟或 checkpoint 不符均保留事实并返回证据缺口，核验退出码为 `3`。

## A 股日 K 更正

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of 2026-12-02T08:00:00+08:00 --verify-originals \
  --archive-root "$MDF_TDX_ARCHIVE_ROOT" stock-correction SH "$MDF_TDX_CODE" "$MDF_TDX_DAY"
```

默认选择在截止时点已发布的最近一次更正。`--revision` 接受更正后的批次号或 `来源/批次号`。两侧的值、批次和发布时间单独返回。

本地归档根目录应包含 P0 日 K 回包。程序检查更正前后的回包摘要、请求标识和行值。原件缺失或不匹配时，结果指出缺证据的一侧，核验命令返回 `3`。

## A 股逐日交易日历

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_CALENDAR_CUTOFF" --verify-originals \
  --archive-root "$MDF_CALENDAR_ARCHIVE_ROOT" \
  --archive-root "$MDF_TDX_ARCHIVE_ROOT" calendar-day "$MDF_CALENDAR_DAY"
```

命令分别返回 `mdf_calendar.days_at` 的官方日程、已发布的正成交量见证及对应原件。官方日程默认按 `--as-of` 查询。`--revision` 可用带时区的公告 `available_at` 固定官方版本，成交见证继续按 `--as-of` 查询。

连接角色须能读取现有公告与成交证据表，执行账户须能读取配置的归档目录。见证查询和公告查询沿用同一个只读事务。

没有可见的正成交量见证时，成交状态显示为未核验。公告或成交回包无法绑定时，核验结果会列出证据缺口。用法及字段见 [逐日日历 SQL](tdx-trading-calendar-sql.md)。

## A 股名册

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_ROSTER_CUTOFF" --verify-originals \
  --archive-root "$MDF_ROSTER_ARCHIVE_ROOT" \
  --archive-root "$MDF_TDX_ARCHIVE_ROOT" \
  stock-roster "$MDF_ROSTER_EXCHANGE" "$MDF_ROSTER_CODE" --day "$MDF_ROSTER_DAY"
```

命令沿用产品名册的发布规则，返回官方上市或退市依据以及行情目录成员证据。省略 `--day` 时使用产品名册默认日期。`--revision` 可用快照 ID 固定生命周期和业务行发布，当日目录发布继续按截止点选择。

沪深目录见证保留成员在原始回包中的位置，北交所目录见证保留压缩包及成员中的位置。原件缺失或错配会显示在对应证据上。查询使用配置的证据读取账户，执行账户需能读取指定归档目录。
