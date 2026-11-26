# 设备告警分派演练（双查询执行器 · 独立进程 + 数据卷恢复）

模拟两台查询执行器 **M1 / M2** 上告警与台账分散存储时的接单、装载位置优化、
容量预留、跨机实读计费、告警→责任班组关联，以及网页进程退出后的原数据卷恢复。

生产/演练形态为三个独立进程：

| 进程 | 模块 | 职责 | 数据 |
| --- | --- | --- | --- |
| `web` | `app.server` | 网页 + JSON API、接单判定、预留、编排、状态持久化/重启恢复 | `WEB_DATA_DIR/web-state.json`（数据卷 `web-data`） |
| `m1` | `app.machine_server --machine M1` | M1 本机录入数据、本单批次装载、关联计算、实读计数与结果持久化 | `/data/M1-state.json`（独立数据卷 `m1-data`） |
| `m2` | `app.machine_server --machine M2` | 同上（M2） | `/data/M2-state.json`（独立数据卷 `m2-data`） |

## 业务规则

- **开场设置**：为每台执行器设置「可同时加载的台账行数上限」，无活动工单时可调整。
- **录单**：每单分别录入两台的
  - 告警：每行 `告警号,设备号`（本单告警号全单互异）
  - 台账：每行 `设备号,班组`（台账设备号全单互异）
  - 本单跨机行数额度；全单最多涉及 12 个设备。
- **装载位置（修复核心）**：每条录入的台账行**至少装到一台**机器；每台每单只装
  **一批**。一行可以装在来源机、另一台，或两台都装。接单时枚举全部合法装载安排，
  **只要存在同时满足跨机额度与两台剩余容量的安排就接单**，并选择**跨机实读最少**
  的方案；接单瞬间**按装载位置立即预留**各台容量。
- **题设复现场景**：M1 容量 0、M2 容量 1；M2 录同一设备 D07 的两条告警 A001/A002；
  M1 录 `D07,甲班`；额度 1。最优安排：把 D07 台账从 M1 **跨机装载**一次到 M2
  （计 1 行），两条告警都在 M2 关联并**复用已装台账**，不再重复读 → 正常接单、
  两条告警都关联到甲班。旧实现要求 M1 必须装载自己的台账且按告警重复计跨机，
  因而误报“额度不足”。
- **三类跨机实读，均向来源机发起真实读取并按行计费**：
  1. **跨机装载**：把来源机台账行装入另一台批次，每行 1 次；
  2. **远查原机台账**：处理机批次内没有该行时，向台账来源机实读，每行/每次 1 次；
  3. **改派告警**：告警不在来源机处理时，向告警来源机实读告警号/设备号/来源，每行 1 次。
  - **本机已装台账可重复使用**：同一设备的多条告警共用批内台账，不重复计费。
- **分派载荷只有** `alarm_id`（告警号）、`device_id`（设备号）、`source`（来源）。
- **暂停**：可勾选台账加载后暂停；暂停时页面显示各台装载行数、各台状态与本单
  **累计跨机实读**（含改派告警/跨机装载/远查台账明细）。暂停期间其他工单可按
  **剩余容量**继续接入。可在暂停中设置某台失败模拟后继续（也允许执行中设置）。
- **网页退出与恢复**：网页进程可在一台执行器已算完、网页尚未登记整单结果时退出
  （页面有「模拟网页进程退出」按钮，或直接结束容器/进程）；M1、M2 是独立进程，
  照常跑完并把各自结果/实读计数落到本机数据卷。用**原数据卷**重启网页后，先恢复
  单号、装载位置、预留、暂停状态与实读数，再接受新单；编排器自动重新接续，
  **直接取回已算完一侧的持久化结果，不重读、不重计**（装载/启动/结果接口均幂等）。
- **失败模拟**：一台先算完、另一台失败时**整单无结果**（结果数组为空、页面不显示
  班组行），但已经实际发生的跨机读取**照计**。
- **释放预留**：成功或失败结束时都释放两台预留容量。
- **结果**：仅在**整单成功**后显示责任班组，每个告警恰好一行；查不到台账时班组留空。

## 目录结构

```
app/
  engine.py          纯领域逻辑：解析、校验、装载位置 DP 优化与最低跨机安排
  machine.py         执行器节点：本机录入持久化、批次装载、实读计数、关联执行
  httpclient.py      进程间 JSON/HTTP 客户端与对端 RPC 传输（urllib，无额外依赖）
  machine_server.py  M1 / M2 独立进程的 Flask 服务（/rpc、/internal、/local）
  store.py           网页侧工单存储、容量预留、编排线程、web-state.json 持久化/恢复
  stateio.py         原子 JSON 读写
  cluster.py         单机一键起三进程（非 Docker 的 e2e 方式）
  server.py          Flask 网页与 JSON API（含 /api/admin/exit 崩溃演练钩子）
  templates/index.html / static/app.js,style.css
tests/               unittest 测试（Flask 缺失时自动跳过 API 测试）
Dockerfile / docker-compose.yml
```

