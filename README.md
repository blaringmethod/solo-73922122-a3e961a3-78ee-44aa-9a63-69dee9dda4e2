# 旧染布续洗服务（FastAPI + SQLite）

逐块漂洗旧染布的续洗调度服务。开单时记录槽内已有染料和可换水次数（全单最多
8 块布、3 种染料）；每块布预填**可接触的染料**与**出槽可能新增的各组染料**。
服务只列出"当下能做、且无论出槽结果如何都能按实测调整并在额度内洗完"的动作；
布入槽后暂停一切操作，收到与某预填组一致的回报后才继续。未洗完且无路可走时
提示停洗；所有被拒收的请求都在事务内回滚，原进度不变。

## 两种计数格式

同一张单可交替使用两种染料表示：

| 格式 | 写法示例 | 说明 |
| --- | --- | --- |
| 旧格式（默认） | `["A", "A", "B"]` | 逐份名称列表，等价于 2 份 A + 1 份 B |
| 计数格式 | `{"A": 2, "B": 1}` | 染料名到正整数份数的映射 |

- **请求**：`initial_tank`、`outcome_groups` 的每一项、回报的 `added_dyes`
  都直接接受上述两种写法；同一单不同请求混用也合法。
- **响应**：默认沿用旧格式（名称列表）。查询参数 `?format=counts`，或请求体
  字段 `format: "counts"`（请求体优先）可切换为计数格式；此时**槽况
  `tank_dyes`、每块布的 `outcome_groups`、`safe_actions` 里的
  `possible_outcomes`、以及 `events` 流水中的染料组**都返回份数映射。
- 回报校验按"同一染料名的份数相等"比较，两种格式都行；份数对不上即 422
  退回，暂停状态、进度与流水均不变。
- 计数格式下每种染料支持 1 到 1,000,000,000 份（单种 100 万份以上）；
  内部按"名称 -> 份数"校验与落库，**从不逐份展开**。百万份请求：
  `POST /orders?format=counts`，`"outcome_groups": [{"A": 1000000}]`。
- 旧库兼容：旧版把染料存成逐份名称数组，读取时自动兼容两种存法；旧单照常
  查询、开洗、换水、回报，新写入一律落成计数对象。

注意：**默认**（不带 `format=counts`）响应要沿用旧格式，因此会把份数逐份
展开；给百万份的单拿默认响应时响应体会非常大（单种 100 万份约 8 MB）。
看百万份的账请加 `?format=counts`。

## 规则与实现对应

| 业务规则 | 实现 |
| --- | --- |
| 全单 ≤ 8 块布、≤ 3 种染料 | `app/schemas.py` Pydantic 校验（422） |
| 槽里有某布不能接触的染料就不能洗它 | `app/planner.py` 候选动作先查槽内染料是否都在 `compatible_dyes` 内 |
| 只有有残留才可换水，清空残留并扣一次额度 | `POST /orders/{id}/change`，空槽/零额度拒收 |
| 清单只列保证在额度内洗完的动作 | AND-OR 规划：动作由我方选（OR），出槽结果由环境选（AND，所有预填组分支出的状态都必须可解），记忆化递归 |
| 开洗和换水都按当前清单办 | 接口内实时重算 `safe_actions`，不在清单内一律 422 且回滚 |
| 布入槽后暂停，收到回报才继续 | 订单状态 `active → awaiting_report → active/done`，暂停期 wash/change 返回 409 |
| 回报须与预填的某一组完全相同（按份数相等） | 计数比较；不匹配拒收，新增染料按种累加到槽内 |
| 未洗完且无路可走提示停洗 | `blocked_reason` 返回"停洗"提示，`safe_actions` 为空 |
| 拒收请求保留原进度 | 每个写接口一个 SQLite 事务，异常即 rollback；另有 `events` 表留痕 |
| 计数不逐份展开 | 状态键只用"槽内有哪些染料"，份数只做整数加减；百万份与一份的规划代价相同 |

## 目录结构

```
app/
  planner.py   # 纯函数求解器：可解性 + 安全动作清单（带记忆化，按染料种处理）
  db.py        # SQLite 连接、建表、事务与事件日志（计数对象存储，兼容旧数组）
  schemas.py   # 请求模型与开单校验（两种染料格式）
  formatting.py# 同一内部计数表示按请求格式渲染响应
  main.py      # FastAPI 路由与状态组装
tests/         # pytest：求解器单测 + 接口端到端测试 + 计数格式测试
scripts/demo.py  # 仅用标准库的演示脚本
Dockerfile, docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务：http://localhost:8000
# 交互文档（Swagger UI）：http://localhost:8000/docs
```

