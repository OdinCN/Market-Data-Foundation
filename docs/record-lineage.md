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

### 普通 TDX 板块目录

```bash
uv run --frozen python -m scripts.mdf_record_lineage \
  --as-of "$MDF_CUTOFF" --verify-originals \
  --archive-root "$MDF_BOARD_ARCHIVE_ROOT" \
  board-record directory "$MDF_BOARD_CODE" --revision "$MDF_BOARD_VERSION"
```

目录子命令只接普通板块目录，包括现有行业、概念、风格、地区分类；板块日 K 使用下述 `board-record daily` 子命令，统计及周 K 不在本次溯源范围。`CODE` 接受六位原代码、`sh` 路由、完整 `tdx:board:sh:CODE` 或既有普通板块业务标识。裸码多项时须用 `--sector-id` 指定准确业务标识，不按名称选行，也不把统计项作为普通板块。现有目录分类、层级、成员视图和数据库关系均保持原样。

程序从现有 `mdf_sector.members_at(timestamptz,text,date,text)` 的唯一 `board_release_at` backing 解析 schema，并直接复用公版 `BoardCatalogReader.release()`。默认读取截止点可见版；`--revision` 固定当时可见的历史版。首次可见时间及撤回、恢复均沿用公版函数，恢复后仍返回原首次可见时间。仅固定版本的明确 `sector_snapshot_not_visible` 映射为查无；其他权限、运行及选择异常保留故障类别。已选版本缺行不回退旧版。

先独立读取当版 `board_item` 业务行，再在同一可重复读只读事务的保存点内，以相同版本和准确板块身份补读目录证据、节点、成员视图、有效发布决定和 `board_original`。`directory_row` 保留发布事实，`publication_details` 表示有效发布或恢复决定；`snapshot_summary` 的规范化内容摘要不充当原件摘要。补证权限不足或元数据矛盾仍返回业务事实与 `evidence_gaps`；SQL 诊断只含异常类别和 SQLSTATE。

省略 `--verify-originals` 时只查定位和持久元数据，不打开或探测归档。核验时仅按该版持久 locator 读取显式允许根内的普通文件，复用公共路径、文件模式及有界读取检查；不扫描目录、不调用上游、不解包落盘。当前支持当版 live sector-list 留存的 `0/capture.jsonl` 和 `zhb.zip`，版本、作业目录、原件位置及持久 SHA 必须一致，漂移路径和其他格式列为明确缺口。

两种原件分别陈述证明字段：

| 原件角色 | 核验与定位 |
| --- | --- |
| `tdx_directory_response` | 有界 JSONL 抓包内按唯一原代码选行，核对 GetCode 的 SH 市场、原生路由、Name、原请求/响应帧及 29 字节业务原行；返回实际行号、包含换行的半开文件范围、JSON 字节范围、Code/Name JSON Pointer、业务行位置和原帧范围。完整纳秒接收串保留，逐项核对全精度时序及 PostgreSQL 微秒投影，批次接收时间不以截断值代替。归档下载的协议字节和投影另与持久 ZIP 摘要绑定。 |
| `tdx_classification_archive` | 只读取准确的 `tdxzs3.cfg`，行业另读 `incon.dat`；逐行核对唯一代码、名称、配置行、原始类型/子类/标志、分类体系、节点、层级和父节点，返回成员摘要、实际行号及成员内字节范围。目录的成员视图仍作为发布事实呈现，不声称仅凭这两个成员重放了全部原生分类视图。 |

每个非连接回执还须与当版 `provenance.requests` 一一绑定：规范化回执 SHA、操作、市场、路由参数以及完整请求/接收时间串都须相同。输出保留持久请求序号，区分规范化回执摘要与实际 JSONL 行摘要；即使原始纳秒串变化后仍舍入到同一 PostgreSQL 微秒，也不能认领旧回执。

抓包上限 32 MiB、512 条工作项；ZIP 上限 2 MiB、256 个成员；每个必要成员上限 2 MiB、32768 行，每行上限 4096 字节。拒绝重复成员、越界或漂移路径、特殊文件成员、加密、未支持的压缩方式及超预算内容。ZIP 中其他成员不解压读取。整文件 SHA 正确但原行、身份、市场、时钟或分类不符仍不能标记 `matched`/`verified`。原件缺失、根未许可、格式不支持或证据矛盾均保留业务事实，请求核验时退出 `3`。

