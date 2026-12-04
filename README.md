# 会员空间平台 · 部署脚本（迁移前置、滚动发布、健康检查门禁）

本单交付 `ops/deploy/deploy.sh` 与 GitHub Actions 工作流 `deploy.yml`：预检 → 记录当前版本 →
先备份再迁移 → 逐台摘流/排空/重启/健康门禁/挂回 → 5 个只读接口冒烟 → 通知；任一步失败立即停止并自动回滚。

## 交付物

| 交付物 | 位置 |
| --- | --- |
| 部署脚本入口（bash） | `ops/deploy/deploy.sh` |
| 流水线实现（Python，可单测） | `ops/deploy/lib/deploylib/` |
| GitHub Actions 工作流（workflow_dispatch，prod 走 Environments 审批） | `.github/workflows/deploy.yml` |
| state 文件格式说明 | `ops/deploy/state/README.md` |
| 冒烟接口清单（5 个只读接口） | `ops/deploy/smoke.yaml` |
| 节点清单（按环境隔离） | `ops/deploy/nodes/{test,staging,prod}.yaml` |
| 一次 test 环境部署日志 | `evidence/rolling-deploy-test.log` |
| 回滚日志 / 锁冲突日志 / prod 审批门禁 | `evidence/health-fail-rollback.log`、`evidence/rolling-deploy-test.log`、`evidence/prod-approval-gate.log`、`evidence/prod-waiting-approval.png` |
| 测试结果 | `evidence/tests.txt` |
| 本地验证台（真进程、真 PostgreSQL、真负载） | `lab/` |

## 流程（deploy.sh 一次运行的 5 步）

1. **预检**：`--env` 合法（`test|staging|prod`）、`--image-tag` 是可变标签（`latest`/`main` 直接拒绝）、
   镜像标签在镜像仓库存在（Registry v2 `HEAD /v2/<repo>/manifests/<tag>`，凭据只进 `Authorization` 头）、
   目标环境当前健康（每台 `/healthz` + `/readyz`）、测试/生产至少 2 台节点、命令模板配置齐全。
2. **部署锁**：`deploy:lock:{env}`，TTL 1800 秒，值是 JSON 持有者记录（deploy_id、operator、runner、PID、起始时间、fence）。
   抢锁是 `SET NX EX` 单条原子命令；抢不到时**立即退出（exit 3）**并打印持有者与剩余 TTL。
   运行期间每 `TTL/3` 秒续租；释放是 compare-and-delete，绝不会删掉别人的锁。
3. **记录当前版本**：写 `ops/deploy/state/{env}.json`（原子写：临时文件 + `os.replace` + `fsync`），
   字段见 `ops/deploy/state/README.md`。
4. **数据库迁移**：先跑一次手动备份（`DEPLOY_BACKUP_CMD`，非 0 立即中止，一行 DDL 都不会执行），
   再在**一台**节点上用新镜像执行 `alembic upgrade head`（`DEPLOY_MIGRATE_CMD`，须打印 `revision=<rev>`）；
   运行前会解析仓库里的 Alembic 版本图并做两项拦截，任一命中且没有 `DEPLOY_ALLOW_IRREVERSIBLE=1` 就拒绝：
   ① head 的 `downgrade()` 是空实现；② **`upgrade()` 里出现删/收窄动作**（`op.drop_column`、`op.drop_table`、
   `op.drop_constraint`、`op.alter_column`，或 `execute()` 里的 `DROP COLUMN`/`DROP TABLE`/`ALTER COLUMN`/`SET NOT NULL`）。
   第二条就是工单里"只加不删、删列放下一个版本"的机器校验，通知文案里会带上命中的操作名。
5. **滚动发布**：逐台 `摘流 → 排空 30 秒（`DEPLOY_DRAIN_SECONDS`）→ 拉新镜像并起容器（`DEPLOY_RESTART_CMD`）
   → `/healthz` 与 `/readyz` 连续 3 次成功（`DEPLOY_HEALTH_STREAK`）→ 挂回`。
   `/readyz` 由应用检查 PostgreSQL 与 Redis 连通性；连续计数被任何一次失败清零。
