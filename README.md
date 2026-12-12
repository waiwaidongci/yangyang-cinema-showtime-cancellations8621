# 影院跨午夜场次增量检索

影城改签撤销的场次放映时间段进入在线服务，由 `find-screening` 生成跨营业日可到场的有效放映计划。业务逻辑、权限和退化条件详见 [领域说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
make demo
python3 -m service actions
python3 -m service --db state/service.sqlite3 seed --input fixtures/seed.json
python3 -m service --db state/service.sqlite3 serve
```

运行环境为 Python 3.11.2。已有 pytest 的环境可运行 `pytest -q`。`make demo` 在临时库逐步执行
入库、隔离、发布、业务查询、排除、撤销、回滚和恢复，并逐步校验 JSON 结果。需要保留演示记录时，
对新的数据库路径执行 `python3 -m service --db state/demo.sqlite3 demo`。导入 `seed` 可以安全重试，
它按种子名和内容摘要定位首次导入。运行中的状态更新使用 `stage-rows`、`publish` 等命令。

业务子命令使用 `--json` 接收短 JSON，或用 `--input` 接收文件和标准输入。查询参数见
[业务演示与请求样例](#业务演示)，状态和回执由 CLI 与 HTTP 共同读取。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec -T api python3 -m service demo --ephemeral
docker compose exec -T api python3 -m service seed --input fixtures/seed.json
curl -fsS http://127.0.0.1:20503/health
docker compose down
```

默认映射端口 20503，用 `API_PORT` 覆盖。Compose 命名卷保存 WAL 数据库，可由同一容器内的 CLI 访问。
[接口和运维说明](docs/API.md)提供连接配置、备份方式及故障恢复步骤。

## 目录结构

```text
service/                    Python 服务包与运行入口
  cli.py                    结构化 CLI、JSON 参数和退出码
  http_api.py               ThreadingHTTPServer 接口、JSON 与错误响应
  application.py            SQLite 事务编排、回执去重与动作审计
  storage.py                SQLite WAL、建表事务与连接管理
  policy.py                 影院跨午夜场次增量检索的领域校验和决策算法
  charter.py                夜场包车配法枚举、最差/平均接待率与够车晚数
  domain/                   持久化业务模块
    intake.py               记录入库、草稿及拒绝隔离
    releases.py             内容发布、撤销和单调回滚
    gates.py                即时排除、解除及事件游标
    decisions.py            查询决定与代际约束回执
    observations.py         可用性统计、查询跟踪和跨代际核对
    preview.py              草稿试发布、查询影响对照与发布准入
    charter.py              包车试算、正签、认单、换包、发车与结单
    workflow.py             业务动作编排与接口注册
  maintenance.py            运维子命令与在线快照
  scenario.py               演示动作编排和结果核对
fixtures/                   原始业务输入、可重试种子和完整操作剧本
examples/                   可直接照用的 HTTP 请求样例
docs/                       接口说明、操作流程和恢复步骤
tests/                      领域规则、发布状态、接口与持久化用例
DOMAIN.md                   领域规则、数据结构与失败和退化场景
Dockerfile                  官方 Python 3.11.2 slim 运行镜像
compose.yaml                单 HTTP 服务、健康检查、持久卷
pyproject.toml              Python 补丁版本及测试发现配置
requirements.txt            标准库运行环境的零依赖清单
Makefile                    本地运行、演示与测试快捷命令
```

## 业务演示

`make demo` 使用独立临时库。空库中的首次正常决定采用第 1 代数据。排除 `orb-7a` 后立即
进入退化状态。第 2 代撤销该项，回滚到第 1 代的内容产生第 3 代，期间排除持续生效。完成复核
解除排除后，业务决定恢复到初始结果。`stage-rows` 返回接收失败的行位置，`inspect-draft` 可另查隔离摘要。
最后再次拟撤销同一记录，调用 `trial-release` 核对影响。零变动预算阻止本次提交，线上版本仍为第 3 代。

| 步骤 | 命令 | 核验字段或结果 |
| --- | --- | --- |
| 1 | `stage-rows` | `base_generation` |
| 2 | `inspect-draft` | 已提交 |
| 3 | `publish` | `generation`, `item_count` |
| 4 | `find-screening` | `generation`, `gate_epoch`, `decision` |
| 5 | `exclude` | `epoch`, `excluded` |
| 6 | `find-screening` | `generation`, `gate_epoch`, `decision` |
| 7 | `find-screening` | HTTP 409 |
| 8 | `stage-rows` | `base_generation` |
| 9 | `publish` | `generation`, `item_count` |
| 10 | `rollback` | `generation`, `source_generation` |
| 11 | `find-screening` | `generation`, `gate_epoch`, `decision` |
| 12 | `restore` | `epoch`, `excluded` |
| 13 | `find-screening` | `generation`, `gate_epoch`, `decision` |
| 14 | `coverage` | `current_generation`, `current_gate_epoch` |
| 15 | `stage-rows` | `base_generation` |
| 16 | `trial-release` | `impacts`, `permitted`, `losses` |
| 17 | `publish` | HTTP 409 |
| 18 | `review-impact` | `committed`, `permitted` |

在新库导入 `fixtures/seed.json` 后，可用下列 JSON 对象调用 `find-screening`。

```json
{
  "query": {
    "title": "river",
    "as_of": "2026-11-07T23:30+08:00",
    "leave_by": "2026-11-08T02:00+08:00",
    "travel": {
      "orb": 15,
      "bay": 20
    },
    "party": 3,
    "formats": [
      "2D"
    ]
  }
}
```

同一业务输入可以通过 `--input` 读入，或 POST 到 `/v1/actions/find-screening`。[HTTP 示例](examples/actions.http)
按完整操作顺序给出请求。需要验证环境中已返回的回执时，调用 `review-receipt` 并传入回执编号及原始查询。

## 夜场包车改签

服务台把两站路单、共同观影条件和最多四场可包场次交给 `charter-trial`，试指定 `allocation` 或按 `budget` 枚举分法，读回最低与最高接待率、最低与最高够发大车晚数及等可能配法下的平均接待率。`charter-sign` 在存在同时满足两项保底的分法时签单并写明分法与理由。`charter-options` 在认单、排片变动或临时排除后报出仍可兑现承诺的包法；`charter-plan` 在当晚报号前定下发车分法；`charter-dispatch` 凭单号发车并返回各队去向，`charter-read` 回读签单与发车记录。语义与退化条件见 [领域说明](DOMAIN.md)。
