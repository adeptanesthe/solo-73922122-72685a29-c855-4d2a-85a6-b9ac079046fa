# FX Forward Termination Optimizer（外汇远期整批终止试算）

离线 API：在外汇远期送交割前，从同交割日、同币对的一批合约（≤ 28 笔，指定基准币）中，
找出**能整笔终止、且每家机构两币净应收各自保持不变**、同时让**基准币毛交割额降得最多**的一组合约；
按试算单确认后整组终止并出具回执。另有**份额转让**：把初始录入合约的一部分两币金额转让给第三家机构，
原合约号保留余量、同批新建由受让方接替出让方的合约。FastAPI + SQLite，Docker Compose 一键启动，
Swagger UI 在 `/docs`。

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

## 在 /docs 演示份额转让（合成合约）

演示脚本可自动走一遍完整链路（服务需已启动）：

```bash
python scripts/demo_transfer.py http://localhost:8000
```

手工在 `/docs` 操作：

1. `POST /demo/seed` —— 得到一批 9 笔的合成批次（重复播种时批次号递增、合约号带 `-S2` 等后缀）。
2. `POST /transfers` —— 提交
   `{"transfer_no": "XFER-0001", "contract_no": "FXD-0001", "from_party": "ALPHA", "to_party": "ZETA", "base_amount": 250000}`。
   回执 `201` 同时列出两笔合约：
   - 新约 `FXD-0001-T01`：`ZETA` 应付 USD 250,000 / `BETA` 应付 CNY 1,775,000；
   - 余约 `FXD-0001`（原号保留）：`ALPHA` 应付 USD 750,000 / `BETA` 应付 CNY 5,325,000。
   `GET /contracts/FXD-0001` 可看到余约金额已缩减，`created_by_transfer` 为空；新约该字段指向原约号。
3. 同号同内容再 `POST /transfers` → `200`，返回**原回执**，不重复建约；改任一字段再报 → `409 TRANSFER_NO_CONFLICT`。
4. `POST /batches/{id}/trials` —— 试算按**当前条款**取样：FXD-0001 的循环已被 ZETA 打破，
   只选出仍能整组净额为零的其余合约（USD 降 3,250,000）。