6. **冒烟**：按 `ops/deploy/smoke.yaml` 调 5 个只读接口，全部匹配期望状态码（2xx）才算成功。
7. **收尾**：成功写 `last_result=success` 与耗时；失败写 `failed`/`rolled_back`。
   通知运维群只发 `环境 / 版本 / 结果 / 耗时` 四个字段（`deploylib/notify.py` 里是白名单，测试会钉住）。

任一步在"已替换过容器"之后失败 → 立即停止，按 `state/{env}.json` 的 `previous_tag` **逆序回滚**被替换过的节点
（同样走摘流/排空/重启/健康门禁/挂回）；回滚后仍不健康的节点**留在负载均衡之外**，不会带病接流量。
数据库**不 downgrade**：迁移按"只加不删"约定，旧版本应用继续跑新 schema，这也是把删列放到下一个版本的原因。

## 环境变量

脚本与仓库不出现私钥；以下全部来自 CI secret / 平台变量。

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `DEPLOY_IMAGE_REPO` | 是 | 镜像仓库路径，如 `registry.internal/member-space/api` |
| `DEPLOY_REGISTRY` | 是 | 镜像仓库地址（v2 API），用于校验 tag 存在 |
| `DEPLOY_REGISTRY_AUTH` | 否 | `user:password` 或 bearer token，只进请求头，不进日志 |
| `DEPLOY_REDIS_URL` | 是 | 部署锁用的 Redis |
| `DEPLOY_TRANSPORT` | 是 | `ssh`（保垒机）/`cloud-assistant`（云助手）/`local`（仅本地验证，prod 禁止） |
| `DEPLOY_SSH_BASTION` / `DEPLOY_SSH_USER` | ssh 时是 | 节点命令经堡垒机执行，密钥由 ssh-agent 提供 |
| `DEPLOY_BACKUP_CMD` / `DEPLOY_MIGRATE_CMD` / `DEPLOY_RESTART_CMD` | 是 | 节点命令模板，可用 `{node}` `{tag}` `{env}` `{image}` |
| `DEPLOY_DRAIN_SECONDS` | 否 | 排空时长，默认 30（滚动与回滚共用） |
| `DEPLOY_LOCK_TTL` | 否 | 部署锁 TTL，默认 1800 秒（运行中每 TTL/3 续租） |
| `DEPLOY_HEALTH_STREAK` / `DEPLOY_HEALTH_INTERVAL` / `DEPLOY_HEALTH_TIMEOUT` | 否 | 健康门禁参数，默认 3 / 1.0s / 5s |
| `DEPLOY_SMOKE_TIMEOUT` | 否 | 冒烟单接口超时，默认 10s；冒烟条目在 `smoke.yaml`（当前 5 条只读接口） |
| `DEPLOY_NOTIFY_WEBHOOK` / `DEPLOY_NOTIFY_SINK` | 否 | 运维群 webhook；未配置时写文件 sink（本地验证用） |
| `DEPLOY_STATE_DIR` / `DEPLOY_LOG_DIR` / `DEPLOY_NODES_FILE` | 否 | 覆盖 state/日志/节点清单路径 |
| `DEPLOY_APPROVED_BY` | prod 是 | GitHub Environments 审批人（CI 里由 `github.actor` 传入） |
| `DEPLOY_ALLOW_IRREVERSIBLE` | 否 | 允许不可逆迁移（默认关闭） |

## 运行与测试