合成回归不接实库或上游；真实发布与留存物料验收由 MDF-DEV 控制端另行执行。本改动不变更服务装配、schema 或授权。

### 普通 TDX 板块原生周 K 单行

```bash
uv run --frozen python -m scripts.mdf_record_lineage \
  --as-of "$MDF_BOARD_CUTOFF" --verify-originals \
  --archive-root "$MDF_BOARD_WEEKLY_ARCHIVE_ROOT" \
  board-record weekly "$MDF_BOARD_CODE" "$MDF_BOARD_DATE" \
  --sector-id "$MDF_BOARD_SECTOR_ID" --revision "$MDF_BOARD_WEEKLY_VERSION"
```

`--sector-id`、`--revision` 可省略。周线 `CODE` 接受六位 ASCII 原代码、`shCODE` 或准确的 `tdx:board:sh:CODE`；`--sector-id` 仅接受这个原生业务身份并须与代码一致，不把分类别名截尾冒充准确身份，不按简称选行。统计类身份不属于本入口。`DATE` 是 `1990` 至 `2100` 年的 `YYYY-MM-DD`，沿用公开周线的 ISO 周定位语义，同周任意日期选择同一原生周；不按客户端日期重写 `source_native_day`、`week_start/end` 或 `trading_day`。

实现独立位于 `lineage_market_board_weekly.py`，直接调用公版 `PostgresBoardKlineStore.selected_version()` / `bars()`，业务行来自已安装的 `mdf_sector.weekly_at`。默认取截止点最新发布快照；指定版本仍须通过发布时间门，首次可用前一微秒无记录。有效的选中快照缺行则返回无记录。公版投影的 publish 历史另外以同一事务的 canonical 决定补充撤回、恢复门；默认选中撤回版时，即使该版缺少目标行，也将最新有效版本交还公版读端。固定版已撤回或缺行时返回无记录。选择或公开读取错误保留错误类别，不冒充历史无记录。

先选事实，再在调用方的可重复读只读事务保存点中，从 `weekly_at` 的唯一 `weekly_facts_at` backing 解析补证 schema。补读必须匹配当版原行号、SH 市场、原生代码、普通身份、周范围、来源 DATE、接收串、六项整数值、分类和完成状态。累计快照按 `first_available_at` 精确查找同一持久回执行的唯一来源发布，不能仅以等价价格认领另一次采集。`revision/selected_publication/version_available_at` 对应查询选中的版本。`publication_state` 是该版本在截止点的有效决定。`publication_id/publication/available_at` 对应原始证据出版及其首次可用时刻。`source_revision/source_publication/source_ordinal/batch_id` 保留原始证据版本、发布和采集定位。

`business_row` 保留公版 `is_final`（包括 `null`）和来源字段；`published_observation` 只带出已发布行元数据里的观察日、时钟、阶段和收盘状态等已有字段，不从归档早班/晚班名称或 SDK 固定的 `15:00` DATE 标签推断这些含义。`observed_at`、实际 `received_at/received_at_raw`、`source_event_time` 和客户端 `requested_date` 分别陈述，未持久声明的事件/观察时钟保持 `null`。

省略 `--verify-originals` 时只查事实、持久请求和原件定位，不打开、探测或解析任何归档路径。定位只由来源发布自身的持久 `provenance.artifact`、准确原生代码和持久 offset 组成，限定其版本作业身份；不搜索较新版、不猜旧证据里的 file/zip/source 含义。若该版有 `originals` 映射，还须命中准确 locator 和 SHA；无映射时文件摘要须等待读取该位置的 checkpoint，不能拿 canonical 内容摘要或回执摘要代替。

核验只读这个确定位置的 `complete.json`（上限 64 KiB）和单个 `capture.jsonl`（上限 32 MiB、512 行）；二者都须通过显式根准入和有界普通文件读取，拒绝越界软链接、目录、FIFO、设备及超预算文件，不扫描归档、不调用上游或归档服务。checkpoint 的 `board-week-scope` 模式、offset/count/原生路由、持久 driver（有声明时）及文件 SHA 必须一致。按持久 canonical capture SHA 唯一定位 JSONL 回执，再与持久 `provenance.requests` 的操作、市场、代码、周期、范围、成功状态、写次数和完整请求/接收时间串逐项绑定；有持久请求 SHA 时也须相同。全精度时钟保留至纳秒，同时核对 PostgreSQL 微秒舍入投影及请求 ≤ 接收 ≤ 首次发布，不以同一微秒投影替代原始时间身份。

