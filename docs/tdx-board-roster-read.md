# 通达信板块名录本地读口

资产 `mdf.market.tdx.sector.roster@r1` 登记在 TDX 行情接入包。资产工作台默认显示全部板块，使用普通细分行业口径。行业板块使用同一默认口径，可切换普通二级、普通细分、研究一级、研究二级、研究三级。横向分类还包括概念、风格、地区和统计指数名录。

- `GET /api/r5/tdx/sector/query` 返回分类总量、名录行与分页位置。`category` 省略时为 `concept`。全量分类用 `all`，行业口径参数为 `industry_scope`。代码、名称、全拼、简拼按精确、前缀和包含匹配排序，再分页。
- 首查可传带时区的 `as_of`，限制发布可见时间。`day` 是分类观测截止日期。后续页沿用第一笔已执行请求的分类、口径、关键词和日期，使用回执 `search_as_of`、`snapshot_id` 以及 `next_offset`。
- `GET /api/r5/tdx/sector/detail` 用同一截止、快照及 `sector_id` 查询原生板块身份、分类视图归属、节点和留存材料 SHA-256 摘要。分类归属描述名录视图。统计指数行提供名录证据与待核项目。
- `GET /api/r5/tdx/sector/help` 提供请求说明，`/status` 查看挂载读侧的当前可用性。查询工作台提供可执行请求和 curl 示例、原始响应、HTTP 状态、耗时及北京时间完成时刻。

名录来自本地关系发布。无可见发布为 `CATEGORY_UNAVAILABLE`，可见发布的查询无命中为 `NO_MATCH`。显式钉版必须在截止时点可见，否则返回 400。当前本地投影接受 `summary=true|false`。此前独立保留的原始四类快照身份不作为此投影的版本标识。

服务仅在显式装配 `--tdx-board-roster-schema` 时读取已存在的关系名录，使用可重复读只读事务，来源请求为零。装配使用已有授权的宿主读连接，须具备对板块发布函数和名录证据关系的读取权限。仅能调用 `members_at` 的角色不具备详情证据读取权限。该参数不创建关系或修改授权。板块成分股、原生行情和统计指标查询属于独立读口。

## 同采集批次的板块身份核对

`GET /api/r5/tdx/sector/identity` 按简称、全称或代码精确核对。用
`--tdx-board-identity-directory` 显式指定可信的本地板块采集留存目录；未装配时
返回 503，不回源。必填 `source_version` 是原始采集 ID，不是可被多个采集复用的
发布号。可用 `snapshot_id` 和 `archive_sha256` 钉住同版证据；`as_of` 限制可见时刻，
`day` 限制观测日，`offset` 和 `limit` 用于翻页。省略 `search` 返回分页名录。
重名返回全部匹配候选，不能把第一条当答案。统计项保留原生 ID，不补行情代码；
缺少同批证据的名称不视作已确认的别名。此入口只读，不查询成分或行情。

## 同采集批次的板块成分

`GET /api/r5/tdx/sector/members` 和 `/identity` 共用上面的目录、可见性和钉版参数。
仅覆盖概念「含可转债」880524。例：`?source_version=<采集ID>&search=880524&limit=50`。
必须指定原始采集 ID；多个采集可能使用同一个名录发布号，但成分不同。
翻页时保持原条件并带回 `search_as_of`（作为 `as_of`）、`snapshot_id`、
`archive_sha256` 和 `next_offset`（作为 `offset`）。不读取最新包替代缺件。

- 正向查询省略 `search` 默认 880524。可用同包已核的原生代码、名称或别名。
  只有当同包配置及名录唯一确认该概念时，才读取 `spblock.dat` 中对应原始标题下的成员。
  `MEMBERS` 按文件行序分页，`member_count` 是该篮子的全部市场代码对数，
  `total` 是本次筛选后、分页前的条数。文件摘要见 `archive_members`。
  `header.line` 与各行的 `line` 从 1 开始。保留七位 `raw_key`、`raw_market`、
  六位 `code` 和按通达信口径解释的 `market`，未知市场不猜测，返回 null。
- 反查在同一请求中增加 `market`（0 深、1 沪、2 北）和六位 `code`，
  同码跨市分别判断。只有该范围确实覆盖时才返回 `MEMBER` 或 `NON_MEMBER`。
  `UNCOVERED` 是身份已找到、未能核定成分；`AMBIGUOUS`、`UNVERIFIED`、
  `NO_MATCH` 分别表示重名、缺证或未知。以上四种均不等于非成员，分母为 null。
  可用同条件查 `/identity` 核对候选。`unmapped` 列出未绑定的文件标题，
  即使字面相似也不做其他板块归属推断。
- `classification_date`、`received_at` 标识观测，`available_at` 是固定原件可见下界，
  不是业务调入时间。对比两次可见观测的市场代码对，差集只说明观测间变化；
  无变化也不能证明中间始终未变。不推断实际生效区间、权重或完整历史。