```bash
# 一次真实部署（CI 里由工作流调用）
DEPLOY_IMAGE_REPO=... DEPLOY_REGISTRY=... DEPLOY_REDIS_URL=... DEPLOY_TRANSPORT=ssh \
DEPLOY_SSH_BASTION=bastion.internal \
  bash ops/deploy/deploy.sh --env test --image-tag 2026.12.05-1

# 单元测试（无需外部依赖；端到端用例在缺少 LAB_DATABASE_URL 时自动跳过）
python -m pytest

# 端到端：真实 PostgreSQL + 2 个真进程 + 真负载 + 真回滚（写 evidence/*.log）
LAB_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/deploy_lab \
LAB_PG_BIN=/usr/lib/postgresql/16/bin \
  python lab/run_scenario.py
```

退出码：`0` 成功、`1` 失败（已回滚）、`2` 配置/预检拒绝、`3` 锁被占用。

### 工作流输入（`deploy.yml` 的 `workflow_dispatch`）

| 输入 | 必填 | 取值 | 不合法时 |
| --- | --- | --- | --- |
| `env` | 是 | `test` / `staging` / `prod`（choice） | guard 作业失败，不进入部署 |
| `image_tag` | 是 | 不可变标签；`latest`、`main`、空值被拒 | guard 作业失败 |
| `confirm_prod` | 仅 prod | 必须等于 `DEPLOY-PROD` | guard 作业失败 |
| — | — | prod 且 `environment: prod` 未审批 | 作业停在 Waiting for approval，不执行任何 step |

运行在 `concurrency: deploy-${{ inputs.env }}` 下，同一环境不会并发；state 与日志以 artifact 形式保留 90 天。

## 人工接管（自动回滚也失败时）

自动回滚把节点重新拉回 `previous_tag`；如果某台连旧版本也起不来，脚本会**把它留在负载均衡之外**、把
`last_result` 写成 `failed` 并在 state 里保留 `last_error`，然后按四字段通知运维群（环境/版本/结果/耗时）。
人工接管步骤：① 用 `cat ops/deploy/state/{env}.json` 确认 `previous_tag` 与失败步骤；② 在 CI artifact
（`deploy-{env}-{tag}`）里下载 `ops/deploy/logs/*.log` 定位节点；③ 经堡垒机 `/healthz`、`/readyz` 人工确认，
必要时 `DEPLOY_ALLOW_IRREVERSIBLE` 之外不要跳过门禁，改为在节点上手工 `docker compose up -d` 到 `previous_tag`；
④ 确认健康后调用负载均衡 API 的 attach 把节点挂回，或在 `nodes/{env}.yaml` 里把该节点摘掉再重跑一次部署。

## prod 审批（验收第 4 条）

`deploy.yml` 里 `deploy-prod` 作业声明 `environment: prod`。在仓库 **Settings → Environments → prod**
配置 **Required reviewers**（建议 1–2 名运维负责人，并限制 `main` 分支）后：

* 触发 `workflow_dispatch`（env=prod）→ `guard` 作业先校验输入 → `deploy-prod` 在**执行任何 step 之前**
  停在 `Waiting for approval`，审批通过才开始预检；
* 审批前不会读写 state、不会加锁、不会碰任何节点——脚本侧还有第二道门：`env=prod` 且没有
  `--approved-by` 时 `deploylib.gates.gate_inputs` 直接拒绝（`evidence/prod-approval-gate.log` 有本机实测输出）；
* `test` / `staging` 用同名 Environment（不需要 reviewer）。

> 已在本仓库实测一次：`workflow_dispatch`（env=prod）触发后 `guard` 通过，`deploy-prod` 停在
> **Waiting for approval**，审批前不执行任何 step。运行页
> https://github.com/laisy25/clawhunt-3203-deploy-rollout/actions/runs/47378569983 ，
> 截图见 `evidence/prod-waiting-approval.png`（页面显示 `Status: Waiting`、
> `prod requires an approval to start deploying changes`、作业 `deploy prod` 标注 `prod waiting for review`、
> Deployment protection rules 的 event 为 `requested review`），`gh run view` 输出见
> `evidence/prod-approval-gate.log` 末节。客户仓库只需把审批人换成本方运维负责人。