独立 weekly wire 适配复用现有原生指数 Type5 解码与行定位，逐项核对请求字节、响应身份、解压边界、原生 KLine 日期、六值、前收与涨跌家数，拒绝同周重复原行。量沿用板块原生 lot 整数口径，金额为 `0.001 CNY`，不改变发布单位。`originals[].role` 为 `tdx_board_weekly_response`，`sha256` 是原件文件摘要；selector 分别列出实际 JSON 行 SHA、持久 canonical 回执 SHA、checkpoint SHA、实际文件 SHA、从 1 开始的 JSONL 行号、从 0 开始的投影索引、JSON Pointer、包含换行的文件半开范围、JSON 范围、base64 字段范围、响应帧范围及解压后原行范围和摘要。只有多方绑定均通过才为 `matched`，随后公共摘要核验才可为 `verified`。

输出形状（占位内容）为：

```json
{
  "state": "found",
  "asset": "mdf.market.tdx.sector.weekly.native",
  "key": {"code": "<native ordinary board ID>", "week_start": "<DATE>"},
  "requested_date": "<client DATE>",
  "business_row": {"week_start": "<DATE>", "week_end": "<DATE>", "source_native_day": "<DATE>", "is_final": true},
  "revision": "<selected version>", "selected_publication": {}, "publication_state": {},
  "publication_id": "<first publication ID>", "publication": {},
  "source_revision": "<source version>", "source_publication": {}, "source_ordinal": 0,
  "batch_id": "<source job>", "available_at": "<first publication>",
  "version_available_at": "<selected publication>", "published_observation": {},
  "originals": [{"role": "tdx_board_weekly_response", "locator": "<retained locator>", "sha256": "<file SHA>", "record_binding": "matched", "verification": "verified", "selector": {}}],
  "evidence_gaps": [], "evidence_diagnostics": [], "provider_requests": 0, "local_only": true
}
```

证据权限、绑定或原件失败仍保留已选 `business_row` 并返回明确 `evidence_gaps`；SQL 补证诊断仅含异常类别和 SQLSTATE。元数据权限不足时不能独立确认 canonical 撤回门，须以该缺口解读保留的公版事实。启用核验而有缺口时退出 `3`；未查到为 `1`，通过请求的核验为 `0`，参数错误为 `2`。公共核验输出重读原件时仍应用同样的文件上限。合成回归覆盖发布微秒边界、第 2 条 capture 与投影 90、累计来源、撤回恢复、错码/身份/时钟/日期/摘要/归档及无归档读取的定位模式，不连接 PostgreSQL 或上游。实际部署、权限与正式实库原件验收由独立控制端执行；本入口不新增 API、schema 或运行系统装配。

其他数据族见 [BLS 与 BEA](lineage-macro-agencies.md) 和 [初请、M3 与金融日频](lineage-macro-releases.md)。

### 普通 TDX 板块日 K 单行

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_CUTOFF" --verify-originals \
  --archive-root "$MDF_BOARD_ARCHIVE_ROOT" \
  board-record daily "$MDF_BOARD_CODE" "$MDF_TRADING_DAY" \
  --sector-id "$MDF_SECTOR_ID" --revision "$MDF_DAILY_VERSION"
