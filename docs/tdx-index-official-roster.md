# 官方指数名录

工作台的「指数列表」读取已发布的指数关系数据。以下三个接口均为 GET，响应中的 `provider_requests` 为 `0`。

| 接口 | 用途 |
| --- | --- |
| `/api/r5/tdx/index/roster/metadata` | 获取可见快照、系列和分类等筛选项 |
| `/api/r5/tdx/index/roster/query` | 按条件读取官方指数、官方身份和覆盖证据 |
| `/api/r5/tdx/index/roster/picker` | 按搜索词、官方身份或精确行情身份选择指数 |

查询使用 `view=official_series`。`series` 接受 `all`、`sse`、`szse`、`bse`、`csi` 或 `cni`。`index_category` 和 `compiler` 取自元数据的选项值。`search` 支持代码、简称和拼音。摘要列表可加 `projection=summary`，详情可用 `official_id` 定位。

将 `MDF_BASE` 设为服务地址。查询示例使用北京时间截止点。

```sh
curl --get "$MDF_BASE/api/r5/tdx/index/roster/query" \
  --data-urlencode 'view=official_series' \
  --data-urlencode 'series=csi' \
  --data-urlencode 'search=932000' \
  --data-urlencode 'as_of=2026-12-04T10:00:00+08:00' \
  --data-urlencode 'projection=summary' \
  --data-urlencode 'limit=20'
```

下一页使用响应的 `next_offset` 并保留本次筛选、`as_of`、`snapshot_id` 和 `coverage_snapshot_id`。`available_at` 记录名录可供查询的时间，`as_of` 记录本次读取的历史截止点。相同截止点和快照绑定可用于历史复查。


## 覆盖证据与连接

`native_kline` 按选定覆盖快照列出日线和周线的已发布证据，保留标准及扩展行情路由。响应的 `daily_inventory_status=NOT_QUERIED` 与行的 `daily_available=null` 表示日线库存未知。

使用 `scripts/mdf_cpi_timeseries_web.py` 启动时，添加 `--tdx-index-roster-schema <schema>`，指向已经发布指数名录的 PostgreSQL schema。入口复用部署的 TDX PostgreSQL 连接，查询在只读事务中执行。连接需具备该 schema 的访问权、目录及覆盖投影的查询权，以及所用解析函数的执行权。未绑定名录读取时，接口返回 `503` 和 `tdx_index_directory_runtime_not_assembled`。

## 原生 K 线本地查询

`GET /api/r5/tdx/index/kline/query` 从选定名录及覆盖快照解析官方身份，读取已发布的原生日线和周线。请求参数 `period` 为 `1d` 或 `1w`。每条结果返回实际行情路由 `security_id` 和原生单位。名录的日线库存以该路由在截止点仍可见的本地日线为准。

| `mode` | 请求参数 |
| --- | --- |
| `range` | `official_id`、`start` 和 `end` |
| `latest` | 可按 `official_id` 缩小查询范围 |
| `cross-section` | `date`，可按 `official_id` 缩小查询范围 |

周线按北京时间的周桶读取。输入同一周的任意交易日会选择同一周桶。已发布的当周进度会出现在 `rows` 中，并用 `is_complete` 区分完整周线。

```sh
curl --get "$MDF_BASE/api/r5/tdx/index/kline/query" \
  --data-urlencode 'period=1w' \
  --data-urlencode 'mode=cross-section' \
  --data-urlencode 'date=2026-12-02' \
  --data-urlencode 'official_id=series:csi:932000' \
  --data-urlencode 'as_of=2026-12-04T11:29:32+08:00' \
  --data-urlencode 'local_only=true'
```

翻页时提交响应的 `next_offset`，将响应的 `snapshot_id` 作为 `catalog_snapshot_id` 回传，同时保留 `as_of`、`coverage_snapshot_id` 和原查询条件。`coverage_status`、`coverage_reason` 和 `missing_windows` 给出本地持有范围及缺口，`provider_requests` 为 `0`。

库存可用 `GET /api/r5/tdx/index/daily/instruments` 核验。库存逐条保留可见发布的完整 `security_id`，包括扩展行情路由。

工作台复用 `--tdx-index-roster-schema` 指定的已发布 PostgreSQL 数据。原生读口使用其中已准备的 `index_kline_*` 投影和发布账本。区间完整性沿用 `mdf_calendar.days_at` 的交易日历。缺少该时点的日历证据时，`coverage_reason` 为 `calendar_coverage_unknown`。
