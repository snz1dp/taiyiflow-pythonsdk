# 性能基准（离线）

本目录是计划 15.4 的离线性能基准。所有脚本只依赖核心包与标准库，使用本地假流与
假 REST（httpx MockTransport）驱动，不访问真实网络、不使用真实凭证，文件状态全部
落在临时目录。结果只做趋势参考，**不作为发布门禁**。

## 运行

```bash
make bench          # 依次运行四个基准
# 或单独运行（可自定义规模）：
python benchmarks/bench_event_throughput.py --events 5000 --rate 1000
python benchmarks/bench_tool_dispatch.py --calls 100 --rounds 5
python benchmarks/bench_session_concurrency.py --scales 50,100,200
python benchmarks/bench_outbox.py --entries 10000
```

## 基准与口径

| 脚本 | 场景 | 指标 |
|------|------|------|
| `bench_event_throughput.py` | 假流按 1000 事件/秒节流，经真实会话管线（有界队列、看门狗、Hook）消费 | 生产者 yield → 消费者收到的端到端延迟分布（p50/p95/p99/max）、实际吞吐 |
| `bench_tool_dispatch.py` | 100 个并发工具调用走 Permission → before → takeover → 插件 → after 全链 | 单调用调度延迟分布、批次墙钟 |
| `bench_session_concurrency.py` | 50/100/200 会话并行，各消费 20 条消息 + close | 墙钟、进程 CPU 时间、tracemalloc 峰值内存 |
| `bench_outbox.py` | 10000 条工具结果写入 FileReportOutbox（每次 put 含 fsync）、重启加载、经 ToolResultReporter 补传到假 REST | 写入/加载/补传吞吐、单条 put 延迟分布 |

注意事项：

- `bench_outbox.py` 将默认容量上限（1000 条）显式调高到基准规模，输出中如实标注；
  这不代表生产默认值改变。
- 会话并发基准关闭内置工具注册（`enable_builtin_tools=False`），内存数字含基准
  脚手架本身，只用于同机同版本的纵向对比。
- 事件吞吐的 `bench_born` 时间戳是基准注入的测量字段，不属于线上协议。

历史结果与环境标注见 [RESULTS.md](RESULTS.md)。