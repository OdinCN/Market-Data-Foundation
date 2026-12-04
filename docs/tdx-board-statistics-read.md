# 通达信板块统计值本地读口

板块名录资产 `mdf.market.tdx.sector.roster@r1` 的「统计指数」分类提供原生指标。打开统计值查询可选日或周、历史时间及范围。工作台同时提供 API 说明、请求预览、curl、原始响应、HTTP 状态、耗时和北京时间完成时刻。

- `GET /api/r5/tdx/sector/statistics/query` 支持 `code`、`period=1d|1w`、源日边界 `start/end`、带时区的 `as_of` 及 `offset/limit`。结果按源日倒序、同日代码升序。续页固定首查返回的 `as_of`，留存发布身份由每行 `release_id` 和 `catalog_id` 记录。
- `GET /api/r5/tdx/sector/statistics/help` 说明参数、字段和时间口径。每行可查所选发布的本地可见时刻、来源时间及 `wire_sha256`。
- 原生字段按统计线协议槽位保存。日涨跌、停板家数只使用已证字段，显示数值和确认为整数的家数各自保留。周线保留原生周范围与源日，缺失的数值和未经确认的单位返回空值。业务值和原生整数沿用现役 JSON 数值类型。

服务通过显式 `--tdx-board-statistics-public-schema` 使用已有授权的 `statistics_at` 公读关系。查询在可重复读只读事务内完成。现役关系、采集和授权由原运行配置负责。
