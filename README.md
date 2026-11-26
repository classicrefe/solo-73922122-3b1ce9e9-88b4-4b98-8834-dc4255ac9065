# 纸本展品解说场亮灯计划

展务用来确定哪些解说场能全程亮灯的服务：登记各件纸本展品当天的光照额度与
最多 18 场解说安排后，系统自动排定计划（必开场排足，再选出各件额度内可开灯
的最多可选场）；亮灯记账、实测补录/更正与重排在同一事务内生效；一旦
“已用量 + 剩余必开场预计用量”超额，照常记账、撤下旧计划并指出超额展品。

## 做成的功能

- **展品额度登记**：`POST /exhibits` 登记纸本展品当天光照额度（如 lux·h）。
- **场次安排**：`POST /sessions` 批量登记当天解说场次（累计 ≤18 场），每场含
  顺序（seq 1–18）、是否必开灯、全程亮灯对每件展品的预计用量；登记后自动排计划。
- **自动排计划**：必开场全部排入；可选场用分支限界精确求解多维背包，选出
  不超各件剩余额度的**最多**可选场次，同数量时优先顺序靠前的场次。
- **亮灯记账**：`POST /lighting-records`（不带 amounts）按该场**预计用量**扣账，
  该场即移出计划，并在**同一事务**内重排。
- **补录/更正实测**：同一场再次登记（带 amounts）时，**最新读数替换原扣量**；
  旧记录留痕（active=0）不再计入，可审计。
- **超额处置**：已用量 + 剩余必开场预计用量超额时，照常记账，撤下旧计划
  （plans 状态置 `withdrawn`），响应与 `GET /status` 均指出超额展品
  （含已用、必开占用、超出量）；更正读数回落后自动重新排计划。
- **SQLite 持久化**：场次、亮灯记录、计划及其状态流转（active/superseded/
  withdrawn）全部落库；记账与重排同事务提交，失败整体回滚。
- **查询接口**：`GET /exhibits`、`GET /sessions`、`GET /lighting-records`、
  `GET /plan/current`、`GET /status`（当天总览）。

## 启动（Docker Compose）

```bash
docker compose up --build
```

服务监听 `8000` 端口，SQLite 数据存于命名卷 `exhibition-data`（容器内
`/data/exhibition.db`，可用环境变量 `APP_DB` 改路径）。

本地无 Docker 时也可直接运行：

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000        # 数据默认落 ./data/exhibition.db
```

## 从 /docs 演示“补录后重排”

浏览器打开 <http://127.0.0.1:8000/docs>（Swagger UI，各接口已带示例报文，
展开点 **Try it out → Execute** 即可）。推荐顺序：

1. `POST /exhibits`：登记 `scroll-a`（额度 100）、`album-b`（额度 50）。
2. `POST /sessions`：用示例报文登记 5 场（S1/S2 必开，S3–S5 可选）→
   响应即初始计划：必开 S1、S2 + 可选 S3、S5（S4 因 album-b 额度不足未排入）。
3. `POST /lighting-records`：`{"session_code":"S1"}` → 按预计量扣账，
   S1 移出计划，响应内为重排后的新计划。
4. **补录/更正**：再发 `{"session_code":"S1","amounts":{"scroll-a":35,"album-b":5}}`
   → 响应中 `replaced` 为原扣量、`applied_amounts` 为最新读数，
   `plan_result` 为同事务重排结果（`GET /lighting-records` 可见旧记录留痕）。
5. **超额演示**：更正为 `{"scroll-a":95,"album-b":10}` → 已用 95 + 剩余必开
   S2 预计 20 = 115 > 100，照常记账，`plan_status=withdrawn`，
   `over_quota_exhibits` 指出 `scroll-a`；`GET /plan/current` 返回 null。
6. 更正回 `{"scroll-a":20,"album-b":10}` → 计划自动恢复；`GET /status` 看总览。

也可以用脚本一键演示同样流程：`./scripts/demo.sh`（服务需已启动）。

## 实测结果

- `pytest`：**7 项全部通过**（初始计划必开排足+最多可选、亮灯扣账并移出计划、
  更正替换原扣量、超额照常记账并撤计划、18 场上限、未知展品校验、
  背包求解精确性）。
- 本地 uvicorn 实跑（Python 3.11 + FastAPI 0.165.0）：上述 /docs 演示流程
  1–6 全部按预期返回；SQLite 中 plans 状态流转
  `superseded → superseded → withdrawn(超额撤下: scroll-a) → active`、
  亮灯记录新旧替换留痕均核对无误；`GET /docs` 返回 200。
- `scripts/demo.sh` 对全新库实跑一遍，输出与预期一致。

## 未完成项 / 说明

- 本开发环境无 Docker，`Dockerfile` / `docker-compose.yml` 未实际构建验证；
  已按标准写法静态核对（依赖即本地实测通过的 requirements.txt，
  启动命令与本地实测一致）。
- 场次暂不提供删除/改期接口；如需调整只能另起一天或更正记录。
- 额度按“业务日期”（day 参数，缺省为服务器当天）隔离，跨天需重新登记场次。
- 多用户并发写依赖 SQLite 单文件事务，适合单馆单机场景；未做鉴权。
