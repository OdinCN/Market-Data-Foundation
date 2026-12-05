# ETF 原生 K 线本地读侧

保留资产 `mdf.market.tdx.etf.daily.native@r1`、能力 `etf_daily_candidate`，
在普通资产目录及 `READ_ONLY_RUNTIME_ASSET_READERS` 登记。日／周共用查询工作台，
以市场和六位代码选择标的；不使用官方指数身份或股票名册代替 ETF 身份。

## 装配与读取边界

`create_timeseries_preview(etf_kline_read_session=...)` 显式装配读会话；
命令行 `--tdx-etf-kline-public-schema` 指定已经存在的基金公开读 schema。
Host 继续管理连接与权限；`etf_kline_session(..., connector=...)` 支持注入原连接器。
该参数不启用基金名录的独立页面装配，名录页面仍沿用 `--tdx-fund-public-schema`。

每次请求在同一 `REPEATABLE READ READ ONLY` 事务中读取公开函数
`etf_daily_at(cutoff,start,end,market,code,pinned)`、
`etf_weekly_at(cutoff,start,end,market,code,pinned)`，以及同截止
`release_at`、`members_at` 和 `mdf_calendar.days_at`。
没有按名称猜测视图输出、迁移、重建投影或授权操作；缺函数、缺权限、超时明确为 503。
没有可用日历发布时保留未知日数，不猜星期或套用当前日历。

默认查询只读本地。服务单独装配 ETF 周线来源时，可在同一接口显式补缺。
ETF 行情入口提供查询和接口说明，采集及周期任务继续使用各自的能力合同。

## 接口与分页

- 主口 `GET /api/r5/tdx/etf/daily/query`：默认 `period=1d`，
  接受 `day`、`1w`、`week` 周期别名；`day` 参数仅为周 K 日期别名。
- 旧口 `GET /api/r5/tdx/etf/weekly/query` 只读同一原生周发布，默认周 K。
  日／周路径均有 `instruments` 和实际可读取的 `help`。
- `market=0/1` 分别为深／沪，`instrument` 必须带市场。
  不给标的时为已留存行情横截面，不宣称历史全市场成员全集。
- 日 K 的 `start/end` 成对；省略时取匹配条件内最近留存日截面。
  周 K 可给单侧日期边界；省略时返回所选发布的所有周。
  周内日期按原生 `week_start` 定位相同周。ETF 的 `latest=true` 不准入，兼容 `false`。
- 日 K 默认按截止合并发布，每行保留自己的 `version/available_at`；
  响应 `version=null` 不代表没有数据。显式 `version` 限定单个发布。
- 周 K 由公开函数选取一个发布，返回该 `version`，翻页固定它。
  保留 `first_available_at`、`snapshot_available_at`、`publication_id`、
  来源日期、原始接收时点与 `is_final`；绝不以日线重算或以较新证据补历史。
- 首次响应固定 `as_of` 和 `catalog_version`，所有后续页沿用；
  `none` 明确固定无名录发布。名称来自该截止名录，历史留存但不在名录的标的仍可查询。
  标的搜索支持同截止名称或代码；无历史名称时仅代码，不回填较新名称。
- SQL 先排序、再分页：日期按 `order=asc/desc`，同日市场、代码升序。
  `offset<=2147483647`；日 K `limit<=10000`、周 K `limit<=1000`。
  标的选择口扩展为服务端分页，最多 100 项；页面每页 50。
  不沿用旧 instruments 一次返回整个名册的无分页输出。

计数、去重（原关系函数）、排序、行情分页和标的聚合均在 PostgreSQL。
应用只接收请求页，页面没有二次分页。SQL 语句设 15 秒上限。
周发布身份探测可能在数据库内扫描所选发布；未对实库规模或延迟作资格声明。

## 近期周线显式补缺

沿用 `period=1w` 的主接口和周线兼容入口。查询需指定已在同一截止的基金名录验证的
沪深 ETF、起止日期或 `day`，并传 `local_only=false`。服务按北京时间接受自当前周周一起
向前四周至当天之间的区间。首查 `offset=0`，每页能容纳整个周范围。
日线、横截面、续页、显式 `as_of`、`version` 或 `catalog_version` 均继续只读本地。

服务在只读事务内核实留存、标的和交易日历，事务结束后才可读取已绑定的原生周线来源。
本地同周已有行时直接使用，包括已有未收周。取得的临时行带 `storage=temporary`，保留原始
源接收时间、来源交易日和收周状态，`available_at`、`version` 与 `publication_id` 为空。
响应的顶层发布身份继续指本地发布。上游请求数和补取结果随本次响应返回。

用 `scripts/build_tdx_driver.py --etf-weekly` 离线构建单独的 ETF 周线驱动，使用已钉定
的 injoyai/tdx v1.0.0 派生版本。服务同时指定 `--tdx-etf-kline-public-schema`、
`--tdx-etf-weekly-driver`、`--tdx-etf-weekly-driver-sha256` 和既有 `--tdx-endpoint` 才
启用此来源。端点使用已批准的 IP 地址和端口。接口帮助的 `readthrough_enabled` 显示装配状态。

## 结果与缺口

原生 OHLC、量、额原样保留。只有关系返回的三个单位分别为
`0.001 CNY / lot / 0.001 CNY` 才生成元价格、手、份及元成交额；
其他单位保持 `UNVERIFIED`。使用 Decimal 转换，不对原生整数四舍五入。

界面显示请求预览、curl、表格、原始响应、HTTP 状态、耗时和北京时间完成。
条件改动取消旧请求；分页失败保留有效原页供显式重试，拒收错截止、错版本或错市场代码。
基金名录导航沿用本次行情的截止和名录版本。
日历的休市依据、未知日数和未收时段与原生未收周分别显示。

没有采集计划证据时，`missing.assessed=false`，不由空表推断来源无报价、
停牌或完整覆盖。`coverage.state=LOCAL_OBSERVATIONS_ONLY` 明确保留覆盖未核实。
原关系未输出的原包上下文、逐日对账、执行范围和原作业回执不在本切片伪造。
`request_id`、`directory_versions` 等计划参数明确拒绝。
公开函数无任何行时无法证明空发布身份，显式钉该版本返回 400；
此边界不能解释为数据库中没有该版本。

## 验证

确定性回归见 `tests/test_etf_kline.py`、`tests/test_etf_weekly_readthrough.py` 与 ETF 工作台测试，
覆盖实际目录入口、市场身份、精确截止、日／周切换、分页、错误恢复、取消与 API 说明。
既有基金名录和指数查询组件同时回归。

`tests/test_etf_kline_postgres.py` 仅显式 opt-in，在 `/tmp` 下的隔离 Unix socket、
`nobody` 数据库角色运行。测试中的表和数据全部合成；公开关系 SQL 固定在
`tests/fixtures/etf_kline_reader.sql`，仅改测试命名空间。
测试不允许 LAN、共享库或上游服务。真实样例回放和实际运行限制由事务回执单独记录。

同地址实页可继续使用 `web/scripts/check-live-workbench.mjs` 的配置用例，
指定 `prefix=/api/r5/tdx/etf/daily`、`result=ETF K线结果`、周期及横截面日期。
选择单标的还须实际点击名录搜索及选择市场代码；仅填表或基准端口结果不能替代验收。
