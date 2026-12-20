# 盘后研究截面：一次取数，按父版追加

只读 Python 入口：`market_data_foundation.historical.after_close`。数据来自 MDF 现有股票日线、历史名册、交易日历、已绑定的停复牌证据和本地指数投影。不访问行情商，不写 PostgreSQL，不启动服务。只返回未复权收盘端点；不返回真实周线发布或收益率结论。

## 最短用例

使用已有只读 DSN 或显式私有 socket。例中 `MDF_READ_DSN` 由调用方提供；不存在默认生产连接。示意的知识截止晚于两个研究日，是固定版本的事后研究，不代表当日已经收到这些记录。

```python
import os
from datetime import date, datetime
import psycopg
from market_data_foundation.historical.after_close import full, increment, apply

cutoff = datetime.fromisoformat("2026-12-14T18:00:00+08:00")
with psycopg.connect(os.environ["MDF_READ_DSN"]) as conn:
    first = full(conn, days=[date(2026, 12, 10)], as_of=cutoff)
    delta = increment(conn, first, day=date(2026, 12, 11), as_of=cutoff)
    latest = apply(first, delta)       # first 不变；保留它即可复核旧版
    check = full(conn, days=[date(2026, 12, 10), date(2026, 12, 11)], as_of=cutoff)
assert latest["id"] == check["id"]
links = latest["meta"]["anchors"]["2026-12-11"]
today = latest["segments"][links["current"]]
stock = today["rows"].get("0:002436")
benchmark = today["header"]["benchmark"]
```

默认指数绑定与 MDF 既有命令一致（`mdf_index.versions` 指向的物理投影）。显式绑定可给 `full(..., index_schema="已安装的投影名")`，追加时沿用。不要把原始固定文件当成独立实时发布。调用方可用闲置连接，或自行开启的只读 REPEATABLE READ / SERIALIZABLE 事务；读写或弱隔离的既有事务会被拒绝。查询不读取正式凭据。

## 怎样读交付

- `meta.days` 是研究日，`market_data_through` 是行情日期上界，`as_of` 是同一次选版的知识截止。北京时间 15:00 是收盘价端点可以查询的门槛，**不是发布时间**。无合格原件即使过了 15:00 也不填价格；盘中记录不当收盘，盘后观察也不是保证永不订正的官方终版。
- `meta.anchors[研究日]` 给出 `current`、`previous`（上个交易日）、`previous_week`（上个交易周末端）。按既有 A 股日历安排选日，逐天回溯，不按价格存在与否选日；遇日历缺口则置空并指明阻断日。最多回看 35 个自然日。共用日历安排不替代各市场证据：联合计算用同一项中的 `markets["0"/"1"/"2"].previous / previous_week`。逐日核对实际跨过的日期；某市中间有冲突或无证，只将该市场该前置端点置空，列日期和原因。每个所查日的选择见 `calendar_evidence`。重复端点只留一份。
- `segments[ISO日].header.qualification` 原样携带逐日名册选择、三市分母、两方向差集和未证原因。每个市场看自己的 `calendar_open`、`roster_enumerated`、`denominator_verified` 及 `denominator`；`None` 不是零。不拿观察并集当分母，也不拿后来的名册无依据回填。
- `segments[日].rows["0:002436"]` 以市场和六位代码为键（0 深、1 沪、2 北）。`eligible`、`expected` 是三态；`observed` 只表示保有价格行，不证明资格。`close` 是可用于研究的未复权整数原价，单位 0.001 元；`raw_close` 保留观察原值。停牌、占位、未到及资格未证均与真实零值不同。`state/reason`、逐键上市期证据和 `price_publication.{source,batch_id,received_at,available_at}` 解释选中的原料与限制。仅同市场、同证券、同一有证上市期的端点可配对，不能跨重新上市。
- `segments[日].header.benchmark` 固定普通行情路线 `index:0:399006`（创业板指）。只取已有目录准入的唯一官方身份，或既有留存的已验证身份；不以同码股票或扩展市场代替。合格 `close` 是**十进制点数字符串**，可直接用 `Decimal`，不是股票厘或整数分点。另列目录/覆盖版、`official_id`、行情发布与来源批次、身份和观察时钟。缺路线、未确认盘后观察、无合格版本则 `close=None`。
- 相对变化可用同一端点的 **100 × [(股票今收 / 股票前收 − 1) − (指数今收 / 指数前收 − 1)]** 得百分点，周内只换前置端点。任一端资格、可比上市期、收盘或基准未证则未知。日周同涨是两个严格大于条件；有一项有证不涨即可排除，其余不证就保留未知。三市有证分母 N 时，下界为同涨数/N，上界为（同涨数+未知数）/N。分母不全只列观察和限制。

## 增量与失败

`increment` 校验完整父包，只允许补同一末日或追加紧邻的下一有证交易日，截止不可倒退。父、目标、字段及操作有内容摘要；错父、缺段、损坏、跳日均拒绝。新包有独立业务 ID；读事务回执不混入业务 ID。序列化为 JSON 再传输仍可验证。摘要用于可信通路的完整性与版本匹配，不是签名。

差量含完整小包头，业务分段仅传变化：新键/订正/资格变化 `upsert`，键不再交付 `remove`，变化的覆盖或基准在 `header`。**删除交付键本身不是证券退市或资格撤销的证据**。仍在册的缺价/撤销应保留原键和缺因。先让 `apply` 校验，再一次性采用返回的新对象；它不修改传入的父对象。中断或失败保留原包；丢回执可用同一个完整差量重放，已采用该差量重放不再生效。不自动持久化文件/建库；需要留存时保管原包及差量，不要就地覆盖父版。

当截止、停复牌绑定及数据库快照证明均相同时，直接复用旧端点。换截止、换源快照或无法证实相同，不假定旧价格、名册、日历或指数发布不变。按旧研究日**直接依赖且新选择仍需要的那些具体日期**重验，加读新增端点，不拉不相关历史；如果日历订正改变前置日，则收回不再需要的段。实际复用/重验日列在 `read_window.reused/rechecked`，数据改动只传差异。这是不能精确定位上游改动时的有界重取，不是“只读了新增证券”或读量性能承诺。无跨请求优化的读取权限也不放宽可见性。
