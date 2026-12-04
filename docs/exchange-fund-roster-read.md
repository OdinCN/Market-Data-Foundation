# 沪深场内基金名录读侧

此切片复用 `mdf.market.tdx.etf.directory@r1`、`etf_list` 和
`/api/r5/tdx/etf/list`。在资产目录登记只读 reader，不登记采集、周期或执行能力。
查询采用工作台已有历史截止、请求预览、curl、响应状态栏和分页组件。
公开仓库只含合成夹具，不附业务名录、原件或运行配置。

## 装配与兼容范围

`create_timeseries_preview(fund_roster_read_session=...)` 接受显式读会话。
命令行入口可用 `--tdx-fund-public-schema` 指定已经存在的基金业务只读 schema；
`--tdx-index-roster-schema` 仍指定 #51 的官方指数 schema。
`fund_roster_session` 允许 Host 注入原有 connector；不加载其他提供方、执行迁移或启动任务。
默认 connector 沿用现有 DEV 绑定，授权与连接配置仍由 Host 管理。

基金和官方指数通过同一连接、同一 `REPEATABLE READ READ ONLY` 事务读取。
仅执行已有 `release_at`、`classified_members_at`、`member_evidence` 和 #51 的
目录读取。没有 `classified_members_at` 时明确报告 `compatibility=members_at`，
只读同一基金库的旧投影，缺字段保留未核实。缺少所需函数、权限不足或读取失败为 503，
不初始化 schema、不改权限、不从其他库或上游补齐。

此路由与现役整套基金运行时的同名路由不能同时装配。它是可独立审阅的读侧增量，
主控在集成时选择装配点；本变更不替换现役服务。

| 契约 | 本切片行为 |
| --- | --- |
| GET `query`、`filters`、`help` | 复用已有路径；无写操作 |
| `security_type` | 默认 `etf` 保持严格 ETF；`fund` 为所有基金，`all` 为别名 |
| `access_scope` | all / listed / subscription / unknown；页面默认 listed |
| 产品分类 | etf / lof / closed / reits；交易型货币基金沿用 ETF 产品组 |
| 投资、交易属性 | 使用已有管理方式、投资方向、投资范围、T+0、20%和申赎范围 |
| 搜索、筛选 | 基金代码、名称、全拼、简拼、SH/SZ 限定代码；属性求交 |
| 已有细分 | `fund_subtype`、逗号分隔的 `fund_classification_tags` 按发布值求交 |
| 分页 | offset / limit / order，最多 100 行；无客户端二次分页 |
| `projection=detail` | 准确 market / instrument、offset=0、limit=1；返回脱敏来源字段 |
| `projection=full` | 明确 400；不公开旧运行时原件、路径和完整 provenance |
| `tag=20%涨跌幅限制` | 明确 400；不能用结构化状态伪造原始标签成员 |
| K 线、扩展详情、采集与策略 | 此切片不装配；现役调用者的整套能力仍须在集成时保留 |

`filters` 的 options / filters 和四组计数来自完整所选发布，搜索和翻页不缩小选项全集。
未实现现役细分选项的上下文收窄、完整来源概况和 K 线路由提示，不应把该增量称为
整套现役基金页面的完全替代。读侧在本地对所选发布筛选、排序、计数并分页；
未作实库性能资格声明。

## 历史与身份

首次查询返回 `version`、`index_snapshot_id`、`as_of`，后续翻页固定三者；
`none` 明确固定“未使用指数快照”。页面检查返回身份和截止，拒绝错页，保留最后一张
有效结果供原页重试。修改条件取消旧请求并清除旧结果，显式新查询重新选择发布。
旧版带 `version/as_of` 的目录深链保留截止精度；切换最新解除其固定身份。

分类与指数只使用截止时已经本地发布的事实。基金分类的 `classification_available_at`、
`subtype_available_at` 和来源的 `subtype_effective_from` 分别保留；
来源早期生效日不会令后发布的分类提前可见。旧投影不使用当前分类补齐。

基金身份为交易所与代码，行情 `security_id` 原样保留但不参与官方指数身份推断。
`source_tracking_target` 保留允许公开的原始目标字段；`tracking_target.index_id`
仅返回本次核验得到的 canonical official_id，未核实为空。

| 情形 | 官方关联 |
| --- | --- |
| 主动 | 跟踪目标为空，业绩比较基准独立保留 |
| 被动或指数增强 | 需要唯一管理方式、有可用时点的来源链接、直接指数目标 |
| 准确代码或已核别名 | 只在所选官方快照内精确匹配；有原官方身份时还须一致 |
| 裸码跨系列冲突 | ambiguous，不选择第一项 |
| 同码别名、共同编制身份 | 按官方成员及其 source_official_ids 归一；不猜 ID 前缀 |
| 多条行情路由或无行情 | 不影响已证实的官方身份，不声称行情可用 |
| 通过目标 ETF 间接跟踪 | 保留 target_etf，不能冒充直接关联 |
| 模糊名称、业绩基准、外部指数家族、缺来源 | official_id 为空，返回明确未核实状态 |

分类和来源字段采用允许清单；原件、内部路径、原始异常和凭据不进入响应。
原始类别、来源 URL、源代码/名称、哈希、来源观察时间和分类可用时点可在原始响应核对。
HTTPS 地址中携带用户身份的来源不会成为关联依据。

## 验证

确定性回归为 `tests/test_fund_roster.py` 和 `web/src/TdxFundRoster.test.tsx`，
覆盖真实组件点击、请求次数、目录入口、历史截止、双快照分页、失败恢复和 API 帮助。
测试中的封闭式基金明确为合成样本，不能证明现役存在真正封闭式成员。

`tests/test_fund_roster_postgres.py` 沿用已有隔离 PostgreSQL fixture，
仅接受 `/tmp` 下显式 Unix socket 和 nobody 角色；必须 opt-in，不能访问私有 LAN。
它验证现有 SQL 边界、旧字段兼容与只读权限，不含共享库迁移。
部署构建和实值验收沿用 `web/scripts/check-live-workbench.mjs` 的可配置用例。
实际执行结果、留存样本重放及未完成路径记录于交付事务回执，不能用合成用例代替实页验收。
