# GameCS 企业级补强与验证记录

基线：`100fdf701f3009d8fe5f9925b612bbcef6c0b2ff`。本轮在独立 `enterprise-upgrade` 工作树实施，原 `main` 克隆、用户 Windows 项目和远端 GitHub 分支均未修改。

## 已落实的代码

- **兼容式深分页**：保留旧 `/api/v1/tickets` offset 行为，新增 `/api/v1/tickets/cursor`；游标绑定 `created_at + id`，行值比较配合 `limit+1`，避免同时间戳记录漏读/重读，不执行总数查询。
- **数据库迁移**：新增 `(created_at,id)` 与 `(status,created_at,id)` 联合索引；Alembic 修订 `e7a91c2f4b6d` 支持升级和回滚。
- **限流**：固定窗口替换为本地/Redis 令牌桶；Redis Lua 使用服务端时间、原子 refill/consume 和过期清理；429 返回真实 `Retry-After`，Redis 故障保持原有 503 策略。
- **缓存**：分类读取接入本地/Redis JSON TTL 缓存，支持命名空间失效、管理员显式失效、命中/异常计数；缓存故障回退数据库。
- **可观测性**：请求日志聚合进程级请求数、错误数、平均/最大耗时和慢请求；不记录凭据、请求体或 query string。管理员运维接口汇总请求、缓存和数据库任务状态。
- **混合检索与模型配置**：本地与 Redis 路径统一向量候选 + BM25 融合，增加词项覆盖约束、跨游戏名称拦截；Redis 路径通过当前 MySQL 记录复核游戏归属、启用状态和内容 hash。关闭混合模式保留旧向量距离阈值行为。向量维度由 `EMBEDDING_DIMENSIONS` 配置，默认仍为原模型的 1024；本地中文 ONNX 实验显式使用 512。
- **认证连接边界**：认证查询结束后立即提交只读事务并释放连接，`expire_on_commit=False` 保留已加载用户属性；业务处理需要数据库时由同一 Session 开启新事务，避免大量请求在同步路由队列中持有连接。

## 回归与迁移

当前全量后端测试：**41 passed，8 skipped**（JUnit：`docs/reports/gamecs-full-after-auth-fix.xml`）。上一轮为 40 passed、8 skipped，本轮新增认证事务释放回归；正确基线为 30 passed、8 skipped。比较均从项目根目录以 `PYTHONPATH=backend` 运行，排除了错误目录造成的 `scripts` 收集问题。

隔离 SQLite 数据库实际执行 `upgrade head → downgrade -1 → upgrade head`：回滚到 `d4a12ef75b20` 时两张新联合索引移除，再升级至 `e7a91c2f4b6d` 后两张索引存在。逐步骤记录见 `docs/reports/gamecs-migration-validation.json`。这不是 MySQL 生产数据迁移演练。

## 15 万工单深分页实测

环境：Python 3.12.11、Linux、SQLite、单进程、150,000 张合成工单和 4,200 条知识；`offset=120000`、每页 50、重复 30 次。耗时包含 SQLAlchemy 行映射，不含网络、认证和总数查询。

| 方式 | P50 | P95 | P99 |
|---|---:|---:|---:|
| offset | 16.209 ms | 19.306 ms | 20.110 ms |
| cursor | 7.348 ms | 8.344 ms | 9.388 ms |

完整环境和逐次结果见 `benchmarks/results/pagination-sqlite-150k.json`。这些数值仅适用于该后端、数据分布和机器，不是 MySQL、生产流量或 500 并发结果。

复现：

```bash
cd backend
python benchmarks/pagination_benchmark.py --output benchmarks/results/pagination-sqlite-150k.json
```

脚本默认只接受 SQLite 或本机 `gamecs_benchmark_*` 数据库；发现非 `BM-` 工单会拒绝写入。基准数据库不要提交。

## 50 条检索功能回归

30 条正向问答 + 20 条负向/跨游戏/失效/注入问题，使用隔离内存 SQLite 和确定性词法哈希嵌入，无网络、无付费模型。

- hybrid：正向来源召回 **30/30**；负向空来源 **20/20**；精确来源集合 **48/50**；运行错误 **0**。
- 两条正向案例仍返回额外来源，不能写成精确集合 100%。
- vector-only 在该非语义哈希嵌入下正向来源召回为 0/30；这是功能对照特性，**不能**写成真实模型从 0% 提升到 100%。
- 本实验没有独立标注、真实用户、回答忠实度或幻觉率评价，不能推导生产 RAG 质量提升。