SQLite 数据文件位于容器内 `/data/dye.db`，通过命名卷 `dye-data` 持久化。

## 本地直接运行（无 Docker 时）

```bash
python -m venv .venv --without-pip && .venv/bin/python get-pip.py   # 若本机缺 pip
.venv/bin/pip install -r requirements.txt pytest httpx
DYE_DB_PATH=./dye.db .venv/bin/uvicorn app.main:app --reload
.venv/bin/pytest -q
.venv/bin/python scripts/demo.py     # 需先启动服务
```

## 在 /docs 试计数开单和回报

1. `POST /orders?format=counts`，body 用计数格式：

   ```json
   {
     "initial_tank": {"B": 1},
     "water_changes": 1,
     "pieces": [
       {"piece_id": "p1", "compatible_dyes": ["A"],
        "outcome_groups": [{"A": 1000000}, {"A": 999999}]},
       {"piece_id": "p2", "compatible_dyes": ["A"], "outcome_groups": [{}]}
     ]
   }
   ```

   返回的 `tank_dyes` 是 `{"B": 1}`，`outcome_groups` 是份数映射。
2. 先 `POST /orders/{id}/change` 换掉 B，再 `POST /orders/{id}/wash`
   让 p1 入槽（URL 继续带 `?format=counts`）。
3. `POST /orders/{id}/report`，body 可用计数格式回报
   `{"piece_id":"p1","added_dyes":{"A":1000000}}`（命中第一预填组），
   或故意填 `{"A":999998}` 看它被 422 退回且进度不变。
4. 同一单继续洗 p2，p2 预填的是 `[{}]`，回报 `{}` 或旧格式 `[]` 均可。
   试两种格式混用时，可把同一单的后几步去掉 URL 里的 `format=counts`
   改用旧格式回报（如 `{"added_dyes": ["A"]}`），再切回计数格式查看账目。

`format` 也可以写在请求体里（`"format": "counts"`），此时 /docs 里不用改
URL。

## 在 /docs 试同一块布的不同出槽结果

1. `POST /orders` 开单，给某块布填多个 `outcome_groups`，例如 `[[], ["A"]]`；
2. 复制返回的 `order_id`，`POST /orders/{id}/wash` 让该布入槽；
3. `POST /orders/{id}/report` 分别用 `{"added_dyes": []}` 和
   `{"added_dyes": ["A"]}` 试验——同一入槽动作的两种实测结果；
4. 想反复对比就用同一份开单 body 调多次 `POST /orders`（每单独立进度），
   或直接运行 `scripts/demo.py`，它会自动跑旧格式两种结果、百万份计数流程
   和同一单混用两种格式。

## API 一览

| 方法/路径 | 说明 |
| --- | --- |
| `POST /orders` | 开单，返回完整状态与首份安全动作清单；`?format=counts` 按份数返回 |
| `GET /orders/{id}` | 查看进度、槽内染料、剩余额度、清单、停洗原因、事件流；`?format=counts` 按份数返回 |
| `POST /orders/{id}/wash` | 按清单开洗某布，入槽后进入 `awaiting_report` 暂停 |
| `POST /orders/{id}/report` | 回报出槽结果，须与预填组的份数相等；新增染料按种累加进槽 |
| `POST /orders/{id}/change` | 按清单换水：清残留、扣额度 |
| `GET /healthz` | 健康检查 |

### 开单示例（旧格式，默认响应）

```json
{
  "initial_tank": {"B": 1},
  "water_changes": 1,
  "pieces": [
    {"piece_id": "p1", "compatible_dyes": ["A"], "outcome_groups": [[], ["A"]]},
    {"piece_id": "p2", "compatible_dyes": ["A"], "outcome_groups": [[]]}
  ]
}
```

状态说明：`status` 为 `active` / `awaiting_report` / `done`；
`safe_actions` 中 `wash` 动作附带 `possible_outcomes`（该布全部预填组），
`blocked_reason` 非空时表示暂停原因或停洗提示。
