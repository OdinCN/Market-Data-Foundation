# 沪深场内基金名录读侧

此切片复用 `mdf.market.tdx.etf.directory@r1`、`etf_list` 和
`/api/r5/tdx/etf/list`。普通装配沿用只读查询。ETF 名录的候选采集入口需要显式隔离装配，见下文。
查询采用工作台已有历史截止、请求预览、curl、响应状态栏和分页组件。
公开仓库只含合成夹具，不附业务名录、原件或运行配置。

## 装配与兼容范围

`create_timeseries_preview(fund_roster_read_session=...)` 接受显式读会话。
命令行入口可用 `--tdx-fund-public-schema` 指定已经存在的基金业务只读 schema；
`--tdx-index-roster-schema` 仍指定 #51 的官方指数 schema。
`fund_roster_session` 允许 Host 注入原有 connector；不加载其他提供方、执行迁移或启动任务。
默认 connector 沿用现有 DEV 绑定，授权与连接配置仍由 Host 管理。

基金和官方指数通过同一连接、同一 `REPEATABLE READ READ ONLY` 事务读取。
复用已有 `release_at`、`classified_members_at`、`member_evidence` 和 #51 的
目录读取；detail 另读公开 `source_materials` 和 `turnaround_evidence_at`。
没有 `classified_members_at` 时明确报告 `compatibility=members_at`，
只读同一基金库的旧投影，缺字段保留未核实。缺少所需函数、权限不足或读取失败为 503，
不初始化 schema、不改权限、不从其他库或上游补齐。
`release_at` 的白名单 `tdx_etf_version_unavailable` 保持同名 400；
其他 PostgreSQL 失败保持 503，原响应不进入 API。

此路由与现役整套基金运行时的同名路由不能同时装配。它是可独立审阅的读侧增量，
主控在集成时选择装配点；本变更不替换现役服务。

| 契约 | 本切片行为 |
| --- | --- |
| GET `query`、`filters`、`help` | 复用已有路径；无写操作 |
| `security_type` | 显式 fund 为所有基金；省略时有 product_group 默认 fund，否则 etf；all 为别名 |
| `access_scope` | all / listed / subscription / unknown；页面默认 listed |
| 产品分类 | etf / lof / closed / reits；交易型货币基金沿用 ETF 产品组 |
| 投资、交易属性 | 使用已有管理方式、投资方向、投资范围、T+0、20%和申赎范围 |
| 搜索、筛选 | 基金代码、名称、全拼、简拼、SH/SZ 限定代码；属性求交 |
| 已有细分 | `fund_subtype`、逗号分隔的 `fund_classification_tags` 按发布值求交 |
| 分页 | 默认 limit=100、order=desc；最多 100 行，无客户端二次分页 |
| `projection=detail` | 钉 version/as_of、准确 market / instrument、offset=0、limit=1 |
| `projection=full` | 保持默认；full/detail 保留公开分类与来源字段，summary 省略细分证据和资产组 |
| `limit_20pct` | true / false / unknown 按独立可空布尔列筛选，不由 status 推导 |
| 选项与计数 | 布尔选项为 true / false / unknown；四态 status 和交易规则计数独立保留 |
| `tag=20%涨跌幅限制` | 明确 400；不能用结构化状态伪造原始标签成员 |
| K 线、扩展详情、采集与策略 | 此切片不装配；现役调用者的整套能力仍须在集成时保留 |

`filters` 保持独立参数合同，仅接受截止/版本、projection、范围、交易所、产品组、
投资方向和管理方式，以及新增指数快照钉版参数；总数为完整目录总数。
options / filters 和四组计数来自同一发布，细分选项按上述上下文收窄；
交易规则计数只按范围和交易所统计，不受搜索或分页缩小。
未移植完整来源概况和 K 线路由提示，不应把该增量称为
整套现役基金页面的完全替代。读侧在本地对所选发布筛选、排序、计数并分页；
未作实库性能资格声明。

## 历史与身份

首次查询返回 `version`、`index_snapshot_id`、`as_of`，后续翻页固定三者；
`none` 明确固定“未使用指数快照”。页面检查返回身份和截止，拒绝错页，保留最后一张
有效结果供原页重试。修改条件取消旧请求并清除旧结果，显式新查询重新选择发布。
旧版带 `version/as_of` 的目录深链保留截止精度，可同时钉 `index_snapshot_id`；
登记的 `historyCutoff` reader 可以只带截止，不被月度 reference 成对规则拒绝。
同资产历史导航更新原控件和钉版，切换最新解除其固定身份。
detail 可返回 `classification_groups`、`tdx_reference_evidence`、
`turnaround_evidence` 与 `subtype_evidence`，沿用同一基金版本和截止。

分类与指数只使用截止时已经本地发布的事实。基金分类的 `classification_available_at`、
`subtype_available_at` 和来源的 `subtype_effective_from` 分别保留；
来源早期生效日不会令后发布的分类提前可见。旧投影不使用当前分类补齐。

基金身份为交易所与代码，行情 `security_id` 原样保留但不参与官方指数身份推断。
旧 `tracking_target` 保留已发布原义，不回写本次验证结果；
`source_tracking_target` 保留同样的源字段。新 `index_link` 独立返回在本次截止、
官方快照中验证的 canonical official_id，未核实为空。

