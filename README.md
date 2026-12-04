# 浮尺 · 非遗木偶头部涂层遮色余度测定

竹河木偶工坊的三名技师给补修木偶头做涂层试样。过去卡着灯光看整张脸，容易把左颊一点渗色看成底色不足，也容易忽略不断补涂会顶住有活动间隙的接口。系统接收每个角度和脸区的标定反射值，将整体偏移与局部漏色分开，开回样单，只把合格配方交给头样档案。反射值和厚度是合成演示值。

| 环节 | 工作 |
|---|---|
| 头版与八个分区 | 核对木头或纸胎、接缝余厚及各区目标反射；拒绝错误基材。 |
| 试样读值 | 登记配方、涂层层数和五角度、八区域矩阵。任务拆出背景和局部漂移。 |
| 回样单 | 整体超界全重涂，局部超界补指定部位。重新扫描后留存原单和子试样。 |
| 留样 | 独立档案员选择通过分解和阈值的涂层试样，每个头版只有一份归档。 |

```sh
cp .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
```

API 网关 `http://127.0.0.1:18483`，FastAPI `19483`，PostgreSQL `17983`。`GET /openapi.json` 提供请求格式；`POST /auth/login` 返回 JWT。viewer、operator、admin 的密码为 `viewer-hexin-demo`、`operator-hexin-demo`、`admin-hexin-demo`。viewer 查档，operator 报送试样和回样，admin 留样和审计。

## 试样日

1. 08:30 领取木胎 `PUPPET-H5`，接缝余厚 0.32 mm，使用每层 0.10 mm 的木底柔光配方。
2. 09:00 从 `puppet-full-scan.csv` 录入满脸 0.49 的数据。相比目标 0.60，偏移约 0.11，发全重涂单。
3. 09:20 将另一试样换到统一 0.59。只在第三个角度的左颊点出现 0.31 的读数，开局部单。
4. 09:45 填错补色部位或改成一层都会被拦。回样单明确左颊，局部修复保持原两层配方。
5. 10:15 回样扫描 `puppet-left-cheek-refinish.csv` 各点为 0.598，记录成一张可独立查阅的新试样。
6. 11:10 留样人核对厚度、分解和回样关联，选择该配方。头版接受唯一的归档。

## 校准板沾灰：测角标废与补测

校准板沾灰只让部分测角的反射值失准，处置遵循“标废撤读 → 原读数与判定留底 → 撤销未回样旧单 → 只补失准角度 → 补齐五角再分解”：

1. 技师（operator）提交受影响角度：`POST /coating-samples/{id}/angle-scraps`，请求体 `{"angles":[0,2],"reason":"校准板沾灰"}`。同义路径还有 `/angle-scrap`、`/scrap-angles`、`/scrap`、`/withdraw-angles`、`/withdraw`。
2. 标废在单个事务内生效：受影响角度归入开放补测轮次（`sample_angle_rounds`），试样状态置 `angle_pending`，判定代次 `analysis_epoch` 加一。原 40 点读数始终保留在 `coating_samples.scan_values`；撤读前的状态、指标与八区分解快照写入 `sample_verdict_snapshots`，每次标废流水写入 `sample_angle_scrap_events`。
3. 该试样名下仍为 `awaiting` 的旧回样单立即置 `cancelled`（`GET /coat-rework/{id}` 可查 `cancelled_at`/`cancel_reason`），已撤销单不能再调 `/rescan`。已交回样的原试样（回样单已挂 `replacement_id`）、回样件本身、已有留样归档的头版一律返回 409，不改测。
4. 只补失准角度：`POST /coating-samples/{id}/angle-supplements`，体如 `{"readings":[{"angle":0,"values":[8 个区值]},{"angle":2,"values":[...]}]}`；也接受 `{"angles":[{"angle":..,"values":[..]}]}`、单数 `{"angle":..,"values":[..]}` 或五行 `scan` 配 `touched_angles`。同义路径含 `/angle-readings`、`/angle-remeasure`、`/angle-retest`、`/angle-rescan`、`/remeasure-angles`、`/supplement-angles`、`/supplement`、`/remeasure`。可分批提交，未补齐时响应 `remaining_angles` 且不触发分解；全部失准角度补齐后才入队 `remeasure_angle_round` 任务，以“原读数为底、补测行覆盖”的 5×8 矩阵重跑稳健 PCA，重新给出底色/漏色判定并按需开单。
5. 代次与幂等：旧分解任务携带入队时代次，标废生效后晚完成的旧结果只记 `skipped`，不覆盖判定、不开单；轮次完成后的相同补测重试按 `(sample_id, angle)` upsert 并幂等返回，不重复入队。`coat_rework` 对同一原试样只允许一张 `awaiting/measured` 活跃单（部分唯一索引），历史撤销单与新单都留存在 `rework_orders`。
6. 留样（admin `POST /coating-samples/{id}/select`）只认当时 `ready` 且无 `pending_angles` 的有效判定。标废与留样并发时双方按“头版行锁 → 试样行锁”串行化：标废先提交则留样 409，留样先提交（头版唯一归档）则标废 409。
7. `GET /coating-samples/{id}` 额外返回 `pending_angles`、`analysis_epoch`、`angle_rounds`（内嵌标废事件与补测值）、`angle_scrap_events`、`angle_supplements`、`verdict_snapshots`、`rework_orders`；另有 `GET /coating-samples/{id}/angle-rounds` 与 `GET /coating-samples/{id}/angle-scraps` 供查档。

## 分解与数据口径

扫描固定五个角度，每行按头版的八个区域次序登记。偏差矩阵为目标减试样反射率。稳健 PCA 采用非精确增广拉格朗日乘子，在约束 `D = L + S` 下最小化低秩矩阵核范数和稀疏矩阵 L1 范数，稀疏正则为 `1/√max(行列)`。SVD 的奇异值收缩得到背景，逐点软阈值取得局部偏离。背景用各区低秩均值，局部用该区最大绝对异常。分解相对残差超过 0.0001 或背景超限，全重涂；只有稀疏项超界则按区补色。参数和扫描固定时可重算。

API 提供 `GET /head-patterns`、`GET /coating-recipes`、`POST /head-patterns/{id}/samples`、`GET /coating-samples/{id}`、`GET /coat-rework/{id}`、`POST /coat-rework/{id}/rescan`、`POST /coating-samples/{id}/select`，以及校准板沾灰处置的 `POST /coating-samples/{id}/angle-scraps`、`POST /coating-samples/{id}/angle-supplements`、`GET /coating-samples/{id}/angle-rounds`。角色见 `core/access.py`、`migrations/001_core.sql` 和各路由。基材、样片、回样状态分别见 `migrations/010_puppet_profiles.sql`、`020_sample_cards.sql`、`030_rework_orders.sql`、`040_selection_archive.sql` 及角度标废/补测的 `migrations/050_angle_scrap.sql` 与领域实现 `domain/angle_scrap.py`、`domain/angle_routes.py`。

五个 Docker 服务为 Nginx API 网关、FastAPI 后端、Python/NumPy worker、PostgreSQL、Redis。领域代码分布在 `backend/domain/`，数据库脚本在 `backend/migrations/`。开发配置见 `.env.example`；机外部署使用独立密钥。重建用 `docker compose up -d --build --wait`，重置本机演示数据用 `docker compose down -v --remove-orphans`。MIT License。
