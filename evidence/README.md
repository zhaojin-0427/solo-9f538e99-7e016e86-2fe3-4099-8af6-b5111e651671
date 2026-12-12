# 验收证据

本目录用于存放 `scripts/run_checks.sh` 与 `scripts/replay_drill.py` 的产物。
由于本机没有可用的 Docker 守护进程，Compose 启动路径只能做配置审阅，实际运行验证使用
`python3 app/api.py`（与镜像内 `CMD` 完全一致），因此证据中的 PID / 端口为本地进程。

## 复现命令

```bash
scripts/run_checks.sh                 # 输出到 $SOLO_CHECK_OUTPUT_DIR 或 mktemp 目录
# 或对已启动的演练台：
python3 scripts/replay_drill.py --base http://127.0.0.1:8080 --out ./evidence
```

## 关键断言与来源

| 断言 | 证据文件 | 结果 |
| --- | --- | --- |
| 旧调度在第 3 格互堵，诊断给出单号/车号/位置 | `replay-evidence.json.deadlock`、`replay.log` | 通过 |
| 只读诊断不改状态 | `engine-tests.log`（test_diagnostics_read_only）、`replay.log` | 通过 |
| 热修 PID 不变、车位不重置 | `replay-evidence.json.hotfix` | 通过 |
| 修复后新一轮 ≤12 拍到齐 | `replay-evidence.json.fixed_rounds` | 通过 |
| 扣住一车出站回报，另一车到第 3 格 | `replay-evidence.json.held` | 通过 |
| 放行后原单各送达一次、重复放行幂等 | `replay-evidence.json.release` / `.delivery` | 通过 |
| 回退下一轮生效并重现互堵 | `replay-evidence.json.rollback` | 通过 |
| 热修/回退期间并发下单全部成功、PID 恒定 | `replay-evidence.json.concurrent_orders`、`http-e2e.log` | 通过 |
| 单车全程 6 拍 | `replay-evidence.json.calibration` | 通过 |

## Compose

`docker-compose.yml` / `Dockerfile` 结构审阅通过：单服务、映射 8080、`TICK_MS` 可调、
容器内健康检查打 `/api/health`。镜像只 COPY `app/`，基础镜像 `python:3.11-slim`，无额外依赖。