5. 试算之后再 `POST /transfers` 改动**名单内**合约 → `POST /trials/{id}/confirm` 返回
   `409 TRIAL_STALE`（`stale_contracts` 中该笔状态为 `AMENDED`），整单退回、无一笔被终止，
   但**转让照常入账**、其回执可查；重新试算即基于最新条款。
   若被转让的合约不在名单内，确认不受影响。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/batches` | 建批次：交割日、币对、基准币（每批 ≤ 28 笔） |
| GET | `/batches` / `/batches/{id}` | 查询批次（含合约状态） |
| POST | `/batches/{id}/contracts` | 录入合约：合约号、双方、各自应付币种及金额 |
| GET | `/contracts/{no}` | 查询合约状态 |
| POST | `/contracts/{no}/deliver` | 按合约号送交割（终止后不可送交割） |
| POST | `/transfers` | 份额转让：原合约号、转让单号、出让/受让机构、转出基准币金额 |
| GET | `/transfers/{transfer_no}` | 查询转让回执 |
| POST | `/batches/{id}/trials` | 试算：取同一时点未送交割且未终止的合约求解 |
| GET | `/trials/{id}` | 查询试算单 |
| POST | `/trials/{id}/confirm` | 按试算单确认终止（幂等，重提返回原回执） |
| GET | `/receipts/{id}` | 查询终止回执 |
| POST | `/demo/seed` | 播种合成演示批次 |

约定：金额为最小单位正整数，每笔每币 ≤ 10^12；币种为大写三字母代码；
合约号全局唯一（送交割、确认都按合约号定位）。

## 份额转让语义

- 仅**初始录入**（`created_by_transfer IS NULL`）、仍 `ACTIVE`（未送交割、未终止）的合约可转让；
  同一原合约可**连续**多次转让，只要余量两腿都为正。转让产生的新约不能再作为转让源。
- 请求给出转出的**基准币**金额 `base_amount`；另一币金额按原合约**初始两币金额比例**、以
  **累计口径**折算后向下取整，再减去此前已转出的另一币金额：
  `this_quote = floor((moved_base + base_amount) * orig_quote / orig_base) - moved_quote`。
  累计口径保证多次转让之和始终贴合原比例、不因逐笔取整而漂移。
- 余额要求：新约与余约的**两腿都须为正**；`base_amount` 不得 ≥ 余量基准币腿
  （`TRANSFER_EXCEEDS_CONTRACT`）；折算出的另一币金额为 0 时拒绝（`TRANSFER_LEG_NOT_POSITIVE`）。
- 批次仍受 28 笔上限约束，每次转让占用 1 个新约名额（`BATCH_FULL`）。
- 新约号自动生成为 `<原约号>-T01`、`-T02`…（跳过已占用号），同批、同交割日、同币对；
  出让方在其所在的那一腿被受让方替换，对手方不变。
- **幂等**：同 `transfer_no` 同内容重报返回原回执（HTTP 200）；同号改内容 → `409 TRANSFER_NO_CONFLICT`。
- 失败时全部校验在同一 `BEGIN IMMEDIATE` 事务内完成，任何异常回滚，账面与编号均不变。
- 回执列出新约与余约两笔的合约号及两币金额；`created_by_transfer` 标出转让生成的新约。

## 试算 / 确认与转让的交互

- 试算对发起时点的 `ACTIVE` 合约内存快照求解，**不持库锁**，求解期间转让、送交割照常入账。
- 试算单为名单内每笔合约记录当时的**条款指纹**（双方、两币种、两金额的 SHA-256）。
- 确认时在单写事务内复核名单内每一笔：状态非 `ACTIVE` → `TRIAL_STALE`；
  条款指纹与快照不同（例如期间发生了转让）→ 同样 `TRIAL_STALE`，`stale_contracts` 中
  该笔 `state` 记为 `AMENDED`。整单退回、无一笔被终止，试算单保持 `REJECTED`。
- 名单外合约的转让/送交割不影响确认；历史终止回执照留可查。
- 送交割和新的试算都按**当前条款**（转让后的余约与新约）进行。

## 求解算法

- 约束：被终止合约对每家机构、每种币的净额（应付 − 应收）合计为 0 —— 机构两币净应收不变。
- 目标：最大化被终止合约的基准币腿金额之和 = 基准币毛交割额的最大降幅。
- 方法：先按"机构至少出现在两笔存活合约中"迭代剪枝，再对剩余 ≤ 28 笔做
  **中间相遇**（两半各 2^14 子集，Gray 码增量维护净额向量，哈希配对相反向量）。
  实测最坏情况 < 1 秒；结果确定（同输入同输出，平局按合约数少、序号小优先）。
- 求解在内存快照上进行、**不持有数据库锁**，求解期间送交割等写操作照常进行。

## 并发与一致性语义

- 试算取发起时点 `ACTIVE`（未送交割且未终止）合约的一致快照。
- 确认时在单写事务（`BEGIN IMMEDIATE`）内复核：**名单内**任一笔已送交割、已终止，
  或条款已被转让等改动（指纹不符）→ 整单退回（`409 TRIAL_STALE`），无一笔状态改变，
  且该试算单之后保持 `REJECTED`；**名单外**的状态变化不影响确认。
- 确认成功：名单内合约原子地全部置为 `TERMINATED`，写入终止回执。
- 重提已确认的试算单：直接返回原回执（按 trial_id 幂等）。
- 终止后不可送交割（`409 CONTRACT_TERMINATED`）；重复送交割返回 `409`。
- 转让的合法性校验（资格、余量、正腿、批次上限）与两次写入都在同一事务内；失败即回滚。
  同号并发重报被可重入锁串行化，只会入账一次。
- SQLite 单连接 + 可重入锁串行化写操作，WAL 模式；合约状态、转让与回执均落库持久化。
- 旧版数据库平滑升级：启动时对既有库执行 `CREATE TABLE IF NOT EXISTS` 与
  `ALTER TABLE ADD COLUMN` 增量迁移（`contracts.created_by_transfer`、`trial_items.terms_hash`），
  旧合约、旧试算单、历史回执全部保留可用；旧 PENDING 试算单无指纹记录，
  确认时仅按状态复核（不误伤）。

## 项目结构

```
app/
  main.py     # FastAPI 端点与确认/送交割/转让事务逻辑
  solver.py   # 中间相遇求解器（纯函数，不碰数据库）
  transfer.py # 份额折算（累计比例、向下取整、正腿校验，纯函数）
  terms.py    # 合约条款指纹（试算快照 vs 确认时复核）
  db.py       # SQLite 连接、schema、增量迁移、锁与事务
  models.py   # Pydantic 请求/响应模型（金额上限 1e12 等校验）
  seed.py     # 合成演示数据