```

`--sector-id` 和 `--revision` 可省略。代码沿用目录子命令的格式，六位码和 `sh`
路由只规范到准确原生身份 `tdx:board:sh:CODE`，不按名称或结果首行消歧。完整普通
业务身份按原值传给公版读端，显式身份冲突拒绝；返回多行须明确身份。公版
`members_at` 的统计身份与普通身份互斥，已确认的统计项返回无普通记录。

业务事实直接读取现有 `mdf_sector.daily_at` 七参数读口；日期严格使用
`YYYY-MM-DD`，同时传给 `start_day`、`end_day`，只接受该已入库交易日的准确行。
不把日期映射到最近日，不把历史行情日当作名录的观察截止日。默认选版、固定可见
版本、撤回/恢复和选中版本缺行的行为均由公版读端决定，不另选旧版。只有固定版本
明确抛出的 `sector_snapshot_not_visible` 转为正常查无；其他选择故障继续失败。

CLI 在读取前设置 `REPEATABLE READ READ ONLY`。业务行取得后，才在保存点内从
已部署 `daily_at` 唯一的 `sector_daily_release_at` 绑定解析补读 namespace，按准确
快照、ordinal、legacy 身份、日期及证据版本补读关系投影。补读还核对六值、原生
路由、来源、时钟及持久 locator/SHA 与公版行一致。作业/回执批次归属另用保存点
补读。元数据不可读、绑定不唯一或不一致时，保留公版事实并列出缺口，诊断只输出
异常类与 SQLSTATE。无需新增 HTTP API、表、函数或授权。

输出 JSON 沿用事实与证据分离的布局：

| 字段 | 实际形状与含义 |
| --- | --- |
| `state` | `found`；无记录仅返回 `{"state":"not_available"}` |
| `asset`, `key` | 资产 `mdf.market.tdx.sector.daily.native`；`key={code,day}` 使用完整原生身份和准确交易日 |
| `business_row` | 公版 `daily_at` 的完整行：快照/ordinal、普通与 legacy 身份、category、quote_code、trading_day、六个 `*_native` 值、三个 `native_*_unit`、来源及发布/接收/证据字段；整值 NUMERIC 转 JSON 整数 |
| `revision`, `version_available_at` | 当前选中快照及该快照的公版可用时刻 |
| `publication_id`, `evidence_revision`, `available_at` | 行实际证据快照、同一证据版本、该证据的可用时刻；累计快照沿用旧行时可与当前快照不同，不伪造发布决定编号 |
| `observed_at`, `received_at`, `persisted_received_at` | 原公版批次观察时钟、行接收时钟、数据库持久接收时钟；旧行无接收时钟时，核验成功才可补回 `received_at`，数据库空值仍保留 |
| `received_at_raw`, `evidence_frozen_at` | 核验绑定回执的原始纳秒串；证据 release 的签入/准备时钟 `prepared_at`，未知为 `null` |
| `batch_id` | 既有作业/回执能唯一证明的证据发布批次；不能从目录名猜测，未知为 `null` |
| `snapshot_summary` | 旧快照存在时为 `{revision,sha256,digest_basis:"postgres_jsonb_text_utf8",row_ordinals:[...]}`，否则 `null`；不是原回包摘要 |
| `originals` | 原件数组；回包角色为 `tdx_board_daily_response`，字段为 `{backend:"local",locator,sha256,representation:"bytes",max_bytes,role,record_binding,selector,verification,verified_bytes}` |
| `evidence_gaps`, `evidence_diagnostics` | 缺口分类字符串数组；SQL 诊断为 `{exception_class,sqlstate}` 数组 |
| `provider_requests`, `local_only` | 恒为 `0`、`true` |

省略核验参数只返回持久定位，`record_binding`、`verification` 均为 `not_checked`，
`verified_bytes=null`；不读取、stat、resolve 或查找文件。核验仅读取元数据确定的
一个 `raw-batch.json` 普通文件（最多 32 MiB、4,096 个 capture）；只允许显式根内的
真实路径，拒绝越界软链接、FIFO、设备、目录及超预算文件。旧版显式保留的
`proofs[].{path,sha256}` 回包指针可指向另一个归档批次；多指针歧义直接报缺口，
不探测多个文件，不从 `--archive-root` 猜路径，不扫描归档或访问上游。

raw-batch 是 JSON capture 数组，支持实际 JSON 排版；不要求重新序列化后仍是文件
子串。按持久请求摘要及操作、市场、代码、offset/count、完整请求/接收串唯一绑定
`proofs`，回执摘要基于 `tdx_sorted_compact_json_utf8`。旧 capture 可省略显式
`period`，实际请求仍必须是 GetIndex Type9。复用通用日线解码及原行定位 helpers，
核对完整请求帧、响应身份、可选 setup 帧、压缩边界、唯一交易日、六项整数值及
单位；GetIndex 量保持协议解码的原生整数，不另套股票缩放。完整纳秒时序须满足
请求不晚于接收、接收不晚于签入和证据发布，并核对 PostgreSQL 的微秒舍入投影。

核验成功后 `selector` 追加 `json_pointer`、`native_row_index`、
`receipt_file_byte_range`、规范化 `receipt_sha256/receipt_digest_basis`、
`persisted_request_ordinal`、`receipt_requested_at/receipt_received_at/received_at_raw`、
准确 `request={operation,market,code,period,start,count}`，以及 `request_wire` 和
`response_wire` 的 base64 文件范围与解码字节 SHA。响应另含 `frame_byte_range`、
`frame_header_bytes`、`body_encoding`、`decoded_body_byte_range`。序号从 0 开始；
所有字节范围均为对应文件、响应流或解压 body 中从 0 开始的半开区间。
`business_row_locator`、`evidence_revision` 在定位模式也可用。

只有文件摘要、持久请求、协议、业务行和时钟均一致，才可同时为
`record_binding=matched`、`verification=verified`。旧版缺少等价回包定位或留存仅为
快照时仍返回业务行及缺口；唯一旧快照原行可另返回
`role=tdx_board_daily_snapshot`、`representation=canonical_snapshot`、
`record_binding=snapshot_only`，请求核验时 `verification=snapshot_only`。
快照 SHA 不会冒充回包已核。没有根目录许可或任何补证错误都保留事实；请求核验
存在缺口时退出 `3`。合成回归不连接实库或上游，真实发布时点、旧版留存覆盖及
权限组合由控制端独立验收；本地回归不构成真实归档验收结论。

## 沪深场内基金目录单行

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_FUND_CUTOFF" --verify-originals \
  --archive-root "$MDF_FUND_ARCHIVE_ROOT" \
  fund-directory SH "$MDF_FUND_CODE" --revision "$MDF_FUND_DIRECTORY_VERSION"
```

