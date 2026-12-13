# 指数日 K 投影提交追踪

`tdx_index_projection_change.bind(connection, schema, enabled=True)` 只在明确授权的投影库装配。它锁住既有 release、ingest、bar、empty 表并同事务安装增量触发器，不回填旧发布的时钟，不启用默认周读。

- 实际 `Store.publish` 插入的日线 release 与事件同事务提交。coverage 和 read-through 使用各自路线标记，不冒充 canonical 日 K。
- `index_kline_ingest` 的每个原 publication_id 独立留证，包括零 release 的撤销和恢复。同号幂等依靠既有 ingest 主键和 Store 原检查，不制造第二次事件。
- `snapshot` 按 `max(declared_at, actual_commit_at)` 选事件。未提交和截止之后的提交不可见；提交元数据未知时拒绝生成令牌。`seal` 在提交后独立封存物理时钟。
- 日线 bar/empty 必须随同事务的新 release 写入，向旧 release 追加行会被拒绝。已有历史行的改写、删除及截表被拒绝。原生周线新发布保留原路径。

这是一份增量投影令牌，固定返回 `complete=false`。正式日线来源、历史 baseline、目录/coverage/read-through 准入、canonical 与 projection 的一致 watermark、实际 reconcile 链及周表受保护发布都通过隔离实际 COMMIT 验收后，才可装配相应默认读。单独安装触发器或通过合成数据的 PG 事务测试均不足以开启。

隔离事务测试 `test_tdx_index_projection_change_postgres.py` 明确使用合成数据，并通过显式 `MDF_INDEX_STORE_SOURCE` 加载被测现役 Store 原文件。运行器应记录该文件哈希、最终公共候选树、PG18 版本及前后源文件清单；它不能替代真实上游来源验收。
