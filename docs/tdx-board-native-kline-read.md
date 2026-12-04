# 通达信普通板块原生 K 线本地读口

资产 `mdf.market.tdx.sector.daily.native@r1` 使用一个工作台查询原生日 K 和原生周 K。可从板块名录已验证的普通板块跳转，查询使用完整身份，例如 `tdx:board:sh:880302`。统计指数的字段含义见板块名录详情。

- `GET /api/r5/tdx/sector/daily/query` 接受 `period=1d|1w`，支持单板块和横截面。提供成对的 `start`、`end` 时按闭区间查询，两者相同可查一个日期。周 K 将日期映射到所处交易周，保留原生周起止、原生日、实收时刻、发布时点和收周状态。周线 `day` 可作周内单日期别名，同时给出区间时须与该日一致。
- `GET /api/r5/tdx/sector/daily/instruments` 查询普通板块选择器。筛选分类可用 `all`、`industry`、`concept`、`style` 和 `region`。
- 带时区的 `as_of` 是行情和名录共同的可见截止。后续页沿用首查截止、`board_version` 及返回的行情版本。当日线结果跨发布时使用行级发布身份和首查截止实现稳定翻页。周线使用同一已选原生发布。
- `identity_evidence=published_directory` 表示所钉名录可证该行的身份和名称。 `retained_identity` 表示普通行情关系留存该原生代码，所钉名录没有对应证据，名称留空。行情横截面覆盖本地行情留存。
- `GET /api/r5/tdx/sector/daily/help` 提供请求和返回字段说明。工作台显示实际请求、curl、原始响应、HTTP 状态、耗时和北京时间完成时刻。

价格单位有证据时按原整数除以 1000 展示指数点。已确认成交量单位为手，原成交额按千分之一元转换。无证据的量额和单位保持空值或原语义。以 `is_final` 标记是否收周。

服务显式指定 `--tdx-board-kline-public-schema` 后，使用获准的关系连接读取已存在的 `members_at`、`daily_at` 与 `weekly_at`。查询在可重复读只读事务内完成，来源请求为零。本地无留存时如实返回空行。统计观测、行情回源、采集、部署和生产授权由其他事务处理。