交易所只接受 `SH`、`SZ`，代码为六位数字。`--revision` 可省略。发布选择沿用
`PostgresFundStore` 使用的公版 `mdf_fund.release_at`，业务行读取
`classified_members_at`；仅当该函数未安装时使用同库的 `members_at`，并返回
`compatibility`。固定版本仍受发布截止、撤回及恢复规则约束。按已选版本、市场和
准确代码取行，缺行不回退旧版，也不把行情 `security_id` 当作基金身份。
仅明确的 `tdx_etf_version_unavailable` 映射为历史不可见，其他事务、权限和产品错误
保留故障类别，不冒充无记录。

先独立读取业务事实，再在同一只读可重复读事务的保存点中，通过
`mdf_fund.binding` 唯一绑定补读该版、该市场、该代码的留存元数据。
`directory_row` 保留公版业务事实，`publication` 表示截止点的有效发布或恢复决定，
`available_at` 保持公版首次发布口径；规范化目录摘要单独放在 `snapshot_summary`。
`supporting_evidence` 和 `originals` 分开列出实际留存的证据角色，不输出整行已证的
合并结论。补读权限、绑定、映射和回执失败均保留已选事实并报告 `evidence_gaps`；
SQL 诊断只含异常类别和 SQLSTATE。

核验按字段用途分别处理：

| 原件角色 | 核验内容 |
| --- | --- |
| `tdx_directory_response` | 同一 GetCode 原件的市场、offset、请求与响应帧、纳秒接收时钟、持久页摘要、唯一代码、短名和 29 字节原行；返回 JSON Pointer、帧及原行字节范围和摘要 |
| `official_directory` | 官方主表准确代码行中的名称字段、基金类型与交易所原始类别，不以行情短名代替官方名称 |
| `official_limit_20pct` | 20% 官方附表中的代码成员或完整列表负证，核对该行已发布的布尔值与状态 |
| `official_t0` | T+0 官方附表中的代码成员或完整列表负证，核对该行已发布的回转状态 |

官方响应核对留存 URL、来源身份、payload SHA-256 和回执时钟。沪市 JSON 核对
完整页声明及准确 `result` 行；深市 XLSX 在 ZIP/XML 大小限制内校验工作表名称与
关系，只读取 `sheet1.xml` 的实际行和字段，返回原生行号及单元格位置。
附表角色依据留存元数据。阴性结论须先核验同版官方主表中的基金行。沪市核对
专表自身的分页完整性；深市核对该次发布保留的目录互补完整性元数据，T+0 还比对
业务日期、主目录 SHA 与两个元数据摘要。深市的这一结论范围为发布留存的完整性
证据。附表材料缺失时单独报告证据缺口。