| 情形 | 官方关联 |
| --- | --- |
| 主动 | 不产生官方关联，旧目标与独立业绩基准按发布字段保留 |
| 被动或指数增强 | 需要唯一管理方式、有可用时点的来源链接及明确 direct 指数目标 |
| 精确规范/官方源身份 | 在所选快照内解析；带代码时还须与官方代码/别名一致 |
| 只有裸代码或未明确跟踪方式 | 保持未核实，即使代码只命中一项 |
| 精确源身份仍指向多个规范成员 | ambiguous，不选择第一项 |
| 同码别名、共同编制身份 | 按官方成员及其 source_official_ids 归一；不猜 ID 前缀 |
| 多条行情路由或无行情 | 不影响已证实的官方身份，不声称行情可用 |
| 通过目标 ETF 间接跟踪 | 保留 target_etf，不能冒充直接关联 |
| 模糊名称、业绩基准、外部指数家族、缺来源 | official_id 为空，返回明确未核实状态 |

分类和来源字段采用允许清单；原件、内部路径、原始异常和凭据不进入响应。
原始类别、来源 URL、源代码/名称、哈希、来源观察时间和分类可用时点可在原始响应核对。
HTTPS 地址中携带用户身份的来源不会成为关联依据。

## 验证

确定性回归为 `tests/test_fund_roster.py`、`tests/test_fund_roster_compatibility.py`
和 `web/src/TdxFundRoster.test.tsx`，
覆盖真实组件点击、请求次数、目录入口、历史截止、双快照分页、失败恢复和 API 帮助。
测试中的封闭式基金明确为合成样本，不能证明现役存在真正封闭式成员。

`tests/test_fund_roster_postgres.py` 沿用已有隔离 PostgreSQL fixture，
仅接受 `/tmp` 下显式 Unix socket 和 nobody 角色；必须 opt-in，不能访问私有 LAN。
它验证现有 SQL 边界、旧字段兼容与只读权限，不含共享库迁移。
部署构建和实值验收沿用 `web/scripts/check-live-workbench.mjs` 的可配置用例。
实际执行结果、留存样本重放及未完成路径记录于交付事务回执，不能用合成用例代替实页验收。

## ETF 名录隔离写候选

在已有产品启动命令上选择 `--tdx-etf-list-port <独立端口>`。只有同时提供
`--allow-tdx-etf-list-write` 与 `--tdx-etf-list-write-factory <module:factory>`
才装配写入。factory 返回显式 `enabled=True` 的 `EtfListWriter`，绑定独立
journal、canonical ledger、TDX 基金名录来源和已有日历读能力。隔离监听地址为
127.0.0.1。两个同源 POST 分别是 `/api/r5/tdx/live-workbench/etf-list/jobs`
和 `/api/r5/tdx/live-workbench/etf-list/strategy`。其余资产继续使用原装配。

适配后的来源提供 `scope(kind)`、`for_scope(kind, adopted_scope)` 和
`collect(kind, artifact, ledger)`。最后一项返回已归一值、请求证据和请求计数。
归档采集器未装配到公版运行环境。离线复验用独立适配器读取已留存原件，
以 `acquisition_mode=offline_replay` 入队，实际来源请求必须为 0。多份响应的
逐件原始体哈希与清单摘要保存在 provenance；顶层 `raw_sha256` 仅表示提供的
单一原始体哈希，缺省为空。请求观察记录不用于补这个字段。
`postgres_etf_list_ledger(connector, schema)` 使用独立、已预建的 canonical
schema。入口不安装 schema。名录查询仍由 `FundRosterReader` 处理，候选的存储
适配器从 canonical 发布回读，保留版本和截至时间。此绑定只提供基金名录，
指数快照与 ETF 日线范围仍由各自读能力提供。

journal 在独立目录内持久化原意图、策略开关及审计。归档的作业字段、发布
occurrence、基金业务值比较和周期 UUIDv5 规则沿用。策略默认暂停，独立执行器
每分钟回读意图，仅在已知交易日北京时间 09:00 起建立当日槽。暂停跳过新槽，
已受理任务按原号继续。相同意图重试只回读，手动请求占用周期号返回冲突。
重启读取 queued 作业。目录作业在 stage 留存前中断，按已受理范围和原号续跑。
其他未暂存的中断保留原号失败，已经暂存的不确知发布按原 occurrence 核实。
业务值相同的新号引用既有版本，每次有变化的发布只有一个 occurrence。结果按钮固定
作业回执中的发布版本，再由用户查询。

确定性复验包括 `tests/test_tdx_etf_list_write.py`、
`web/src/TdxEtfListFlow.test.tsx`、全登记提交矩阵和执行导航测试。
`check-collection-submit.mjs` 的 ETF 协议适配校验独立策略身份与
1440/1180 宽度布局。现有冻结 OpenAPI 对应基础 API 与独立 Macro/管理 API，
隔离装配的路由以实际 `/openapi.json` 检查，并验证普通装配不暴露这两个 POST。

在可用的隔离测试主机上，可使用同一构建分别启动合成写和只读 HTTP 样本。
以下端口可替换为本任务另行分配的独立端口，状态目录需要全新。

```sh
PYTHONPATH=.:scripts uv run --offline --locked python tests/serve_tdx_etf_list_fixture.py \
  --port 28865 --state-directory artifacts/etf-http-write
PYTHONPATH=.:scripts uv run --offline --locked python tests/serve_tdx_etf_list_fixture.py \
  --port 28866 --state-directory artifacts/etf-http-read --read-only
node web/scripts/check-etf-list-write.mjs \
  http://127.0.0.1:28865 http://127.0.0.1:28866 artifacts/etf-http-evidence.json
```

浏览器脚本从目录进入，核对单次作业 POST、简报原号、执行选中行、发布版本、
七行合成值、策略开关的独立 GET 回读及只读页面的提交边界。Unix socket
PostgreSQL 可用同一 writer 接入控制者预建的隔离库，另行核实真实提交与缓存恢复。
