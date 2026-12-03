# Claims、M3 和金融条件的记录溯源

共享入口按来源和指标读取原业务表，固定版本时传入 `--revision`。

| 子命令 / 资产 | 原业务键 | 复用持久表与读口 |
| --- | --- | --- |
| `claims-weekly` / `mdf.macro.dol.claims` | `series_id, week_ending`（周六） | `mdf_claims_timeseries_dev_r1.{revisions,batches}`；`ClaimsTimeSeriesService.query_range` |
| `m3-capital-goods` / `mdf.macro.census.durable-capital-goods` | `dataset, series_id, month`；`advm3` 与 `m3` 独立 | `mdf_m3_capital_goods_dev_r1.{revisions,batches}`；`M3TimeSeriesService.query_range` |
| `financial-daily` / `mdf.macro.financial-conditions.daily` | `series_id, observation_date` | `mdf_financial_conditions_daily_dev_r1.{revisions,batches}`；`FinancialDailyService.query` |

默认选截止内最高已确认修订，`available_at` 保留该行原首次可用时间；重复采集不会把旧行改挂最新批次。`--revision` 固定已在截止内可用的修订，作为审计入口，不受较新 pending 行阻断。默认读取严格保留族间差异：Claims 阻断更高未确认修订，M3 仅在截止内最高观测修订未确认时阻断，金融条件按现有 `project` 对该键任意 pending 返回无可消费行。所有相关子查询包含完整业务键，M3 不跨阶段。

`publication_id`、`job_id` 没有关系表证明时为 null；批次使用原 `batch_id`。M3 的 `collection_id` 仅从已存请求元数据读取，不提升为作业号。任务开始、结束、readback digest 不作原件或实收时间。三个现有连续表均无独立 `received_at` 列，输出保持 null；原观测时间、M3 捕获区间及封装中的取得时间保留原精度。

## 原件和派生

- Claims：定位原 FRED 响应，选择器指向 `observations` 中的参考周；请求里的系列身份与日期级 realtime 字段保留。它不是 DOL 首次官方发布或 ALFRED vintage 的证明。
- M3：先核验实际存储的 `mdf.m3.capture-batch.r1` 封装，再提取其中 SHA 匹配的 `raw_base64`，用原 `M3Batch.from_raw` 校验并核验提供方字节。两种摘要各自列出，绝不为内嵌响应编造独立对象地址。原 `/rows/N/cell_value` 是解析器命名行定位，不冒称原数组 JSON Pointer。阶段、分类、类型、slot、参考月随选择器保留。
- 金融条件：按已存 `batches.origin` 区分 FRED、纽约联储、财政部、Board 政策生效投影、固定信用归档及 MDF 派生；不以当前系列绑定覆盖历史来源。原响应和元数据各用自己的定位/摘要。政策来源、归档、派生清单与提供方原始观测分别标识。
- 财政部 `T10YIE`：派生清单不是收到的 FRED 值。按已存 `provider_extra.inputs` 的同日、修订、批次、数值、来源和可用时间逐腿回查 `DGS10`、`DFII10`；使用原派生 cutoff，后来的新腿不替换原操作数。核对 `DGS10 - DFII10`，两腿原件进入顶层核验集合。存量 `origin=fred` 的 T10YIE 仍按 FRED 原观测处理。
- 可选 `--metric` 沿用产品字段：Claims 的 `weekly_change`、`weekly_change_ratio`、`local_four_week_average`（仅周水平系列），M3 的 `mom_percent`，两项信用系列的 `basis_points`。操作数逐项包含原键、修订、批次、时间与原件；Claims 复用原计算函数及精度，M3 沿用六位小数 half-even，信用换算复用 `credit_bp`。缺基期、零分母和提供方缺值保持原原因。

`originals_state` 区分完整元数据、部分元数据、无元数据及操作数证据不全。缺少必须原件时附带空定位的缺失项，`evidence_report(..., verify=True)` 返回 `metadata_missing`，不能因另一份元数据或封装通过就成功。不核验时仅提供定位；核验回调只允许三个现有 Garage 前缀的 GET，并缓存同一对象，无 PUT 或来源回退。

## 查询示例

```bash
uv run --locked python -m scripts.mdf_record_lineage --as-of "$AS_OF" --verify-originals claims-weekly ICSA "$WEEK_ENDING"
uv run --locked python -m scripts.mdf_record_lineage --as-of "$AS_OF" --verify-originals m3-capital-goods advm3 durable_goods_new_orders "$MONTH"
uv run --locked python -m scripts.mdf_record_lineage --as-of "$AS_OF" --verify-originals financial-daily T10YIE "$DAY"
```

M3 会验证外层封装和按摘要选中的内嵌响应。Claims 直接核验 FRED 响应，金融条件按原批次来源核验观测、政策生效投影或派生材料。关于 Web 查询对应的业务键和退出码，见[记录溯源](record-lineage.md)。