省略 `--verify-originals` 时只返回事实、定位及元数据，不打开归档。
核验只读显式 `--archive-root` 内的普通文件，拒绝越界软链接及特殊文件；GetCode
批次上限 64 MiB，单份官方响应上限 4 MiB，XLSX 解包总量上限 16 MiB、单成员
8 MiB。TDX 原件仅在留存任务位置或显式根内的确定位置查找，不扫描归档目录。
原件字节摘要与记录绑定都通过才标记 `verified`。仅许可 `official-fund` 根时，
仍可核验官方材料并返回业务行，同时报告独立 TDX 缺口；核验退出 `3`。
已发布字段明确表示未匹配 TDX、且没有留下匹配主张的记录标记 `not_claimed`；
已声明但不可核验的行情或官方材料报告证据缺口。命令只读现有发布与留存归档。

## 指数目录单行

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_INDEX_CUTOFF" --verify-originals \
  --archive-root "$MDF_INDEX_ARCHIVE_ROOT" \
  index-directory "$MDF_INDEX_CODE" \
  --official-id "$MDF_INDEX_OFFICIAL_ID" --revision "$MDF_INDEX_DIRECTORY_VERSION"
```

`--official-id`、`--revision` 均可省略。版本选择复用公版 `RelationalIndexCatalogReader.select`，默认取截止点已发布的目录，固定历史版仍须通过发布、撤回及恢复的时间门。仅明确的 `tdx_index_directory_snapshot_unavailable` 映射为历史不可见；运行未就绪、权限或查询失败保留故障类别。按已选版本的 **主代码和准确官方身份** 查 `index_primary`；同码多主项须用 `--official-id` 消歧，别名、相关收益代码及行情路线不能代替主项或官方身份。选定目录缺行时不回退旧版。

CLI 自动沿用 `mdf_index.versions` 的唯一 backing。兼容参数 `--schema` 仅断言与该绑定相同，不能切到另一目录。先选业务行，再在只读事务的保存点内按该版本和官方行补读发布、`index_source_record` 及 `index_acquisition_request`。`directory_row` 始终保留选中的发布事实；补读失败列入 `evidence_gaps`，SQL 诊断只含异常类别和 SQLSTATE。规范化目录的摘要仅放在 `snapshot_summary`，不充当原件摘要。

省略 `--verify-originals` 时只返回留存定位和元数据，不打开归档。核验只读显式允许根内的有界普通文件，上限为 32 MiB，沿用公共路径准入及读取机制，拒绝越界软链接、目录、FIFO、设备和超预算文件；不扫描主机、不调用上游。路径和 SHA 取自当版官方行的原 provenance，回执补定位须同时匹配来源 URL、摘要和观测时刻，不能从较新证据猜路径。

当前行级适配支持 CSI 官方目录 JSON 的 `data[N].indexCode` 和 SSE 官方目录 JSON 的 `result[N].indexCode/tIndexCode/nIndexCode`。严格核对来源端点、容器及字段类型、持久行号、代码、系列、名称和收益分支。SSE 优先价格主项，仅有一个收益槽时才接受该槽作为主项；不会把价格主项下的附属收益槽当成独立主项。CSI 未标收益的短名须由同一持久来源记录中已核验的明确收益分支补证，定位中列出该依据。未适配的来源或格式返回明确缺口。

只有发布行、来源 provenance、原 JSON 行及文件 SHA 全部绑定，才标记 `record_binding=matched`，随后公共摘要核验才可为 `verified`。归档缺失、根未许可、元数据不完整、错行、不同身份或错误收益类别均保留业务事实；请求核验而证据存在缺口时退出码为 `3`。合成回归不连接真实库，真实发布与归档验收另行完成。

## 指数原生日 / 周 K 单行

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_INDEX_CUTOFF" --verify-originals \
  --archive-root "$MDF_INDEX_ARCHIVE_ROOT" \
  index-bars "$MDF_INDEX_OFFICIAL_ID" 1d "$MDF_INDEX_DAY" \
  --revision "$MDF_INDEX_SOURCE_VERSION" --release-id "$MDF_INDEX_RELEASE"
```

周期支持 `1d` 和 `1w`；周线用 `index-bars "$MDF_INDEX_OFFICIAL_ID" 1w "$MDF_INDEX_DAY"`。`OFFICIAL_ID` 必须为准确官方身份（如 `series:sse:000001`），不能传裸代码或行情身份。CLI 默认从现有 `mdf_index.versions` 视图解析唯一的指数读侧 schema。未建立该视图的环境可显式传入与 Web 一致的 `--tdx-index-roster-schema`。连接角色须能读取公版目录、原生日/周线投影、覆盖事件和发布账本。

