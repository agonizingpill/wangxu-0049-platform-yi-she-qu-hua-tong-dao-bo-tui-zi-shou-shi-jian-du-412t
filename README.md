# 台翼 · 社区话筒导播推子手势监督

石埠社区广播冬场有两位导播、三位台务和一位验收员。台务以前用 `石埠节目队列.csv` 管插口和顺序，凭手势临时设置推子，再记一张换声源回执。相同时段双占会打乱节目，视觉手势不能稳定表达时延，未证实实际消音的接线会被误签。台翼的台账记录实物插口、预约、手势拟合和现场有序联测。样本和节目为合成演示。

## 启动

```bash
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl -fsS http://localhost:18628/health
```

网关 18628、API 19628、数据库 18128。OpenAPI 在 `/openapi.json`。Compose 起五个服务 Nginx、FastAPI、Python worker、PostgreSQL、Redis。业务代码位于 `backend/domain/`，约束位于 `backend/migrations/`。本地安装后端 requirements，配置 `DATABASE_URL`、`REDIS_URL`、`PROJECT_ID` 及 `JWT_SECRET`，分别运行 `uvicorn main:app` 和 `python -m core.queue_worker`。MIT License。

通过 `/auth/login` 取 JWT Bearer。主管 `admin / admin-wangxu-demo` 登台和签测试，导播 `operator / operator-wangxu-demo` 安排声源、录联测，观察员 `viewer / viewer-wangxu-demo` 查回执。seed 装两个独立配额的实物插口和 48 条专家手势。

## 彩排剧本

1. 08:00 读取 `QUAY-LIVE` 的 `CH-01`，确认 +6 dB / 350 ms 上限。
2. 08:15 分配第一位表演者到 10:00–10:10，再分配换麦后节目到 10:10–10:20。
3. 08:20 拒绝 10:09 的同通道插入安排。
4. 08:35 用合成推子手势计算入场节目的建议增益和延迟，检查另一枚插口的配额区别。
5. 09:00 录出场声源的实际消音；接新声源期间仍然保持静音。
6. 09:10 恢复后量读实际增益与延迟，越插口限值或与适中建议差距过大则退回。
7. 09:20 主管核对三片段及独立记录人并签交割。

回归输入为推子行程、手势毫秒、停顿次数和接近方向系数，标准化后用多输出 Ridge 拟合两个目标。结果留摘要、两个 RMSE 和两组系数。占用采用半开时段。实测阶段 `mute`、`patch`、`restore` 见 `steps.py` 与联测迁移，前两步要求实测低于等于 -50 dB，复声须同时满足插口限值及拟合偏差限值。

## 批量排班与越限风险

几档节目带着各自的手势和期望时段一次提交，导播直接订麦：

- `POST /measured-pairs` 录入成对实测值（四个手势输入 + 实测增益/时延）。这些数据**不参与**专家 Ridge 拟合，单独作为样本外证据；评估前至少要有 8 条。
- `POST /broadcasts/{code}/schedule` 批量下单，请求头必须带 `Idempotency-Key`，body 为 `{"programs":[...]}`，每档含 `code`、`channel_code`、半开时段 `starts_at/ends_at` 与四个手势字段。
- 每个插口先取行级 `FOR UPDATE` 锁，使两位导播同时提交时按插口串行；`btree_gist` 排他约束是兜底，同一插口的半开时段物理上不可能重叠。已订时段只作为阻挡，绝不挪动。
- 每档节目用专家样本现场拟合估增益和时延，**两项都不超过该插口上限**才进入候选，任一越限即在回执中写明原因并退回。
- 越限风险用未参与拟合的实测对：计算它们在当前模型下的残差（实测减预估），围绕节目点估计做 2000 次经验重抽样，得到增益越限、时延越限及任一越限的概率，并附裕量与样本外 RMSE。
- 每个插口按最早结束时间贪心选取最大互不相交子集，所以只要存在可行空档就至少排一档；落选节目（含与已订时段冲突、与同单更高优先级冲突）都在回执里说明。
- 回执结构含 `scheduled_count`、`max_exceedance_probability`、`scheduled` 与 `not_scheduled`，完整说明选了哪些节目、各自冒多大风险、其余为何没排。

### 幂等与并发

- 每张订单以 `Idempotency-Key` 在 `schedule_orders` 落库，先占 `processing` 行、完成后存完整 JSON 回执。
- 回执没收到就用**原单（同一 key、同一 body）重试**：命中已完成订单时原样回放回执，不会二次占麦；待排和落选节目也照原单答复。处理中的重复提交返回 409。
- 不同订单抢到同一插口同一时段时，先到者占麦，后到者在同一事务里读到阻挡，优雅地一档不排并在 `not_scheduled` 注明，而不是报错或重占；绕过应用锁的重叠插入会被排他约束以 409 拒绝。
- `GET /schedule-orders/{key}` 随时取回已完成订单的回执。

排班相关迁移在 `050_scheduling.sql`，风险计算见 `domain/risk.py`，订麦与幂等逻辑见 `domain/scheduling.py`。