复现：

```bash
cd backend
python evaluation/offline_regression.py --output evaluation/results/retrieval-50.json
```

## 500 抢单、200 重复回复与 1,000 次缓存实测

报告：`docs/reports/gamecs-api-reliability-500-200-1000.json`。环境为 Linux、Python 3.12、独立临时 SQLite/WAL、单进程 Uvicorn、真实 HTTP 客户端，连接池 40、溢出 0、连接/锁等待 30 秒；不是 MySQL、多实例或生产容量认证。

- **并发领取**：500 个请求同时竞争同一工单，结果为 **1 × HTTP 200 + 499 × HTTP 409**，最终仅 1 名处理人、1 条状态事件、1 条审计事件；P50/P95/P99 为 2411.732/5971.469/6057.744 ms。该结果验证竞争下的不变量，不把排队延迟包装成高 QPS。
- **回复幂等**：200 个相同 `request_id` 请求同时发送，全部返回 HTTP 201，但仅返回 **1 个消息 ID** 且数据库只有 **1 行消息**；P50/P95/P99 为 335.741/574.878/626.527 ms。
- **热点名录缓存**：同一键连续 1,000 次读取，无缓存执行 1,000 次名录 SQL；本地 TTL 缓存执行 1 次，命中 999、未命中 1、错误 0，SQL 数下降 **99.9%**。P95 从 3.163 ms 降至 2.794 ms，主要收益是查询数而非承诺生产延迟同比例下降。

首次运行在连接池 40 时发生 QueuePool 超时，失败报告保留为 `docs/reports/gamecs-api-reliability-pool40-timeout.json`；扩到 160 仍失败，因此没有采用“放大连接池”作为修复。最终改动在认证只读查询后结束事务，避免连接在同步路由排队期间被持有，再以池 40 重跑通过上述全部检查。

```bash
cd backend
python benchmarks/api_reliability_benchmark.py --concurrency 500 --duplicate-messages 200 --cache-requests 1000 --output benchmarks/results/api-reliability.json
```

## 本地中文 ONNX 检索 A/B

报告：`docs/reports/gamecs-local-semantic-retrieval.json`。使用 FastEmbed 0.9.1 和 ONNX Runtime CPU 实际运行 `BAAI/bge-small-zh-v1.5`，512 维、归一化向量，快照 `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`；未调用付费 Embedding API。数据仍是同一套 30 条正向 + 20 条负向作者标注合成案例，向量与混合模式使用相同模型和过滤条件。

| 指标 | 向量模式 | 向量 + BM25 混合 |
|---|---:|---:|
| 正向来源召回@5 | 29/30（96.7%） | 30/30（100%） |
| 负向空来源 | 20/20 | 20/20 |
| 精确来源集合 | 49/50 | 48/50 |
| 运行错误 | 0 | 0 |

混合模式补回 `p12` 的目标来源，但也带入额外来源，并在 `p01` 增加额外来源，因此不能把召回提升同时写成精确性提升。50 例结果不代表生产 Recall、独立标注质量、回答忠实度或幻觉率。

```bash
cd backend
python -m pip install fastembed==0.9.1
python evaluation/local_semantic_benchmark.py --output evaluation/results/local-semantic-retrieval.json
```

首次运行需要下载模型；默认缓存为用户目录下的 `.cache/fastembed`，可用 `--cache-dir` 或 `FASTEMBED_CACHE_PATH` 修改。生产配置默认仍是 1024 维，本实验显式使用 512 维，向量索引维度必须与所选模型一致。

## 尚未验证 / 不得写入简历的结论

真实 MySQL 与 Redis 服务集成、Redis Lua 服务端实测、多实例生产并发、生产缓存命中率、数据库 QPS、异步任务成功率、真实聊天模型回答质量仍未运行或未知。500 抢单和 200 重复回复仅是上述隔离 SQLite/单进程场景；本地 ONNX 检索只覆盖 50 条合成案例。

建议上线前依次在预发布环境完成：真实服务迁移与回滚、Redis 故障/恢复、多实例容量测试、慢查询和缓存指标观测、备份恢复及独立标注的 RAG 质量评测。