业务行复用 `IndexKline(conn, Store(schema), head).selection/admitted_identity` 的目录、覆盖与撤销资格，再用 `index_kline_store.VISIBLE` 的发布门和排序选取同一行。不调用查询补采集或上游。`--revision` 精确固定 **source version**，不接受目录快照替代；`--release-id` 精确固定该来源下的观察 release，过滤先于 `DISTINCT ON` 选胜。两项均可省略。`--security-id` 只能缩小同一已准入官方身份的路线，不能绕过资格；共享路线、别名/裸代码歧义或未准入路线明确拒绝。

周线入参日期先归到同周周一 `slot` 再查表，同周不同日期返回同一业务行身份。业务行保留实际 `source_date`、对齐的 `date/week_end` 和三态 `is_complete`；未知保持 `null`。原件按实际来源日定位唯一周行，同时拒绝同一回包中重复的周 slot。`is_complete=true` 须满足 `source_date == week_end` 且原始接收时刻不早于该日收盘确认时刻，已知状态须与该条件一致；未收周不得用周末替换来源日，未知日历不得推断为完整。完整周和未收周可以共用同一归档，但原行序号、日期及字节区间分别返回。

输出分开返回 `source_version/revision`、`identity.catalog_snapshot_id/coverage_snapshot_id`、`identity.security_id`、`release_id/observation_release` 及真实 `publication_id/publication`。覆盖原件的相对路径只按该 source version、官方身份、路线、period、摘要与接收时钟唯一匹配的不可变事件根解析，不能使用当前目录或用户归档根猜路径。持久化的 `read-through:offset:count` 没有 ingest publication 是正常分支：发布字段以 `kind=retained_release` 标明真实观察 release 身份和可用时间；核验原件请求的 offset/count 仍须一致。

核验读取显式允许根内的普通文件，逐个检查真实路径，拒绝越界软链接、FIFO、设备和超预算文件。支持留存 JSON/JSONL capture、旧 standard 作业目录内有界的 `capture.jsonl`，以及 `wire.jsonl` 连同 `sdk.stdout`、`origin.json`。只解析留存请求与响应，不装配来源、运行 SDK 或访问网络。standard 日/周线复用公版股票日线的请求、delta 和数量精度机制，并核对指数涨跌家数及 volume 的原生缩放；exHQ 核对独立请求和 float32 原行，保留精确十进制映射，不把 amount/position/trade 解释成已资格成交量或成交额。仅在明确期望 `1w` 时接受 Type5；日线仍须 Type9，请求市场、代码、周期、范围与响应身份均逐项核对。留存流及配套文件按 `GetIndexWeek/ExBarsWeek` 或 `GetIndexDay/ExBarsDay` 标签匹配，定位中保留对应 period。两者都核对唯一本地原行日期、六值（含未资格活动字段的 `null`）、单位、完成时钟、观测时钟与发布可用时间。保留纳秒原时钟，按指数入库协议用 Python 微秒截断比对数据库时间，同时用全精度检查请求/接收/完成顺序。实际接收时钟与来源出版、观察 release 身份分开返回。

原件定位返回 JSON Pointer、JSONL 行号及文件范围（适用时）、原始行序号、响应帧范围和解压后原行半开字节区间。只有协议、路线、日期、六值、时钟和发布摘要全部绑定，才允许 `record_binding=matched`，随后文件字节核验才可能为 `verified`。缺少原件、事件根、元数据权限或任何错配都保留已发布业务行并给出 `evidence_gaps`，核验退出码为 `3`。合成测试不连接 PostgreSQL；真实库、部署接线与实际归档验收须另行执行。

## 沪深 ETF 原生日 / 周 K 单行

```bash
uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_ETF_CUTOFF" --verify-originals \
  --archive-root "$MDF_ETF_ARCHIVE_ROOT" \
  fund-bars daily SH "$MDF_ETF_CODE" "$MDF_ETF_DAY"

uv run --locked python -m scripts.mdf_record_lineage \
  --as-of "$MDF_ETF_CUTOFF" --verify-originals \
  --archive-root "$MDF_ETF_ARCHIVE_ROOT" \
  fund-bars weekly SZ "$MDF_ETF_CODE" "$MDF_ETF_DAY" \
  --revision "$MDF_ETF_VERSION"
```

