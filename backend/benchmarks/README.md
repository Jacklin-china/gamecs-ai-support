# 可复现性能基准

## 深分页（默认 15 万工单、4200 条知识）

在 `backend` 目录执行：

```bash
python benchmarks/pagination_benchmark.py \
  --database-url sqlite:///benchmarks/pagination-benchmark.db \
  --tickets 150000 --knowledge 4200 --offset 120000 \
  --page-size 50 --repeats 30 \
  --output benchmarks/pagination-report.json
```

脚本只接受 SQLite 文件或本机 `gamecs_benchmark_*` 数据库；发现非 `BM-` 工单会拒绝写入。它不会清空或修改业务数据库。重复执行会复用相同规模的基准数据，其他规模请使用新文件。

报告包含数据库后端、Python/操作系统、索引、数据量、P50/P95/P99、原始参数和边界。SQLite 结果不能写成 MySQL 结果，也不代表 500 并发。

## API 负载（仅在隔离环境）

```bash
python -m pip install -r benchmarks/requirements.txt
export GAMECS_BENCHMARK_USERNAME=benchmark-only-user
export GAMECS_BENCHMARK_PASSWORD=benchmark-only-password
locust -f benchmarks/locustfile.py --host http://127.0.0.1:8000 \
  --users 500 --spawn-rate 25 --run-time 10m --headless \
  --csv benchmarks/api-load
```

500 为用户指定的负载档位，不是预置结论。必须保存 Locust 的 RPS、P95/P99、失败率和环境信息；不得把功能回归测试称为 500 并发压测。负载测试账号与数据库必须专用，禁止对生产环境执行。