## Docker Compose 启动（推荐）

```bash
docker compose up --build
# 打开 http://localhost:5000
# M1/M2 仅在 compose 网络内暴露 5000（服务名 m1/m2）；可用 docker compose exec/ logs 观察
```

数据卷：`web-data`（网页状态）、`m1-data`、`m2-data`（两台各自的本机录入与执行结果）。
演练“网页退出后恢复”：

```bash
docker kill alarm-dispatch-drill        # 或页面上点「模拟网页进程退出」
# 此时 docker 的 unless-stopped 也会自动拉起 web；也可手动：
docker compose up -d web                # 用原 web-data 卷恢复
```

若希望手动控制重启节奏，可 `docker compose stop web`，在执行器跑完后再
`docker compose start web`。不要加 `-v`，否则会删除原数据卷。

开场容量由环境变量 `DEFAULT_LEDGER_CAP` 控制（默认 20），可在 `docker-compose.yml` 中修改。

## 本地三进程运行（无 Docker）

```bash
pip install -r requirements.txt
python -m app.cluster
# web  http://127.0.0.1:5000
# M1   http://127.0.0.1:5101
# M2   http://127.0.0.1:5102
# 数据落在 ./.local-cluster/{web,m1,m2}，Ctrl-C 结束全部进程
```

也可以分别启动：

```bash
MACHINE_ID=M1 PORT=5101 M1_URL=http://127.0.0.1:5101 M2_URL=http://127.0.0.1:5102 \
  MACHINE_DATA_DIR=/tmp/drill/m1 python -m app.machine_server
MACHINE_ID=M2 PORT=5102 M1_URL=http://127.0.0.1:5101 M2_URL=http://127.0.0.1:5102 \
  MACHINE_DATA_DIR=/tmp/drill/m2 python -m app.machine_server
WEB_DATA_DIR=/tmp/drill/web M1_URL=http://127.0.0.1:5101 M2_URL=http://127.0.0.1:5102 \
  python -m app.server --port 5000
```

不配置 `M1_URL/M2_URL` 时，`create_app()` / `Store` 默认在同进程内装配两个执行器节点
（直连对端读取，仍按行计费），便于单元测试；传入 `data_dir` 可获得同样的状态持久化与重启恢复。

## 测试

```bash
python -m unittest discover -s tests -v
```

## HTTP API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 两台容量/预留/剩余 + 全部工单快照（含装载位置、各台状态/实读、明细） |
| GET | `/api/orders/<id>` | 单个工单快照 |
| GET | `/api/nodes` | M1/M2 独立进程健康/模式 |
| GET | `/api/nodes/<M\|M2>/entries/<id>` | 该执行器进程自己保存的本机录入数据 |
| POST | `/api/capacity` | `{machine, capacity}` 调整台账上限（无活动工单时） |
| POST | `/api/orders` | 提交工单（见下） |
| POST | `/api/orders/<id>/resume` | 继续暂停中的工单 |
| POST | `/api/orders/<id>/fail` | `{machine}` 设置失败模拟（暂停中/执行中均可） |
| GET/POST | `/api/admin/exit?delay=0.2` | 让网页进程退出，用于崩溃/恢复演练 |

提交工单请求体：

```json
{
  "quota": 1,
  "pause_after_load": true,
  "alarms": {"M1": "", "M2": "A001,D07\nA002,D07"},
  "ledger": {"M1": "D07,甲班", "M2": ""}
}
```

执行器进程内部接口（compose 网络内 `http://m1:5000` / `http://m2:5000`；本地 `app.cluster` 时为 5101/5102）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT/POST | `/local/entries/<order_id>` | 保存本机录入的告警/台账 |
| GET | `/rpc/alarm?order_id=&alarm_id=` | 告警来源机实读（改派计费） |
| GET | `/rpc/ledger?order_id=&device_id=` | 台账来源机实读（跨机装载/远查计费） |
| POST | `/internal/orders/<id>/prepare` · `/load` · `/start` · `/arm-failure` | 幂等编排控制 |
| GET | `/internal/orders/<id>/view` | 该侧阶段、累计实读、已算结果（重启后直接取回） |