市场仅支持 `SH`、`SZ`，代码为六位 ASCII 数字。日线精确匹配交易日，周线同一 ISO 周内任意日期定位同一行。首先单独调用现役 `mdf_fund.etf_daily_at` / `etf_weekly_at`：日线默认逐行选择版本，周线默认先选择一个发布快照；不会因该快照缺少目标周而回退旧快照。`--revision` 固定发布版本，仍须满足 `--as-of` 门，发布前一微秒无记录。已知的 `tdx_etf_version_unavailable` 指定版本异常映射为无记录，其他 PostgreSQL 查询异常保留原错误类别、SQLSTATE 和诊断，不冒充无记录。不调用产品实时回源分支、SDK、采集器或归档服务。

事实选中后，在同一只读快照的保存点内从 `mdf_fund.binding` 解析 canonical schema，按所选版本、市场、代码、日期及日线 security ID 补读证据，日线行号沿用公版排序。发布账本的决定时刻、可用时刻及有效时刻都必须通过截止点，撤回或取代时不可见，恢复后仍沿用原版本。补读权限不足、元数据缺失或归档不可读保留 `business_row`，输出 `evidence_gaps`；补读 SQL 错误只额外返回异常类别与 SQLSTATE，不包含原始异常消息。

日线读取 provenance 中确定位置的 `raw-batch.json`，核对持久文件摘要、`provenance.requests` 中唯一的市场/标的/请求参数、完整请求与接收时钟及回执摘要，再独立解码 Type9。旧 JSON 排版或省略显式 period 的留存只在同一持久摘要、请求证据和实际 Type9 帧能够共同补证时接受；缺少请求证据或摘要不能仅凭相同价格通过。周线读取 `<市场前缀代码>-<offset>-main/complete.json` 和 `capture.jsonl`，连接 checkpoint 的 `etf-week-scope` 模式、offset/count/代码及文件摘要，再按行内持久回执 SHA、请求范围和完整接收时钟定位唯一 Type5 回执。两种周期都复用标准 TDX 解码及行定位机制，核对原生日期、六项整数值和单位；ETF 量保留原生 lot 整数，金额为 0.001 元整数，不改变股票或指数的缩放。

周线保留真实 `source_native_day`、`week_end` 和三态 `is_final`；按实际来源日绑定，拒绝同周重复原行。已知完整状态须与来源日等于周末交易日且接收时刻不早于当日 15:05 一致，未知状态保持 `null`。接收原字符串保留至纳秒，既核对 PostgreSQL 的微秒舍入投影，也用全精度比较请求、接收与首次发布时点，不能利用截断隐藏晚到回执。

`revision/publication_id/publication`、`version_available_at/version_batch_id` 表示公版选中的发布，`publication_state` 单独记录截止时点的最新撤回/恢复决定；`evidence_revision/evidence_publication/evidence_ordinal`、`evidence_available_at/batch_id` 表示核验绑定的采集证据发布及批次。周线的 `first_available_at` 保留该行首次可用时间。累计快照或恢复发布沿用旧行时，在该精确时刻检索与持久回执身份、实际来源日、周范围、六值及元数据一致的原发布，原发布可以与当前发布共用版本。只对唯一命中的归档进行核验。无法确定唯一路径时保留事实并报告证据缺口。canonical 内容摘要仅在 `snapshot_summary` 返回，不能作为原件摘要替代。

省略 `--verify-originals` 时，根据发布元数据返回原件定位，文件保持未核验。启用核验后，只读取显式 `--archive-root` 内的普通文件，逐个检查真实路径；拒绝根越界、设备、FIFO、目录和超预算文件。原件上限为 32 MiB，周 checkpoint 为 64 KiB，公共输出核验重读时继续施加相同上限。定位包含归档路径、checkpoint 摘要、JSON Pointer、适用的 JSONL 行号（从 1 开始）、原行序号、回执文件范围、base64 帧字段范围、响应帧范围及解压后原行半开字节区间。摘要正确但身份、周期、日期、数值、时钟或唯一性不符仍不能为 `verified`；事实已找到而请求的核验存在缺口，退出码为 `3`。

合成回归沿用既有 ETF SQL fixture 的公版列与选择合同，覆盖离线 CLI 和协议绑定；不声称执行过 PostgreSQL 或真实归档验收。部署函数、只读权限、实际累计发布与真实原件的端到端核对由控制端另行完成。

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