## 本地验证做了什么（含与生产的差异）

`lab/` 是**验证台**，不参与生产：它用契约相同、依赖不同的方式证明流水线本身是对的。

| 生产 | 本地验证台 | 说明 |
| --- | --- | --- |
| `docker compose pull && up -d` | `lab/node_ctl.py restart`（真的 kill 进程、真的起新进程） | 替换的是一个真实 HTTP 进程，重启期间真的会中断 |
| 真 Redis（部署锁） | `lab/infra.py::RespServer`（RESP 协议子集，真 TCP，跨进程原子） | 两个部署进程真的抢同一把锁 |
| Harbor / Registry v2 | `lab/infra.py::RegistryServer`（v2 manifest 端点，含 401/404 分支） | tag 存在性门禁走的是同一条 HTTP 路径 |
| 云负载均衡 API | `lab/infra.py::LoadBalancer`（真反向代理 + detach/attach） | 摘流后排空，重连期间压测 0 个 5xx |
| 真 PostgreSQL 16 | 本机真 PostgreSQL 16.9（`pg_dump` 备份 + `alembic upgrade head`） | 迁移、备份、revision 巡检都是真的 |
| 真实应用 | `lab/node_app.py`（`/healthz`、检查 PG+Redis 的 `/readyz`、5 个只读接口） | 只读接口与 `smoke.yaml` 一致 |

`lab/run_scenario.py` 三个场景（`evidence/` 里是完整日志）：

1. `rolling`：test 环境 2 台节点 v1→v2，8 并发持续压测 **36 312 次请求、0 个 5xx、0 次连接错误**；
   期间第二次部署被锁拒绝（exit 3，打印持有者）。
2. `health-fail`：新镜像 v3 在第二台的 `/readyz` 返回 503 → 部署在健康门禁停住、未进入冒烟，
   两台自动回滚到 v2 并挂回负载均衡，state 记 `rolled_back`。
3. `prod-gate`：prod 未审批被脚本拒绝（exit 2），并且 prod 不允许 local transport；
   另在真实 GitHub Actions 上触发一次 `env=prod`，`deploy-prod` 停在 Waiting for approval
   （https://github.com/laisy25/clawhunt-3203-deploy-rollout/actions/runs/47378569983 ）。

### 在 docker 可用的环境复跑同一套脚本

1. `docker compose version` 确认 compose v2；Redis 用 `docker run -d --name deploy-redis -p 6379:6379 redis:7`。
2. `LAB_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/deploy_lab LAB_PG_BIN=$(pg_config --bindir) python lab/run_scenario.py`
   跑验证台；或直接把 `DEPLOY_RESTART_CMD` 换成
   `docker compose -f /srv/{node}/compose.yml pull && docker compose -f /srv/{node}/compose.yml up -d`、
   `DEPLOY_TRANSPORT=ssh DEPLOY_SSH_BASTION=...` 对**真容器**跑同一套 `deploy.sh`。
3. 预期输出与 `evidence/rolling-deploy-test.log` 一致：2 台依次重启、压测 5xx=0、第二次部署 exit 3、
   `state/{env}.json` 记录 `previous_tag` 与 `alembic_revision`。

## 已知限制
* 未使用真实 Docker / 真实云负载均衡 / 真实镜像仓库：本机没有 docker 与云账号，`lab/` 用协议等价的替身验证了同一套代码路径；
  生产替换点只有 `DEPLOY_RESTART_CMD`、`DEPLOY_TRANSPORT`、`nodes/*.yaml`。
* `alembic` 迁移树是**替身**（`migrations/` 两张表），用于证明备份前置、revision 巡检与不可逆拦截；生产指向真实应用的迁移目录（`DEPLOY_ALEMBIC_DIR`）。
* prod 审批截图需在客户仓库触发一次（见上）。
* 通知内容是白名单四字段，不含主机名、URL 与日志片段；需要更细信息请看 CI artifact 里的日志文件。