scripts/
  demo_transfer.py  # 对运行中的服务演示转让 + 试算/确认全链路
tests/
  test_solver.py    # 求解器单测 + 随机用例对拍暴力解 + 28 笔性能
  test_api.py       # API 端到端：校验、试算、确认、幂等、并发送交割
  test_transfer.py  # 份额转让：折算、幂等、资格、回滚、试算交互、旧库迁移、并发
Dockerfile / docker-compose.yml / requirements*.txt
```

## 验证结果

- `python -m pytest tests/ -q`：**49 passed**（求解器 11 + 原 API 18 + 转让 20）。
  含 60 组随机小批次与暴力枚举对拍、28 笔最坏情况 < 5s、
  16 线程并发送交割同一合约仅 1 笔成功、16 线程并发同号转让只入账一次、
  8 线程并发不同号转让在余量上正确串行。
- 转让折算另有 2 万组随机游走校验：逐笔正腿、累计金额恒等于
  `floor(moved_base * orig_quote / orig_base)`、余量两腿始终为正。
- 冒烟走查（uvicorn 实跑，端口 8125）：
  播种（`B-DEMO-0002`）→ 转让 `FXD-0001` 的 USD 250,000 给 ZETA（回执列出
  `FXD-0001-T01` USD 250,000/CNY 1,775,000 与余约 `FXD-0001` USD 750,000/CNY 5,325,000）→
  同号同内容重报返回原回执（200）→ 试算只剩 USD 3,250,000 →
  名单内 `FXD-0004-S2` 被再次转让 → 确认 `409 TRIAL_STALE`（`AMENDED`）→
  转让回执仍可查 → 重新试算按当前条款（USD 2,250,000）→ 确认成功出回执。
  见 `scripts/demo_transfer.py`，全部断言通过。
- `GET /docs` 200，OpenAPI 3.1 schema 正常，**13 条路径**全部注册。
- Docker 镜像构建未在本环境执行（无 docker 守护进程可用）；Dockerfile 为标准
  python:3.12-slim + pip install + uvicorn 启动，compose 映射 8000 端口并挂载数据卷。

## 未完成项 / 限制

- 无认证鉴权（定位为清算所内网离线工具）；如需多用户，应加鉴权与操作审计。
- 单进程单库：SQLite 单写者，未做水平扩展；试算与确认在同一进程内串行化。
- 平局选择规则固定（降幅相同取合约数少者），未暴露"次优解/多方案"接口。
- 试算单无过期清理；长期运行需自行归档历史 trials/receipts。
- 送交割只记录状态翻转，未对接真实交割指令流；回执未做签名/哈希存证。
- 转让未强制受让方在别处有反向头寸；整组终止的净额校验仍是唯一可行性约束。
- 转让不提供撤销/冲正接口；撤销需以反向转让业务另行处理（当前未建模）。
- 新约号 `<原约号>-Tnn` 由服务端生成，不接受调用方自定；生成结果不经过入参校验，
  但为保持可读性建议原约号不超过 56 字符（保证新号仍在常见 64 字符惯例内）。
