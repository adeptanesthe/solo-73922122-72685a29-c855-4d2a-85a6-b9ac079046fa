# FX Forward Termination Optimizer（外汇远期整批终止试算）

离线 API：在外汇远期送交割前，从同交割日、同币对的一批合约（≤ 28 笔，指定基准币）中，
找出**能整笔终止、且每家机构两币净应收各自保持不变**、同时让**基准币毛交割额降得最多**的一组合约；
按试算单确认后整组终止并出具回执。FastAPI + SQLite，Docker Compose 一键启动，Swagger UI 在 `/docs`。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

首次启动自动播种合成演示批次 `B-DEMO-0001`（9 笔 USD/CNY 远期，基准币 USD，交割日 2026-12-01）。
设 `SEED_DEMO=false` 可关闭；运行中也可随时 `POST /demo/seed` 再播种一份新批次。

本地开发（不用 Docker）：

```bash
pip install -r requirements.txt -r requirements-dev.txt
uvicorn app.main:app --reload
python -m pytest tests/ -q
```

## 在 /docs 演示（合成合约）

演示批次含 5 家机构 9 笔合约：`FXD-0001~0003` 构成三方循环、`FXD-0004/0005` 互为对手、
`FXD-0007~0009` 构成第二个循环，`FXD-0006` 的对手方 EPSILON 只出现一次（永远不可终止）。

1. `GET /batches` —— 看到已播种的 `B-DEMO-0001`（9 笔）。
2. `POST /batches/B-DEMO-0001/trials` —— 试算。返回 8 笔（除 FXD-0006），
   基准币 USD 毛交割额降 `6,250,000`，CNY 降 `44,375,000`，状态 `PENDING`。
3. `POST /contracts/FXD-0006/deliver` —— 送交割一笔**名单外**合约。
4. `POST /trials/{trial_id}/confirm` —— 确认：名单外变化不影响，整组终止，返回回执 `R-...`。
5. 再次 `POST /trials/{trial_id}/confirm` —— 重提只返回原回执（幂等）。
6. `POST /contracts/FXD-0001/deliver` —— 已终止合约不可送交割，返回 `409 CONTRACT_TERMINATED`。
7. `POST /demo/seed` 再播种一份（合约号带 `-S2` 后缀），试算后把**名单内**一笔送交割，
   再确认 → `409 TRIAL_STALE`，整单退回、无一笔被终止；重新试算会基于最新状态求解。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/batches` | 建批次：交割日、币对、基准币（每批 ≤ 28 笔） |
| GET | `/batches` / `/batches/{id}` | 查询批次（含合约状态） |
| POST | `/batches/{id}/contracts` | 录入合约：合约号、双方、各自应付币种及金额 |
| GET | `/contracts/{no}` | 查询合约状态 |
| POST | `/contracts/{no}/deliver` | 按合约号送交割（终止后不可送交割） |
| POST | `/batches/{id}/trials` | 试算：取同一时点未送交割且未终止的合约求解 |
| GET | `/trials/{id}` | 查询试算单 |
| POST | `/trials/{id}/confirm` | 按试算单确认终止（幂等，重提返回原回执） |
| GET | `/receipts/{id}` | 查询终止回执 |
| POST | `/demo/seed` | 播种合成演示批次 |

约定：金额为最小单位正整数，每笔每币 ≤ 10^12；币种为大写三字母代码；
合约号全局唯一（送交割、确认都按合约号定位）。

## 求解算法

- 约束：被终止合约对每家机构、每种币的净额（应付 − 应收）合计为 0 —— 机构两币净应收不变。
- 目标：最大化被终止合约的基准币腿金额之和 = 基准币毛交割额的最大降幅。
- 方法：先按"机构至少出现在两笔存活合约中"迭代剪枝，再对剩余 ≤ 28 笔做
  **中间相遇**（两半各 2^14 子集，Gray 码增量维护净额向量，哈希配对相反向量）。
  实测最坏情况 < 1 秒；结果确定（同输入同输出，平局按合约数少、序号小优先）。
- 求解在内存快照上进行、**不持有数据库锁**，求解期间送交割等写操作照常进行。

## 并发与一致性语义

- 试算取发起时点 `ACTIVE`（未送交割且未终止）合约的一致快照。
- 确认时在单写事务（`BEGIN IMMEDIATE`）内复核：**名单内**任一笔已送交割或已终止 →
  整单退回（`409 TRIAL_STALE`），无一笔状态改变，且该试算单之后保持 `REJECTED`；
  **名单外**的状态变化不影响确认。
- 确认成功：名单内合约原子地全部置为 `TERMINATED`，写入终止回执。
- 重提已确认的试算单：直接返回原回执（按 trial_id 幂等）。
- 终止后不可送交割（`409 CONTRACT_TERMINATED`）；重复送交割返回 `409`。
- SQLite 单连接 + 可重入锁串行化写操作，WAL 模式；合约状态与回执均落库持久化。

## 项目结构

```
app/
  main.py     # FastAPI 端点与确认/送交割事务逻辑
  solver.py   # 中间相遇求解器（纯函数，不碰数据库）
  db.py       # SQLite 连接、schema、锁与事务
  models.py   # Pydantic 请求/响应模型（金额上限 1e12 等校验）
  seed.py     # 合成演示数据
tests/
  test_solver.py  # 求解器单测 + 随机用例对拍暴力解 + 28 笔性能
  test_api.py     # API 端到端：校验、试算、确认、幂等、并发送交割
Dockerfile / docker-compose.yml / requirements*.txt
```

## 验证结果

- `python -m pytest tests/ -q`：**28 passed**（求解器 10 项 + API 18 项）。
  含 60 组随机小批次与暴力枚举对拍、28 笔最坏情况 < 5s（实测约 0.3–0.8s）、
  16 线程并发送交割同一合约仅 1 笔成功。
- 冒烟走查（uvicorn 实跑，端口 8124）：自动播种 → 试算选中 8 笔
  （USD −6,250,000 / CNY −44,375,000）→ 名单外送交割 → 确认出回执 →
  重提返回同一回执号 → 终止后送交割 409 → 名单内送交割后确认 409 整单退回 →
  重新试算自适应（剔除受损循环，USD −3,250,000）→ 再次确认成功。全部符合预期。
- `GET /docs` 200，OpenAPI 3.1 schema 正常，11 条路径全部注册。
- Docker 镜像构建未在本环境执行（无 docker 守护进程）；Dockerfile 为标准
  python:3.12-slim + pip install + uvicorn 启动，compose 映射 8000 端口并挂载数据卷。

## 未完成项 / 限制

- 无认证鉴权（定位为清算所内网离线工具）；如需多用户，应加鉴权与操作审计。
- 单进程单库：SQLite 单写者，未做水平扩展；试算与确认在同一进程内串行化。
- 平局选择规则固定（降幅相同取合约数少者），未暴露"次优解/多方案"接口。
- 试算单无过期清理；长期运行需自行归档历史 trials/receipts。
- 送交割只记录状态翻转，未对接真实交割指令流；回执未做签名/哈希存证。
