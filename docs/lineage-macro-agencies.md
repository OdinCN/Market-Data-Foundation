# BLS 和 BEA 连续业务记录溯源

通过共享入口按业务键、截止时刻和可选修订查询。月度数据沿用时间序列读口，GDP 使用季度读口。

| CLI 子命令 | 底表 schema | 业务键 | 留存字节 |
| --- | --- | --- | --- |
| `bls-ppi` | `mdf_ppi_timeseries_dev_r1` | series_id + 月首 DATE | BLS 原始响应 |
| `bls-employment` | `mdf_employment_timeseries_dev_r1` | series_id + 月首 DATE | BLS 原始响应；CES/CPS 同库、单位分开 |
| `bls-jolts` | `mdf_jolts_timeseries_dev_r1` | series_id + 月首 DATE | BLS 原始响应；数量与官方 Rate 分开 |
| `bea-pce` | `mdf_pce_timeseries_dev_r1` | SeriesCode + 月首 DATE | T20804 / T20807 去凭据 Results 投影 |
| `bea-consumption-income` | `mdf_consumption_timeseries_dev_r1` | SeriesCode + 月首 DATE | T20600 / T20806 去凭据 Results 投影 |
| `bea-gdp` | `mdf_gdp_timeseries_dev_r1` | SeriesCode + 季首 DATE | 各 NIPA 表独立批次的去凭据 Results 投影 |

每族从 `revisions` 联结 `batches`，按 inclusive `available_at <= as_of` 选最高本地
revision。默认选择保留现有读口的未确认修订屏障：截止前观察到的更高、available_at
为空的修订阻止回退旧值。`--revision` 只固定已可用的主记录；比较操作数分别按同一
截止选版，不按主记录的修订号固定。withdrawn 行及原撤回 manifest 原样追踪。
`revision=1` 是首次本地捕获，不表示官方首发；available_at 沿用原行首次确认时间。

输出沿用 `evidence_report` 的主键、revision、batch_id、available_at 和 originals 合同。
另附 value、单位、batch 观测及尝试次数、calculations 和 operands。原生 NUMERIC
按十进制字符串输出；差值不额外舍入，ratio 四位、percent 两位，复用在服 Decimal
函数及 ROUND_HALF_UP。PCE 官方 bea_pct_1m 与水平派生值分开；GDP 官方年化增长和
贡献不从水平重建，私人最终需求沿用原生系列；JOLTS 官方 Rate 不从数量重建。

`originals` 汇总主记录和实际比较操作数引用的原件。BLS 的 selector 为原生系列、年、
Mxx；撤回为 `/evidence_url`。BEA 的 `retained_materials` 给出真实 Garage 定位、摘要和
投影内容器、表、行、系列、TimePeriod、DataValue；多表按实际容器分别定位。
BEA **没有完整原始 HTTP 字节**，故 originals 中明确保留空定位的
`metadata_status=no_original_metadata` 项，核验为 metadata_missing；投影不会充作原件。

六族业务表均未记录独立 received_at、publication_id 或生产任务号外键。输出前两者及
job_id 为 null，报告 `received_at_not_recorded` / `job_batch_link_not_recorded`。
batch_id 直接取实际来源批次。任务范围、开始/结束时间、numeric_batch_ids 或重复
任务回读的旧行均不足以证明该任务首次产出本行，适配器不按这些信息猜造关联。
日历、发布材料的相关参考期也不证明连续数值属于某次官方发布。

## 查询示例

设置带时区的 `AS_OF`，再选择实际的参考期。

```bash
uv run --locked python -m scripts.mdf_record_lineage --as-of "$AS_OF" --verify-originals bls-ppi WPSFD4 "$MONTH"
uv run --locked python -m scripts.mdf_record_lineage --as-of "$AS_OF" --verify-originals bea-gdp A191RX "$QUARTER" --revision 1
```

对 BEA 留存投影，查看 `retained_materials` 每项的角色、摘要、核验字节数和业务选择器。完整响应缺失时退出码为 3，已发布值和已核验投影均保留。BLS 对应提供方完整原响应按 `originals` 逐项核验。通用参数和退出码见[记录溯源](record-lineage.md)。
