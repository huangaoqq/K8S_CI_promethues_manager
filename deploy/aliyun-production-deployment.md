# K8S CI Pod 资源分析平台 · 阿里云私网生产部署指南

> 适用版本：Django 6.0.x、迁移 `0008_podrecord_cpu_p95_cores_podrecord_cpu_p99_cores_and_more`
> 编写日期：2026-12-02
> 目标读者：负责部署和运维该平台的 DevOps / SRE
> 部署边界：**只在公司私网内部署，不创建公网 ALB、不绑定 EIP、不暴露公网入口、不需要 ICP 备案。**
> 网络前提：公司已有阿里云 VPC / CEN / 专线 / VPN / 私网 DNS / ACK 等基础设施，本方案在现有私网内增量部署。
>
> 需要按顺序执行时，使用配套的分步操作手册：[aliyun-private-step-by-step.md](aliyun-private-step-by-step.md)（Step 1 ~ Step 30）。

---

## 0. 适用场景与前提

本方案面向以下典型环境：

- 公司已有阿里云 VPC，办公网通过 **CEN、专线、VPN 或智能接入网关** 接入；
- 公司已有私网 DNS（阿里云 PrivateZone、自建 BIND、Windows AD DNS 或其他企业 DNS）；
- 公司已有 ACK 集群，或允许新建一个 ACK 托管集群；
- 公司已有 RDS PostgreSQL、Redis、Prometheus/ARMS、ACR、SLS 等基础服务，可复用；
- 所有访问都来自公司内网、办公网或运维跳板机，**不需要公网访问**。

如果某项前提不成立，按对应章节补齐即可。本文不会要求你新建公网资源。

### 0.1 与上一版（公网+私网双 ALB）的区别

本版本已移除：

- 公网 ALB、EIP、公网带宽；
- 公网域名、公网 DNS、ICP 备案；
- WAF、公网 ACL、公网证书等公网安全配置；
- 双 ALB 架构。

本版本保留并强化：

- **单个私网 ALB**（多可用区高可用）；
- 与公司现有 VPC / CEN / 专线 / VPN 的对接；
- 与公司现有私网 DNS 的对接；
- 私网域名、内网证书、内网访问控制；
- Web/Agent 高可用、RDS/Redis 高可用、备份与故障演练。

---

## 1. 私网架构

```text
        公司办公网 / 运维网 / 其他业务 VPC
                       │
                       │ CEN / 专线 / VPN / 智能接入网关
                       ▼
        ┌──────────────── 现有阿里云 VPC ────────────────┐
        │                                                │
        │   私网 ALB（Intranet，多可用区）                 │
        │            │                                   │
        │            ▼                                   │
        │   Service ci-dashboard:80                      │
        │            │                                   │
        │            ├──▶ Web Pod × 2~3（跨 AZ）          │
        │            │        │                           │
        │            │        ├──▶ RDS PostgreSQL 高可用版 │
        │            │        └──▶ Redis 高可用版          │
        │            │                                   │
        │   Agent Pod × 2（DB 租约选主）                    │
        │            ├──▶ K8s API Server（in-cluster/token）│
        │            ├──▶ Prometheus / ARMS                │
        │            └──▶ RDS / Redis                      │
        │                                                │
        │   私网 DNS：企业 DNS / PrivateZone               │
        │   ci.ops.example.com ──CNAME──▶ 私网 ALB DNS     │
        └────────────────────────────────────────────────┘
```

### 1.1 访问链路

1. 用户在办公网访问 `https://ci.ops.example.com`；
2. 公司 DNS 将域名解析到私网 ALB；
3. 私网 ALB 将流量转发到 Kubernetes Service `ci-dashboard:80`；
4. Service 负载均衡到 Web Pod；
5. Web Pod 查询 RDS、Redis、Prometheus；
6. Agent 独立运行，负责 K8s Watch、采样、采集、水位快照和告警。

### 1.2 高可用设计矩阵

| 组件 | 高可用方式 | 故障切换 | 说明 |
|---|---|---|---|
| Web | 2~3 副本 + 私网 ALB 健康检查 + PDB + 多 AZ 打散 | 秒级 | Session 存在数据库，副本无状态 |
| Agent | 2 副本 + 数据库 Leader 租约 | 最长约 60s + 15s 重试 | Standby 不执行 Watch/采集，接管后重新建 Watch |
| 私网 ALB | 多可用区 | 秒级 | 至少选择 2 个不同 AZ 的 vSwitch |
| RDS PostgreSQL | 高可用版（主备） | 约 30~60s | 切换期间 Web 可能短暂 5xx |
| Redis | 高可用版（主备） | 约 30~60s | 仅缓存，故障时自动降级 |
| 镜像仓库 | ACR 企业版 | 秒级 | 建议使用 VPC 端点 |
| 可用区 | 节点、ALB、RDS 跨 AZ | — | 生产至少 2 AZ，建议 3 AZ |
| 备份 | RDS 自动备份 + PITR | RPO 分钟级 | 迁移/升级前额外做快照 |

> Agent 接管存在一个已知窗口：Leader 失效后，Standby 要等租约过期（默认 60s）才接管。窗口内“创建后又立即删除”的短命 Pod 可能无法进入档案。这是现有架构的固有限制，详见 `PROJECT_FLOW.md`。

### 1.3 本方案不做什么

- 不创建公网 ALB、EIP、NAT 公网入口；
- 不配置公网域名、ICP 备案、公网 WAF；
- 不把 RDS/Redis 暴露到公网；
- 不把平台改造成对外 SaaS 或通用监控平台。

---

## 2. 与公司现有私网对接

### 2.1 选择接入方式

| 场景 | 接入方式 | 需要确认 |
|---|---|---|
| 平台与访问者在同一个 VPC | 直接使用 VPC 内私网 ALB | vSwitch、安全组、DNS |
| 平台与访问者在不同 VPC | CEN 连接 VPC + 路由发布 | CEN 实例、路由表、带宽、网段不冲突 |
| 办公网/IDC 访问 | 专线 / VPN / 智能接入网关 + CEN | 路由、DNS 解析、防火墙策略 |
| 多地域 | CEN 跨地域连接 | 跨地域带宽、延迟、PrivateZone 关联 |

### 2.2 需要向网络/云平台团队确认的信息

| 项目 | 说明 | 示例 |
|---|---|---|
| 现有 VPC | 平台部署到哪个 VPC | `vpc-xxxxxxxx` |
| VPC CIDR | 避免与办公网/其他 VPC 冲突 | `10.0.0.0/16` |
| 可用区 | ACK 节点、ALB vSwitch 所在 AZ | `cn-hangzhou-h/j/k` |
| 现有 ACK | 集群 ID、节点池、命名空间规范 | `c-xxxxxxxx` |
| 现有私网 DNS | 域名区域、解析器、谁有权限加记录 | `ops.example.com` |
| 现有 ALB | 是否要求复用，是否允许新建专用 ALB | `alb-xxxxxxxx` |
| 现有 RDS/Redis | 是否复用，版本、规格、白名单 | `rm-xxxxxxxx` |
| 现有 Prometheus | 地址、认证方式、是否有 KSM | `prometheus.monitoring.svc:9090` |
| 现有 ACR | 实例、命名空间、VPC 端点 | `registry-vpc.cn-hangzhou.aliyuncs.com` |
| 现有 SLS | Project/Logstore | `k8s-log-xxxxxxxx` |
| 安全策略 | 安全组、网络 ACL、防火墙 | 只允许办公网段访问 443 |

### 2.3 网络与安全组

| 安全组 | 入方向 | 出方向 |
|---|---|---|
| ACK 节点/Pod | 来自私网 ALB vSwitch 网段的 8000；来自堡垒机的 22/6443（按需） | 到 RDS 5432、Redis 6379、Prometheus、ACR、DNS |
| 私网 ALB | 来自办公网/VPN/CEN 网段的 443（可加 80 仅用于跳转） | 到 ACK Pod 8000 |
| RDS | 仅 ACK 节点/Pod 网段 5432 | 默认 |
| Redis | 仅 ACK 节点/Pod 网段 6379 | 默认 |
| Prometheus | 仅 ACK 节点/Pod 网段 9090 | 默认 |

关键点：

- 不要给 RDS/Redis 开公网地址；
- 不要使用 `0.0.0.0/0` 作为数据库白名单；
- 如果使用 Terway，ALB 后端可能是 Pod IP，需确保 ALB 到 Pod 网段 8000 可达；
- 如果使用 Flannel/NodePort 模式，按实际后端端口调整安全组；
- 办公网访问私网 ALB 的 443，需要在 CEN/专线/VPN 防火墙和安全组同时放行。

### 2.4 IP 规划

优先复用现有 VPC，不新建大网段。只需为新增资源划分专用 vSwitch：

| 网段 | CIDR 示例 | 可用区 | 用途 |
|---|---|---|---|
| 现有 VPC | `10.0.0.0/16` | — | 公司现有 |
| `vsw-app-a` | `10.0.1.0/24` | AZ-A | ACK 节点/Pod（可复用现有） |
| `vsw-app-b` | `10.0.2.0/24` | AZ-B | ACK 节点/Pod（可复用现有） |
| `vsw-app-c` | `10.0.3.0/24` | AZ-C | ACK 节点/Pod（可复用现有） |
| `vsw-db-a` | `10.0.10.0/24` | AZ-A | RDS/Redis（可复用现有） |
| `vsw-db-b` | `10.0.11.0/24` | AZ-B | RDS/Redis（可复用现有） |
| `vsw-alb-a` | `10.0.20.0/24` | AZ-A | 私网 ALB |
| `vsw-alb-b` | `10.0.21.0/24` | AZ-B | 私网 ALB |

> 如果现有 ACK 已经有节点 vSwitch，优先复用，不要为了本平台新建一套集群网络。私网 ALB 至少需要 2 个不同可用区的 vSwitch。

### 2.5 出网

- 拉取 ACR 镜像：使用 ACR 企业版 **VPC 端点**，不需要公网；
- 如果镜像仓库在公网，需要 NAT 网关或专线出口；生产建议把镜像同步到 ACR；
- Prometheus、RDS、Redis、DNS 均走内网。

---

## 3. 上线前必须修改的默认值

| 项目 | 默认值/行为 | 生产要求 |
|---|---|---|
| `admin` 密码 | 迁移 `0005` 首次创建 `admin / 123`，并设置强制改密 | **首次登录立即改密** |
| `DJANGO_SECRET_KEY` | 内置 dev-only 字符串 | 设置为 50 位以上随机值 |
| `CLUSTER_CREDENTIAL_KEY` | 未设置时从 `DJANGO_SECRET_KEY` 派生并告警 | 设置独立 Fernet key，并异地备份 |
| `DJANGO_DEBUG` | 默认 `true` | 设为 `false` |
| `REDIS_URL` | 未设置时使用进程内缓存 | `DJANGO_DEBUG=false` 时**必须**配置，否则启动失败 |
| `DJANGO_ALLOWED_HOSTS` | 默认 `*` | 显式填写私网域名 |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | 默认空 | 填写 `https://私网域名` |
| `RUN_MIGRATIONS` | 镜像入口默认 `true` | Web/Agent 设为 `false`，迁移用独立 Job |
| `SECURITY.WEBHOOK_ALLOW_PRIVATE` | `false` | 保持 `false`；内网 Webhook 用主机白名单 |

### 3.1 建议补充的 Django 配置

私网 ALB 同样在 443 终止 TLS，然后以 HTTP 转发给 Pod。当前 `ci_dashboard/settings.py` 没有设置代理头，Django 会把请求判断为 HTTP。建议上线前在 `settings.py` 中增加：

```python
# 私网 ALB 会携带 X-Forwarded-Proto: https
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
```

如果不加：

- `SESSION_COOKIE_SECURE=true` 仍然有效，浏览器只会在 HTTPS 下发送 Cookie；
- 但 `request.is_secure()`、绝对 URL、部分 CSRF/重定向行为会认为当前是 HTTP，可能出现登录跳转或回调地址不正确。

如使用长连接数据库，可同时开启：

```python
CONN_HEALTH_CHECKS = True
```

> 如果公司私网确实只使用 HTTP（不建议），必须显式设置 `DJANGO_COOKIE_SECURE=false`，并接受内网明文传输风险。

---

## 4. 资源规划

### 4.1 优先复用现有资源

| 资源 | 复用条件 | 不复用时的动作 |
|---|---|---|
| VPC / vSwitch | 网段不冲突、AZ 满足要求 | 在现有 VPC 新增 vSwitch |
| ACK 集群 | 版本支持 ALB Ingress Controller，节点跨 AZ | 新建 ACK 托管集群 |
| RDS PostgreSQL | 高可用版、版本兼容、连接数足够 | 新建高可用版实例 |
| Redis | 高可用版、VPC 内、可设白名单 | 新建高可用版实例 |
| Prometheus/ARMS | 有 Pod CPU/内存与 KSM 指标 | 新建或补充 KSM |
| ACR | 支持 VPC 端点 | 新建企业版实例 |
| SLS | 有可用 Project/Logstore | 新建 Logstore |
| 私网 ALB | 可复用且不影响其他业务 | 新建专用私网 ALB |

### 4.2 新增资源清单

| 资源 | 数量 | 建议规格 | 备注 |
|---|---|---|---|
| 私网 ALB | 1 | 标准版 | 多 AZ；如公司要求隔离，可按环境各一个 |
| ACK 节点池 | 1 | 3 × `ecs.c7.xlarge`（4C8G） | 跨 3 AZ；至少 2 台 |
| RDS PostgreSQL | 1 | 高可用版，4C8G，ESSD 100G 起 | 同城双 AZ，开启 PITR |
| Redis | 1 | 高可用版，2G~4G | 仅缓存，无需持久化 |
| ACR 企业版 | 1 | 基础实例 | 建议开启 VPC 端点 |
| SLS | 1 | 按量 | 收集 Web/Agent 标准输出 |
| 私网域名/证书 | 1 | ACM 证书或企业内网 CA | 不需要 ICP |
| PrivateZone 或企业 DNS 记录 | 1 | 现有 DNS 优先 | CNAME 指向私网 ALB |

**不需要**：公网 ALB、EIP、NAT 公网入口、WAF、ICP 备案、公网域名。

### 4.3 应用副本建议

| 工作负载 | 副本 | CPU request/limit | 内存 request/limit | 说明 |
|---|---|---|---|---|
| Web | 2（建议 3） | 500m / 1 | 512Mi / 1Gi | Gunicorn 2 worker × 4 thread |
| Agent | 2 | 250m / 1 | 512Mi / 1Gi | 一主一备，Standby 空闲 |

### 4.4 数据库容量估算

- `PodRecord`：每 Pod 约 1~3 KB；
- `PodMetricSeries`：每条曲线默认最多 1200 点，CPU/内存两个数组以 JSON 存储，短生命周期 Pod 通常 2~20 KB；
- 按每天 1000 个 Pod、保留 30 天估算，数据量大致在 **1~3 GB**（含索引/WAL 波动）；
- 建议 RDS 磁盘从 **100 GB** 起，并开启存储自动扩容；
- 如果 CI 规模更大，优先增大 `METRICS_STEP_SECONDS` 或降低 `METRICS_MAX_POINTS` 控制曲线体积。

---

## 5. RDS PostgreSQL

### 5.1 复用现有 RDS

如果公司已有高可用版 PostgreSQL：

1. 确认版本兼容（建议 PostgreSQL 14+，15/16 更佳）；
2. 新建独立数据库 `ci_dashboard` 和账号 `ci_dashboard`，不要复用业务库；
3. 确认 `max_connections` 足够；
4. 将 ACK 节点/Pod 网段加入白名单，或绑定 ACK 安全组；
5. 确认自动备份和 PITR 已开启；
6. 确认维护窗口不会与 CI 高峰冲突。

### 5.2 新建 RDS

1. 购买 **RDS PostgreSQL 高可用版**（建议 PostgreSQL 15/16），同城双可用区；
2. 规格从 4C8G 起，ESSD 100G 起，开启存储自动扩容；
3. 选择与 ACK 相同的 VPC，使用 `vsw-db-a` / `vsw-db-b`；
4. 创建数据库 `ci_dashboard`；
5. 创建高权限账号 `ci_dashboard`，设置强密码；
6. 白名单只允许 ACK 节点/Pod 网段；
7. 开启自动备份，保留 7~30 天，开启 PITR；
8. 生产建议开启 SQL 审计。

### 5.3 参数建议

| 参数 | 建议 |
|---|---|
| `max_connections` | ≥ 200，按副本数调整 |
| `idle_in_transaction_session_timeout` | `60s` |
| `statement_timeout` | `60s`（按查询需求调整） |
| `log_min_duration_statement` | `1000ms` |
| `shared_buffers` | 按 RDS 规格默认值即可 |

### 5.4 连接数估算

Django 使用长连接（`DB_CONN_MAX_AGE=60`）。最坏情况下的连接数约为：

```text
Web 副本数 × Gunicorn worker 数 × 每 worker 线程数
+ Agent 副本数 × Agent 线程数
+ 运维连接
```

例如 3 副本 × 2 worker × 4 thread = 24，再加 Agent 和余量，`max_connections=200` 足够。若后续大幅扩容，建议在应用与 RDS 之间加 PgBouncer。

### 5.5 应用环境变量

```bash
DB_ENGINE=django.db.backends.postgresql
DB_NAME=ci_dashboard
DB_USER=ci_dashboard
DB_PASSWORD=<强密码>
DB_HOST=rm-xxxxxxxx.pg.rds.aliyuncs.com
DB_PORT=5432
DB_CONN_MAX_AGE=60
```

> 当前 `settings.py` 未暴露 `sslmode` 配置。如果 RDS 强制 SSL，需要先在代码中增加数据库 `OPTIONS`，否则先使用 VPC 内网 + 白名单。

---

## 6. Redis

### 6.1 复用现有 Redis

- 确认是高可用版（主备），不是单节点；
- 为平台使用独立 DB index（例如 `/3`），避免与其他业务 key 冲突；
- 将 ACK 网段加入白名单；
- 确认密码、TLS、连接数限制。

### 6.2 新建 Redis

1. 购买 **Redis 高可用版**（主备），2G~4G；
2. 与 ACK 同 VPC，选择 `vsw-db-a` / `vsw-db-b`；
3. 设置密码，白名单只允许 ACK 网段；
4. 不需要持久化，Redis 只作为 Prometheus 查询缓存。

### 6.3 连接串

非 TLS：

```bash
REDIS_URL=redis://:<PASSWORD>@r-xxxxxxxx.redis.rds.aliyuncs.com:6379/3
```

开启 TLS：

```bash
REDIS_URL=rediss://:<PASSWORD>@r-xxxxxxxx.redis.rds.aliyuncs.com:6379/3
```

注意：

- 生产 `DJANGO_DEBUG=false` 时，缺少 `REDIS_URL` 会在启动阶段抛出 `ImproperlyConfigured`；
- Session 存在 PostgreSQL，不在 Redis，所以 Redis 故障不会导致用户掉登录；
- Redis 缓存读写异常会被捕获并降级，通常不会导致请求失败；但共享缓存失效会增加 Prometheus 查询压力，仍应纳入监控。

---

## 7. Prometheus 指标源

### 7.1 复用现有 Prometheus

| 方案 | 优点 | 注意 |
|---|---|---|
| 公司已有中心 Prometheus | 复用、避免重复建设 | 网络打通；配置集群标签；确认 KSM |
| ARMS Prometheus | 托管、免运维 | 确认 HTTP API 地址与认证方式 |
| ACK 自建 Prometheus | 可控 | 需要自己保证高可用和存储 |

本系统的 Prometheus 客户端：

- 使用 `POST /api/v1/query` 和 `/api/v1/query_range`；
- 支持 HTTP Basic Auth（`PROMETHEUS_USERNAME` / `PROMETHEUS_PASSWORD`）；
- **不支持自定义 Bearer Token Header**。

如果 ARMS 或中心 Prometheus 要求 Token Header，需要在中间放一个内网 Nginx/网关做 Header 转换，或改用支持 Basic Auth/无认证的内网端点。

### 7.2 必需指标

| 指标 | 用途 |
|---|---|
| `container_cpu_usage_seconds_total` | Pod CPU 曲线/峰值 |
| `container_memory_working_set_bytes` | Pod 内存曲线/峰值 |
| `kube_pod_container_resource_requests` | 水位：requests |
| `kube_node_status_allocatable` | 水位：节点可分配量 |
| `kube_pod_status_phase` | 水位：Pending/Running 过滤 |

水位功能依赖 **kube-state-metrics（KSM）**。如果公司中心 Prometheus 没有采集 KSM，需要补充；缺失时水位页会提示指标不足。

### 7.3 配置方式

`config.yaml`：

```yaml
PROMETHEUS_URL: "http://prometheus.monitoring.svc:9090"   # 不要带 /api/v1
PROMETHEUS_USERNAME: ""
PROMETHEUS_PASSWORD: ""
PROMETHEUS_TIMEOUT_SECONDS: 30
PROMETHEUS_VERIFY_SSL: true
```

多集群场景：

- 每个集群可以在 Web「集群管理」中配置独立的 `prometheus_url`；
- 如果共用中心 Prometheus，为每个集群配置 `prometheus_cluster_label` 和 `prometheus_cluster_value`，查询会自动追加 matcher；
- 如果没有集群标签，不同集群的数据可能混合，必须避免。

### 7.4 Recording Rules（可选）

安装 `deploy/prometheus-rules.example.yaml` 后，在 `config.yaml` 开启：

```yaml
CLUSTER_WATERMARK:
  RECORDING_RULES:
    ENABLED: true
    CPU_ALL: "ci:cluster_pod_requests:cpu_ratio_all"
    MEMORY_ALL: "ci:cluster_pod_requests:memory_ratio_all"
    CPU_RUNNING: "ci:cluster_pod_requests:cpu_ratio_running"
    MEMORY_RUNNING: "ci:cluster_pod_requests:memory_ratio_running"
    FALLBACK_TO_RAW_KSM: true
```

### 7.5 验证

在 ACK 内启动临时 Pod 验证连通性：

```bash
kubectl -n ci-dashboard run curl-test --rm -it --image=curlimages/curl --restart=Never -- \
  curl -sS "http://prometheus.monitoring.svc:9090/api/v1/query?query=up"
```

> 如果集群无法拉取 Docker Hub 镜像，可改用 ACR 中的 busybox/curl 镜像，或直接在现有 Web Pod 内执行 curl。

---

## 8. 镜像构建与 ACR

### 8.1 构建

```bash
export IMAGE=registry-vpc.cn-hangzhou.aliyuncs.com/<namespace>/ci-pod-dashboard:20261202-1

docker buildx build \
  --platform linux/amd64 \
  -t "$IMAGE" \
  --push .
```

说明：

- `Dockerfile` 使用 `python:3.12-slim`，与当前依赖兼容；
- 构建阶段执行 `collectstatic`，静态文件由 WhiteNoise 提供；
- 不要把 `dashboard.sqlite3`、`.venv`、本地 `config.yaml` 打进生产镜像（检查 `.dockerignore`）。

### 8.2 ACR 配置

1. 复用现有 ACR 企业版实例；
2. 使用 VPC 端点，ACK 节点通过内网拉取；
3. 在 ACK 中配置 ACR 免密拉取，或创建 `imagePullSecret`；
4. 使用不可变 tag（日期/提交号），不要在生产使用 `latest`；
5. 开启镜像扫描。

---

## 9. Kubernetes 基础资源

以下 YAML 是部署骨架，建议按 `00-` 到 `07-` 的顺序组织到 `deploy/aliyun/` 目录中管理。现有 `deploy/app.example.yaml` 可作为基础，但**必须**把 Web 的 `RUN_MIGRATIONS` 改为 `false`，并补充本节提到的探针 Host 头、打散策略等。

### 9.1 Namespace

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: ci-dashboard
```

### 9.2 Secret

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: ci-dashboard-secrets
  namespace: ci-dashboard
type: Opaque
stringData:
  DJANGO_SECRET_KEY: "<50+ 位随机字符串>"
  CLUSTER_CREDENTIAL_KEY: "<Fernet key>"
  DB_NAME: "ci_dashboard"
  DB_USER: "ci_dashboard"
  DB_PASSWORD: "<RDS 密码>"
  REDIS_URL: "redis://:<Redis 密码>@r-xxxxxxxx.redis.rds.aliyuncs.com:6379/3"
```

生成密钥：

```bash
# Django SECRET_KEY
python -c "import secrets; print(secrets.token_urlsafe(64))"

# Fernet key
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

> `CLUSTER_CREDENTIAL_KEY` 必须备份。更换后，数据库中已保存的集群 Token 将无法解密，需要在「集群管理」中重新填写。
>
> 生产建议使用 **KMS 凭据管家 / ACK Secret Manager** 管理，而不是把明文 Secret 提交到 Git。至少应通过 RBAC 限制 Secret 的读取权限。

### 9.3 ConfigMap

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: ci-dashboard-config
  namespace: ci-dashboard
data:
  config.yaml: |
    PROMETHEUS_URL: "http://prometheus.monitoring.svc:9090"
    PROMETHEUS_USERNAME: ""
    PROMETHEUS_PASSWORD: ""
    PROMETHEUS_TIMEOUT_SECONDS: 30
    PROMETHEUS_VERIFY_SSL: true
    CACHE_TTL_SECONDS: 30
    DEFAULT_RETENTION_DAYS: 30
    MAX_RANGE_HOURS: 8760

    K8S_WATCH:
      IN_CLUSTER: true
      KUBECONFIG: ""
      NAMESPACES:
        - "ci-build"
      LABEL_SELECTOR: "env=ci-build"
      PIPELINE_LABEL: "pipeline"
      BUILD_ID_LABEL: "build_id"
      RESYNC_SECONDS: 120
      RECONNECT_SECONDS: 5
      SAMPLE_INTERVAL_SECONDS: 60
      COLLECTION_DELAY_SECONDS: 30
      COLLECTION_END_PAD_SECONDS: 120
      COLLECTION_RETRY_SECONDS: 60
      COLLECTION_MAX_ATTEMPTS: 20
      COLLECTION_BATCH_SIZE: 10
      METRICS_STEP_SECONDS: 30
      METRICS_MAX_POINTS: 1200
      CLEANUP_INTERVAL_SECONDS: 3600

    SECURITY:
      WEBHOOK_ALLOWED_HOSTS: []
      WEBHOOK_ALLOW_PRIVATE: false

    AGENT:
      LEADER_LEASE_SECONDS: 60
      HEARTBEAT_INTERVAL_SECONDS: 15
      LEADER_RETRY_SECONDS: 15

    CLUSTER_WATERMARK:
      STEP_SECONDS: 300
      ALERT_INTERVAL_SECONDS: 300
      ALERT_TIMEOUT_SECONDS: 10
      DAILY_SNAPSHOT: true
      SNAPSHOT_CHECK_INTERVAL_SECONDS: 60
      SNAPSHOT_BACKFILL_DAYS: 2
      RECORDING_RULES:
        ENABLED: false
        CPU_ALL: "ci:cluster_pod_requests:cpu_ratio_all"
        MEMORY_ALL: "ci:cluster_pod_requests:memory_ratio_all"
        CPU_RUNNING: "ci:cluster_pod_requests:cpu_ratio_running"
        MEMORY_RUNNING: "ci:cluster_pod_requests:memory_ratio_running"
        FALLBACK_TO_RAW_KSM: true

    CAPACITY:
      HISTORY_DAYS: 7
      TARGET_HEADROOM_PCT: 25
      NODE_CPU_CORES: 4
      NODE_MEMORY_GIB: 8
      NODE_MAX_PODS: 30
      AZ_COUNT: 3
      ALLOCATABLE_RATIO: 0.9

    QUERY:
      CPU_RATE_WINDOW: "2m"
      DETAIL_MAX_POINTS: 1200
      DETAIL_STEP_MIN_SECONDS: 15
      DETAIL_STEP_MAX_SECONDS: 300

    METRICS:
      CPU_USAGE: container_cpu_usage_seconds_total
      MEMORY_USAGE: container_memory_working_set_bytes
```

说明：

- 集群地址、Token、命名空间、Selector、Prometheus 地址等，生产以 Web「集群管理」中的数据库配置为准；`config.yaml` 中的 `K8S_WATCH` 只用于初始化 `default` 集群；
- Web 每次请求读取配置；本指南使用**目录挂载** `/etc/ci-dashboard`，ConfigMap 更新会由 kubelet 同步（通常 1 分钟内），Web 不需要重启；
- 如果改用 `subPath` 挂载单个文件，ConfigMap 更新**不会**同步到容器，必须重启 Pod 才能生效；
- **Agent 启动时读取配置并建立 watcher，修改采集参数或集群配置后需要重启 Agent，即使 ConfigMap 已经同步。**

### 9.4 RBAC

如果 Agent 与 CI Pod 在同一个 ACK 集群，且只 Watch `ci-build` 命名空间，推荐最小权限：

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ci-pod-agent
  namespace: ci-dashboard
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: ci-pod-reader
  namespace: ci-build
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: ci-pod-agent-reader
  namespace: ci-build
subjects:
  - kind: ServiceAccount
    name: ci-pod-agent
    namespace: ci-dashboard
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: ci-pod-reader
```

如果需要 Watch 多个命名空间，为每个命名空间创建 Role/RoleBinding，或使用 ClusterRole（权限更大，谨慎）。

现有 `deploy/rbac.yaml` 使用 ClusterRole，生产建议改为上述命名空间级 Role。

### 9.5 外部集群凭证（token 模式）

如果 CI Pod 在另一个 K8s 集群，使用 token 模式。在目标集群创建 ServiceAccount、Role、RoleBinding 和长期 Token：

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ci-pod-agent
  namespace: ci-build
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: ci-pod-reader
  namespace: ci-build
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: ci-pod-agent-reader
  namespace: ci-build
subjects:
  - kind: ServiceAccount
    name: ci-pod-agent
    namespace: ci-build
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: ci-pod-reader
---
apiVersion: v1
kind: Secret
metadata:
  name: ci-pod-agent-token
  namespace: ci-build
  annotations:
    kubernetes.io/service-account.name: ci-pod-agent
type: kubernetes.io/service-account-token
```

获取 Token 和 API Server 内网地址：

```bash
kubectl -n ci-build get secret ci-pod-agent-token -o jsonpath='{.data.token}' | base64 -d
kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}'
```

在 Web「集群管理」中填写：

- `auth_mode=token`
- `api_server`：优先使用内网地址
- Bearer Token：粘贴上面的 Token
- `verify_ssl`：按证书情况设置
- `namespaces`：如 `ci-build`
- `label_selector`：如 `env=ci-build`

网络与证书注意：

- Agent 所在 ACK 集群必须能访问目标集群的 API Server 内网地址；跨 VPC 时使用 CEN/专线；
- 当前 Token 模式只支持 `verify_ssl=true/false`，不支持自定义 CA 文件。如果目标集群 API Server 使用私有 CA，需要让容器信任该 CA，或在可信内网中临时使用 `verify_ssl=false`；
- 该 Token 会由 `CLUSTER_CREDENTIAL_KEY` 加密后保存到数据库。Token 轮换/过期后需要在 UI 重新填写，并重启 Agent。

### 9.6 迁移 Job

**迁移必须只执行一次**，不要让多个 Web 副本同时运行 `migrate`。

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: ci-dashboard-migrate-20261202
  namespace: ci-dashboard
spec:
  backoffLimit: 2
  ttlSecondsAfterFinished: 600
  template:
    spec:
      restartPolicy: Never
      containers:
        - name: migrate
          image: registry-vpc.cn-hangzhou.aliyuncs.com/<namespace>/ci-pod-dashboard:20261202-1
          command: ["python", "manage.py", "migrate", "--noinput"]
          envFrom:
            - secretRef:
                name: ci-dashboard-secrets
          env:
            - name: RUN_MIGRATIONS
              value: "false"
            - name: DJANGO_DEBUG
              value: "false"
            - name: DJANGO_SECRET_KEY
              valueFrom:
                secretKeyRef:
                  name: ci-dashboard-secrets
                  key: DJANGO_SECRET_KEY
            - name: CLUSTER_CREDENTIAL_KEY
              valueFrom:
                secretKeyRef:
                  name: ci-dashboard-secrets
                  key: CLUSTER_CREDENTIAL_KEY
            - name: DB_ENGINE
              value: "django.db.backends.postgresql"
            - name: DB_HOST
              value: "rm-xxxxxxxx.pg.rds.aliyuncs.com"
            - name: DB_PORT
              value: "5432"
            - name: REDIS_URL
              valueFrom:
                secretKeyRef:
                  name: ci-dashboard-secrets
                  key: REDIS_URL
          volumeMounts:
            - name: config
              mountPath: /app/config.yaml
              subPath: config.yaml
      volumes:
        - name: config
          configMap:
            name: ci-dashboard-config
```

执行并等待：

```bash
kubectl -n ci-dashboard apply -f deploy/aliyun/04-migrate-job.yaml
kubectl -n ci-dashboard wait --for=condition=complete job/ci-dashboard-migrate-20261202 --timeout=10m
kubectl -n ci-dashboard logs job/ci-dashboard-migrate-20261202
```

> 全新数据库执行迁移后，会自动创建 `admin / 123`（强制改密）和 `default` 集群。请在开放私网 ALB 前完成密码修改。

### 9.7 Web Deployment

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ci-dashboard-web
  namespace: ci-dashboard
spec:
  replicas: 2
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxUnavailable: 0
      maxSurge: 1
  selector:
    matchLabels:
      app: ci-dashboard-web
  template:
    metadata:
      labels:
        app: ci-dashboard-web
    spec:
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: topology.kubernetes.io/zone
          whenUnsatisfiable: ScheduleAnyway
          labelSelector:
            matchLabels:
              app: ci-dashboard-web
        - maxSkew: 1
          topologyKey: kubernetes.io/hostname
          whenUnsatisfiable: ScheduleAnyway
          labelSelector:
            matchLabels:
              app: ci-dashboard-web
      terminationGracePeriodSeconds: 30
      containers:
        - name: web
          image: registry-vpc.cn-hangzhou.aliyuncs.com/<namespace>/ci-pod-dashboard:20261202-1
          imagePullPolicy: IfNotPresent
          ports:
            - name: http
              containerPort: 8000
          envFrom:
            - secretRef:
                name: ci-dashboard-secrets
          env:
            - name: RUN_MIGRATIONS
              value: "false"
            - name: DJANGO_DEBUG
              value: "false"
            - name: DJANGO_COOKIE_SECURE
              value: "true"
            - name: DJANGO_ALLOWED_HOSTS
              value: "ci.ops.example.com"
            - name: DJANGO_CSRF_TRUSTED_ORIGINS
              value: "https://ci.ops.example.com"
            - name: SESSION_COOKIE_AGE
              value: "43200"
            - name: CI_DASHBOARD_CONFIG
              value: "/etc/ci-dashboard/config.yaml"
            - name: DB_ENGINE
              value: "django.db.backends.postgresql"
            - name: DB_HOST
              value: "rm-xxxxxxxx.pg.rds.aliyuncs.com"
            - name: DB_PORT
              value: "5432"
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8000
              httpHeaders:
                - name: Host
                  value: ci.ops.example.com
            initialDelaySeconds: 5
            periodSeconds: 10
            timeoutSeconds: 3
            failureThreshold: 3
          livenessProbe:
            tcpSocket:
              port: 8000
            initialDelaySeconds: 20
            periodSeconds: 20
            timeoutSeconds: 3
            failureThreshold: 3
          resources:
            requests:
              cpu: 500m
              memory: 512Mi
            limits:
              cpu: "1"
              memory: 1Gi
          volumeMounts:
            - name: config
              mountPath: /etc/ci-dashboard
      volumes:
        - name: config
          configMap:
            name: ci-dashboard-config
---
apiVersion: v1
kind: Service
metadata:
  name: ci-dashboard
  namespace: ci-dashboard
spec:
  selector:
    app: ci-dashboard-web
  ports:
    - name: http
      port: 80
      targetPort: 8000
```

**关键说明：**

1. **探针必须带 Host 头**。Django `DEBUG=false` 时会校验 `Host`，kubelet 默认发送 Pod IP，会被 `ALLOWED_HOSTS` 拒绝并返回 400，导致探针一直失败。上面的 readiness `httpHeaders: Host` 与 `DJANGO_ALLOWED_HOSTS` 保持一致。
2. **readiness 用 `/healthz`，liveness 用 TCP**。`/healthz` 会查询数据库，RDS 主备切换时可能短暂 503；如果把它用作 liveness，会导致所有 Web Pod 被同时重启。liveness 只检查进程端口，避免数据库抖动引发重启风暴。
3. `RUN_MIGRATIONS=false`，迁移只由 Job 执行。
4. 使用 `topologySpreadConstraints` 让副本跨 AZ/节点。
5. 如果希望更严格的安全上下文，可增加：

```yaml
securityContext:
  allowPrivilegeEscalation: false
  runAsNonRoot: true
  runAsUser: 10001
  capabilities:
    drop: ["ALL"]
```

> 使用非 root 用户前，请确认镜像内 `/app` 和静态文件对该 UID 可读；必要时在 Dockerfile 中创建用户并 `chown`。

### 9.8 Agent Deployment

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ci-dashboard-agent
  namespace: ci-dashboard
spec:
  replicas: 2
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxUnavailable: 1
      maxSurge: 0
  selector:
    matchLabels:
      app: ci-dashboard-agent
  template:
    metadata:
      labels:
        app: ci-dashboard-agent
    spec:
      serviceAccountName: ci-pod-agent
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: topology.kubernetes.io/zone
          whenUnsatisfiable: ScheduleAnyway
          labelSelector:
            matchLabels:
              app: ci-dashboard-agent
        - maxSkew: 1
          topologyKey: kubernetes.io/hostname
          whenUnsatisfiable: ScheduleAnyway
          labelSelector:
            matchLabels:
              app: ci-dashboard-agent
      containers:
        - name: agent
          image: registry-vpc.cn-hangzhou.aliyuncs.com/<namespace>/ci-pod-dashboard:20261202-1
          imagePullPolicy: IfNotPresent
          command: ["python", "manage.py", "run_agent"]
          envFrom:
            - secretRef:
                name: ci-dashboard-secrets
          env:
            - name: RUN_MIGRATIONS
              value: "false"
            - name: DJANGO_DEBUG
              value: "false"
            - name: DJANGO_ALLOWED_HOSTS
              value: "ci.ops.example.com"
            - name: CI_DASHBOARD_CONFIG
              value: "/etc/ci-dashboard/config.yaml"
            - name: DB_ENGINE
              value: "django.db.backends.postgresql"
            - name: DB_HOST
              value: "rm-xxxxxxxx.pg.rds.aliyuncs.com"
            - name: DB_PORT
              value: "5432"
          resources:
            requests:
              cpu: 250m
              memory: 512Mi
            limits:
              cpu: "1"
              memory: 1Gi
          volumeMounts:
            - name: config
              mountPath: /etc/ci-dashboard
      volumes:
        - name: config
          configMap:
            name: ci-dashboard-config
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: ci-dashboard-web
  namespace: ci-dashboard
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app: ci-dashboard-web
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: ci-dashboard-agent
  namespace: ci-dashboard
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app: ci-dashboard-agent
```

**Agent 说明：**

- 两个副本同时启动，通过 `AgentLease` 数据库租约选出唯一 Leader；
- Standby 不执行 Watch、采样、采集、清理、告警和快照；
- Leader 失效后，Standby 在租约过期后接管；
- Agent 没有 HTTP 端口，建议用租约新鲜度做监控（见第 16 节），而不是 HTTP 探针；
- Agent 滚动更新会触发一次 Leader 切换；`maxUnavailable: 1` 保证同一时间只动一个副本，但仍会有一个租约接管窗口；
- **新增/修改集群后必须重启 Agent**，因为 watcher 只在进程启动时创建：

```bash
kubectl -n ci-dashboard rollout restart deployment/ci-dashboard-agent
```

---

## 10. 私网 ALB 配置

### 10.1 安装 ALB Ingress Controller

如果复用现有 ACK 集群：

1. 进入目标集群；
2. 「运维管理」→「组件管理」；
3. 安装/确认 **ALB Ingress Controller**；
4. 确认集群 RAM 角色具备 ALB 管理权限；
5. 确认：

```bash
kubectl get ingressclass
kubectl get crd albconfigs.alibabacloud.com
```

### 10.2 推荐：新建专用私网 ALB

专用 ALB 与公司其他业务隔离，监听、证书、后端组不会互相影响。

`AlbConfig`：

```yaml
apiVersion: alibabacloud.com/v1
kind: AlbConfig
metadata:
  name: ci-dashboard-intranet
spec:
  config:
    name: ci-dashboard-intranet
    addressType: Intranet
    addressAllocatedMode: Dynamic
    zoneMappings:
      - vSwitchId: vsw-xxxxxxxx-alb-a
      - vSwitchId: vsw-xxxxxxxx-alb-b
```

`IngressClass`：

```yaml
apiVersion: networking.k8s.io/v1
kind: IngressClass
metadata:
  name: alb-ci-intranet
spec:
  controller: ingress.k8s.alibabacloud/alb
  parameters:
    apiGroup: alibabacloud.com
    kind: AlbConfig
    name: ci-dashboard-intranet
```

`Ingress`：

```yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: ci-dashboard-intranet
  namespace: ci-dashboard
  annotations:
    alb.ingress.kubernetes.io/healthcheck-enabled: "true"
    alb.ingress.kubernetes.io/healthcheck-path: "/healthz"
    alb.ingress.kubernetes.io/healthcheck-protocol: "HTTP"
    alb.ingress.kubernetes.io/healthcheck-host: "ci.ops.example.com"
    alb.ingress.kubernetes.io/healthcheck-interval-seconds: "10"
    alb.ingress.kubernetes.io/healthcheck-timeout-seconds: "5"
    alb.ingress.kubernetes.io/healthy-threshold-count: "2"
    alb.ingress.kubernetes.io/unhealthy-threshold-count: "3"
    alb.ingress.kubernetes.io/backend-protocol: "HTTP"
    alb.ingress.kubernetes.io/listen-ports: '[{"HTTP":80},{"HTTPS":443}]'
    alb.ingress.kubernetes.io/ssl-redirect: "true"
    alb.ingress.kubernetes.io/certificate-id: "cert-xxxxxxxx"
    alb.ingress.kubernetes.io/connection-drain-enabled: "true"
    alb.ingress.kubernetes.io/connection-drain-timeout: "30"
spec:
  ingressClassName: alb-ci-intranet
  rules:
    - host: ci.ops.example.com
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: ci-dashboard
                port:
                  number: 80
```

### 10.3 可选：复用公司已有私网 ALB

推荐优先新建**专用私网 ALB**，与公司其他业务隔离。只有在公司强制统一入口、且网络团队确认可以复用时，才考虑以下方式。

如果现有 Kubernetes 集群不是 ACK，ALB Ingress Controller 不可用，可让网络团队创建私网 ALB，后端挂 NodePort，或使用现有 Nginx Ingress + 内网 CLB/ALB。

如果公司要求所有业务统一走一个已有私网 ALB，可选择：

**方式 A：ALB Ingress Controller 复用**

在 Ingress 上增加注解：

```yaml
alb.ingress.kubernetes.io/load-balancer-id: "alb-xxxxxxxx"
```

> 该方式需要当前 ALB Ingress Controller 版本支持，并且监听端口、证书、域名不能与已有业务冲突。上线前先在测试集群验证。

**方式 B：网络团队手工配置后端**

- 将 Service 改为 `NodePort`，或由 ALB 直接挂载 ACK 节点/Pod IP；
- 在现有 ALB 上新增虚拟服务器组和转发规则；
- 健康检查路径 `/healthz`，Host 设置为 `ci.ops.example.com`；
- 证书和监听由网络团队维护。

这种方式耦合较高，Pod IP 变化时需要重新维护后端，**不推荐作为首选**；只有在公司强制统一 ALB 时使用。

### 10.4 健康检查与 Host 头（最容易踩的坑）

本系统 `ALLOWED_HOSTS` 在 `DEBUG=false` 时会严格校验 Host。以下两处都必须发送正确 Host：

1. **Kubernetes 探针**：使用 `httpGet.httpHeaders` 指定 `Host: ci.ops.example.com`；
2. **ALB 健康检查**：使用 `alb.ingress.kubernetes.io/healthcheck-host: ci.ops.example.com`。

否则会出现：

- 探针返回 400，Pod 永远不 Ready；
- ALB 认为后端不健康，返回 502/503。

如果暂时无法配置 Host 头，可把 ALB DNS 名称也加入 `DJANGO_ALLOWED_HOSTS`，但不建议使用 `*`。

另外，`/healthz` 只代表 Web 进程可用，即使 Agent 离线也会返回 200。Agent 健康要通过 `agent_online` 或租约时间单独监控。

### 10.5 TLS 与 HTTP 跳转

- 使用公司内部 CA 或公网 CA 为 `ci.ops.example.com` 签发证书；
- 如果使用 ACM，上传/签发后取得证书 ID，通过 `alb.ingress.kubernetes.io/certificate-id` 绑定；
- `listen-ports` 同时监听 80/443，`ssl-redirect: "true"` 将 HTTP 跳到 HTTPS；
- 确保 `DJANGO_COOKIE_SECURE=true`、`CSRF_TRUSTED_ORIGINS` 使用 `https://`；
- 内网域名不需要 ICP 备案，但如果使用公网 CA，仍需要完成域名验证；
- 如果公司统一使用内部 CA，需要确保办公网终端信任该根证书。

### 10.6 超时与连接 draining

- ALB 默认空闲超时通常为 60s，足够覆盖 Prometheus 30s 查询；
- 如果详情页大范围查询较慢，可适当提高 ALB 监听超时和 Gunicorn `--timeout`；
- 开启 `connection-drain-enabled`，并确保 `terminationGracePeriodSeconds` 不小于 draining 时间；
- Web 滚动更新使用 `maxUnavailable: 0`，避免 ALB 把流量打到正在退出的 Pod。

### 10.7 私网访问控制

虽然不暴露公网，仍建议做最小化访问控制：

- 私网 ALB 安全组只允许办公网/VPN/CEN 网段访问 443；
- 可选：使用 ALB ACL 白名单进一步限制来源 IP；
- 如果公司有零信任网关/堡垒机，优先通过零信任网关访问；
- 不需要 WAF，但如果公司统一要求，可接入内网 WAF；
- 不要把 ALB 安全组开放给整个 `0.0.0.0/0`。

可选 ACL 注解：

```yaml
alb.ingress.kubernetes.io/acl-type: "White"
alb.ingress.kubernetes.io/acl-ids: "acl-xxxxxxxx"
```

---

## 11. 私网域名与 DNS

### 11.1 域名规划

| 项目 | 示例 | 说明 |
|---|---|---|
| 私网域名 | `ci.ops.example.com` | 只在公司私网解析 |
| DNS Zone | `ops.example.com` | 可复用现有私网 Zone |
| 证书 | `ci.ops.example.com` | 内部 CA 或公网 CA |
| ALB 类型 | Intranet | 不绑定 EIP |

不需要公网域名、不需要 ICP 备案。

如果 `ops.example.com` 同时存在公网解析记录，PrivateZone/内网 DNS 中的记录只在内网生效，形成 split-horizon；本方案只新增内网 CNAME，不会改变公网解析。

### 11.2 方式 A：使用阿里云 PrivateZone

适用于访问者所在 VPC 已关联 PrivateZone，或公司 DNS 能转发到 PrivateZone。

1. 进入「云解析 DNS」→「PrivateZone」；
2. 复用或创建 Zone `ops.example.com`；
3. 关联 ACK 所在 VPC；
4. 如果办公网通过 VPN/CEN 接入，关联对应的中转 VPC/业务 VPC；
5. 添加记录：

| 记录类型 | 主机记录 | 记录值 | TTL |
|---|---|---|---|
| CNAME | `ci` | 私网 ALB 的 DNS 名称 | 60 |

### 11.3 方式 B：使用公司现有企业 DNS

如果公司使用自建 BIND、Windows AD DNS 或其他企业 DNS：

1. 在现有 Zone `ops.example.com` 中添加 CNAME：
   - `ci.ops.example.com` → 私网 ALB 的 DNS 名称；
2. 确认企业 DNS 能解析私网 ALB 的 DNS 名称；
3. 如果企业 DNS 无法解析阿里云私网 ALB 域名，需要：
   - 将 `ops.example.com` 或 ALB 所在私有域条件转发到阿里云 PrivateZone 解析器；或
   - 由网络团队在 VPC 内部署 DNS 转发器（CoreDNS/BIND），再让企业 DNS 转发到该转发器；
   - 不建议把 ALB 私网 IP 写死为 A 记录，ALB 地址可能变化。

BIND 条件转发示例（转发到 VPC 内的 DNS 转发器）：

```bind
zone "ops.example.com" {
    type forward;
    forwarders { 10.0.0.53; };
};
```

> 具体转发目标由网络团队提供。阿里云 PrivateZone 提供“解析器”能力，可用于混合云 DNS 互通；如果公司已有解析器，优先复用。

### 11.4 验证

从办公网终端：

```bash
nslookup ci.ops.example.com
curl -vk https://ci.ops.example.com/healthz
```

从 ACK Pod：

```bash
kubectl -n ci-dashboard run dns-test --rm -it --image=busybox:1.36 --restart=Never -- \
  nslookup ci.ops.example.com

kubectl -n ci-dashboard run curl-test --rm -it --image=curlimages/curl --restart=Never -- \
  curl -vk https://ci.ops.example.com/healthz
```

预期：

```json
{"status": "ok", "agent_online": true}
```

### 11.5 获取私网 ALB DNS

在 ACK 控制台查看 ALB 实例，或：

```bash
kubectl -n ci-dashboard get ingress ci-dashboard-intranet -o wide
kubectl get albconfig ci-dashboard-intranet -o yaml
```

在 AlbConfig/ALB 控制台状态中找到 `DNSName`，填入 DNS 的 CNAME。

---

## 12. 应用环境变量与密钥

### 12.1 环境变量清单

| 变量 | 示例 | 必填 | 说明 |
|---|---|---|---|
| `DJANGO_DEBUG` | `false` | 是 | 生产必须 false |
| `DJANGO_SECRET_KEY` | 随机长字符串 | 是 | 不要使用默认值 |
| `DJANGO_ALLOWED_HOSTS` | `ci.ops.example.com` | 是 | 私网域名 |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | `https://ci.ops.example.com` | 是 | 必须带 scheme |
| `DJANGO_COOKIE_SECURE` | `true` | 是 | HTTPS 环境 |
| `SESSION_COOKIE_AGE` | `43200` | 否 | 默认 12 小时 |
| `DB_ENGINE` | `django.db.backends.postgresql` | 是 | 生产不用 SQLite |
| `DB_NAME` | `ci_dashboard` | 是 | |
| `DB_USER` | `ci_dashboard` | 是 | |
| `DB_PASSWORD` | 强密码 | 是 | 放 Secret |
| `DB_HOST` | RDS 内网地址 | 是 | |
| `DB_PORT` | `5432` | 是 | |
| `DB_CONN_MAX_AGE` | `60` | 否 | 长连接秒数 |
| `REDIS_URL` | `redis://...` | 是（DEBUG=false） | 缺失会启动失败 |
| `CLUSTER_CREDENTIAL_KEY` | Fernet key | 是 | 加密集群 Token |
| `CI_DASHBOARD_CONFIG` | `/etc/ci-dashboard/config.yaml` | 是 | Web/Agent 的 ConfigMap 目录挂载路径；迁移 Job 可用 `/app/config.yaml` |
| `RUN_MIGRATIONS` | `false` | 是 | Web/Agent 必须 false；Job 单独迁移 |
| `PROMETHEUS_URL` | `http://...` | 是 | 也可写在 config.yaml；环境变量优先 |
| `CI_DASHBOARD_LOG_LEVEL` | `INFO` | 否 | `pods` logger 级别 |

### 12.2 admin 初始密码处理

全新数据库迁移后会自动创建：

- 用户名：`admin`
- 密码：`123`
- `must_change_password=True`

**必须在开放私网 ALB 前处理。** 推荐流程：

1. 迁移完成后，通过 Web Pod 设置一个临时强密码：

```bash
kubectl -n ci-dashboard exec -it deploy/ci-dashboard-web -- \
  python manage.py changepassword admin
```

2. 首次登录仍会被 `ForcePasswordChangeMiddleware` 强制改密；
3. 改密后创建个人账号，按需授予权限，不要多人共用 admin；
4. 确认 `UserProfile.must_change_password=False` 后再对外提供服务。

如果希望完全避免 `admin/123` 出现在生产库中，可以在首次迁移后立即执行：

```bash
kubectl -n ci-dashboard exec deploy/ci-dashboard-web -- python manage.py shell -c "
from django.contrib.auth.models import User
from pods.models import UserProfile
u = User.objects.get(username='admin')
u.set_password('<强密码>')
u.save()
p = UserProfile.get_or_create_for_user(u)
p.must_change_password = False
p.save()
"
```

然后使用新密码登录。无论采用哪种方式，都不要保留 `123`。

### 12.3 集群 Token 与密钥

- 集群 Token 使用 Fernet 加密后存入数据库；
- `CLUSTER_CREDENTIAL_KEY` 变更后，旧 Token 全部无法解密；
- 将 `CLUSTER_CREDENTIAL_KEY` 和 `DJANGO_SECRET_KEY` 备份到 KMS/密码管理系统；
- 不要把 Secret 写入镜像、ConfigMap 或 Git。

---

## 13. 首次上线 Runbook

按顺序执行：

### 13.1 基础设施确认

- [ ] 现有 VPC、vSwitch、CEN/专线/VPN 可用
- [ ] 办公网到私网 ALB 的 443 已放行
- [ ] 现有 ACK 集群可用，节点跨 AZ；或已新建 ACK
- [ ] RDS PostgreSQL 高可用版可用，数据库/账号就绪
- [ ] Redis 高可用版可用
- [ ] ACR 企业版与 VPC 端点就绪
- [ ] Prometheus/ARMS 地址与指标验证完成
- [ ] 私网 DNS Zone 与 CNAME 权限已确认
- [ ] 内部 CA 或 ACM 证书已准备

### 13.2 部署应用

```bash
# 1. 命名空间
kubectl apply -f deploy/aliyun/00-namespace.yaml

# 2. Secret / ConfigMap / RBAC
kubectl apply -f deploy/aliyun/01-secret.yaml
kubectl apply -f deploy/aliyun/02-configmap.yaml
kubectl apply -f deploy/aliyun/03-rbac.yaml

# 3. 迁移
kubectl apply -f deploy/aliyun/04-migrate-job.yaml
kubectl -n ci-dashboard wait --for=condition=complete job/ci-dashboard-migrate-20261202 --timeout=10m

# 4. 修改 admin 密码
kubectl -n ci-dashboard exec -it deploy/ci-dashboard-web -- python manage.py changepassword admin
# 若 Web 尚未启动，可先 apply Web，再执行；或使用一次性 Job

# 5. Web
kubectl apply -f deploy/aliyun/05-web.yaml
kubectl -n ci-dashboard rollout status deployment/ci-dashboard-web

# 6. Agent
kubectl apply -f deploy/aliyun/06-agent.yaml
kubectl -n ci-dashboard rollout status deployment/ci-dashboard-agent
kubectl -n ci-dashboard logs deploy/ci-dashboard-agent --tail=100
```

Agent 日志中应出现：

```text
Agent acquired leader lease: instance=... host=... pid=...
Kubernetes watchers started for N enabled clusters
CI Pod agent is running as leader ...
```

### 13.3 配置私网 ALB 与 DNS

```bash
kubectl apply -f deploy/aliyun/07-alb-intranet.yaml
```

然后在 PrivateZone 或公司 DNS 完成 CNAME，并验证：

```bash
curl -I https://ci.ops.example.com/login/
```

### 13.4 初始化业务配置

1. 使用 admin 登录私网域名；
2. 完成强制改密；
3. 进入「集群管理」，确认 `default` 集群的：
   - API Server / 认证方式
   - 命名空间
   - Label Selector
   - Prometheus 地址
   - 集群标签
4. 如果 CI Pod 在其他集群，新增集群并填写 Token；
5. 重启 Agent：

```bash
kubectl -n ci-dashboard rollout restart deployment/ci-dashboard-agent
```

6. 进入「用户管理」，创建个人账号并分配：
   - `can_view_dashboard`
   - `can_view_watermark`
   - `can_manage_alerts`
   - `can_manage_retention`
   - `can_manage_categories`
   - 可访问集群
7. 配置告警阈值与 Webhook；
8. 安装 recording rules（可选）。

---

## 14. 验收清单

| 项目 | 验证方式 | 预期 |
|---|---|---|
| 迁移 | `kubectl exec ... showmigrations pods` | 0008 全部 `[X]` |
| Web 副本 | `kubectl get pods -l app=ci-dashboard-web` | 2/2 Running、Ready |
| Agent 副本 | `kubectl get pods -l app=ci-dashboard-agent` | 2/2 Running |
| Agent Leader | Agent 日志 | 出现 leader lease |
| 私网域名 | 办公网 `curl -I https://ci.ops.example.com/login/` | 200 |
| 私网 ALB | 控制台/`kubectl get ingress` | healthy |
| 公网入口 | 任何公网地址访问 | 不可达（符合预期） |
| 登录 | 浏览器 | 可登录，首次强制改密 |
| 权限 | 普通用户登录 | 只能看到授权集群 |
| 汇总 | 首页 | 有 Pod 数据，分类正常 |
| 详情 | 点击 Pod | 曲线、request/limit 参考线正常 |
| 水位-今天 | 水位页 | `data_source=prometheus-live` |
| 水位-历史 | 选择昨天 | `data_source=database` |
| 流水线优化 | 打开 `/pipelines` | 有 P95/P99、建议 request/limit 和可释放容量 |
| 容量规划 | 打开 `/capacity` | 有节点数建议和每日水位快照 |
| 告警 | 配置测试 Webhook | 能收到消息 |
| 日志 | SLS | 能检索 Web/Agent 日志 |
| 监控 | CloudMonitor | ALB/RDS/Redis 告警已配置 |
| 备份 | RDS 控制台 | 自动备份 + PITR 已开启 |
| admin 密码 | 登录 | 不再是 123 |

---

## 15. 高可用演练

建议在上线前和每季度执行：

### 15.1 Web 副本故障

```bash
kubectl -n ci-dashboard delete pod -l app=ci-dashboard-web --field-selector=status.phase=Running
```

观察：

- 私网 ALB 5xx 是否短时出现；
- 新 Pod 是否在 30s 内 Ready；
- 已登录用户是否保持会话（Session 在 DB）。

### 15.2 Agent Leader 故障

```bash
# 找到当前 Leader
kubectl -n ci-dashboard logs deploy/ci-dashboard-agent | grep "acquired leader lease"

# 删除其中一个 Agent Pod
kubectl -n ci-dashboard delete pod -l app=ci-dashboard-agent --field-selector=status.phase=Running
```

观察：

- 另一个副本在租约过期后输出 `Agent acquired leader lease`；
- 页面「Agent 离线」提示是否恢复；
- 水位快照/采集是否继续。

注意：切换窗口内可能漏掉极短命 Pod，这是现有 Watch 架构限制。

### 15.3 RDS 主备切换

在 RDS 控制台执行主备切换（建议维护窗口）：

- Web 可能出现短暂 5xx；
- 等待 RDS 切换完成后，确认应用自动恢复；
- 检查 RDS 连接数是否恢复正常。

### 15.4 Redis 主备切换

- 查询缓存短时不可用，可能出现少量 5xx；
- Session 不受影响；
- 确认切换后 Redis 连接恢复。

### 15.5 可用区故障

- 封禁一个 AZ 的节点，确认 Pod 能迁移到其他 AZ；
- 确认私网 ALB 仍有健康后端；
- 确认 RDS/Redis 主备未同时受影响。

### 15.6 备份恢复演练

- 使用 RDS PITR 恢复到临时实例；
- 用临时实例启动一套 Web；
- 校验 Pod 数量、用户、集群配置、水位快照；
- 演练后删除临时资源。

---

## 16. 监控、日志与告警

### 16.1 日志

- 复用现有 SLS Project/Logstore，或使用 ACK Logtail 收集 `ci-dashboard` 命名空间的标准输出；
- 建议 Logstore 保留 30~90 天；
- 关键日志：
  - `pods.agent`：leader 获取/丢失、watcher 启动、采集异常；
  - `django.request`：4xx/5xx；
  - Gunicorn access log。

### 16.2 CloudMonitor 告警建议

| 对象 | 指标 | 建议阈值 |
|---|---|---|
| 私网 ALB | 5xx 比例 | > 1% 持续 5 分钟 |
| 私网 ALB | 后端不健康数量 | > 0 |
| 私网 ALB | 平均响应时间 | > 2s 持续 5 分钟 |
| RDS | CPU | > 80% 持续 10 分钟 |
| RDS | 连接数 | > 80% max_connections |
| RDS | 磁盘 | > 80% |
| RDS | 主备切换事件 | 任意 |
| Redis | 内存 | > 80% |
| Redis | 连接数 | > 80% |
| ACK | 节点 NotReady | 任意 |
| ACK | Pod 重启次数 | 5 分钟内 > 3 |
| Web | ALB 5xx + 滚动更新失败 | 任意 |

### 16.3 Agent 租约监控

Agent 没有 HTTP 端口，推荐用一个每分钟执行的 CronJob 检查租约，并把结果打到 SLS，再配置关键词告警：

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: ci-agent-lease-check
  namespace: ci-dashboard
spec:
  schedule: "* * * * *"
  successfulJobsHistoryLimit: 1
  failedJobsHistoryLimit: 1
  jobTemplate:
    spec:
      template:
        spec:
          restartPolicy: Never
          containers:
            - name: check
              image: registry-vpc.cn-hangzhou.aliyuncs.com/<namespace>/ci-pod-dashboard:20261202-1
              command:
                - python
                - manage.py
                - shell
                - -c
                - |
                  from django.utils import timezone
                  from pods.models import AgentLease
                  lease = AgentLease.objects.filter(singleton_id=1).first()
                  ok = bool(lease and lease.expires_at and lease.expires_at > timezone.now())
                  print("AGENT_LEASE_OK" if ok else "AGENT_LEASE_STALE")
              envFrom:
                - secretRef:
                    name: ci-dashboard-secrets
              env:
                - name: RUN_MIGRATIONS
                  value: "false"
                - name: DJANGO_DEBUG
                  value: "false"
                - name: DB_ENGINE
                  value: "django.db.backends.postgresql"
                - name: DB_HOST
                  value: "rm-xxxxxxxx.pg.rds.aliyuncs.com"
                - name: DB_PORT
                  value: "5432"
                - name: CI_DASHBOARD_CONFIG
                  value: "/app/config.yaml"
```

在 SLS 中对 `AGENT_LEASE_STALE` 配置关键字告警。

> 该 CronJob 会产生每分钟一次的 Pod 启动开销；如果规模较大，可改为在 SLS 中对 Agent 日志做定时 SQL，或使用外部拨测。

### 16.4 业务告警

平台自身的水位告警通过 `AlertSetting` 配置，Webhook 受 SSRF 防护限制：

- 默认拒绝回环、内网、链路本地和保留地址；只允许普通的 HTTP(S) 地址；
- 内网 Webhook（如 Alertmanager）需要加入 `SECURITY.WEBHOOK_ALLOWED_HOSTS`：

```yaml
SECURITY:
  WEBHOOK_ALLOWED_HOSTS:
    - "alertmanager.monitoring.svc"
  WEBHOOK_ALLOW_PRIVATE: false
```

不要为了省事把 `WEBHOOK_ALLOW_PRIVATE` 设为 `true`。

---

## 17. 备份与恢复

### 17.1 备份对象

| 对象 | 方式 | 频率 | 保留 |
|---|---|---|---|
| PostgreSQL | RDS 自动备份 + PITR | 每日全量 + 日志 | 30 天 |
| 迁移/升级前 | RDS 手动快照 | 每次变更 | 至少 7 天 |
| Secret/ConfigMap | 加密导出到密码管理系统 | 每次变更 | 长期 |
| `CLUSTER_CREDENTIAL_KEY` | KMS/密码管理系统 | 一次生成，异地备份 | 永久（丢失需重填所有 Token） |
| 镜像 | ACR tag | 每次发布 | 至少保留最近 10 个版本 |

Redis 仅缓存，不需要备份。

### 17.2 恢复流程

1. 在 RDS 控制台选择备份或时间点，恢复到**新实例**；
2. 校验新实例数据：用户、集群、PodRecord、WatermarkSnapshot；
3. 更新 Secret 中的 `DB_HOST`；
4. 重启 Web 和 Agent；
5. 验证登录、汇总、详情、水位；
6. 确认无误后再切换 DNS 或删除旧实例。

> 不要直接在原实例上覆盖恢复，除非已经确认可以接受停机。

---

## 18. 升级与回滚

### 18.1 升级流程

```bash
# 1. 构建并推送新镜像
export IMAGE=registry-vpc.cn-hangzhou.aliyuncs.com/<namespace>/ci-pod-dashboard:20261215-1
docker buildx build --platform linux/amd64 -t "$IMAGE" --push .

# 2. 升级前 RDS 快照
# 在 RDS 控制台创建手动快照

# 3. 执行迁移 Job（使用新镜像）
kubectl -n ci-dashboard apply -f deploy/aliyun/04-migrate-job.yaml
kubectl -n ci-dashboard wait --for=condition=complete job/ci-dashboard-migrate-20261215 --timeout=10m

# 4. 更新 Web
kubectl -n ci-dashboard set image deployment/ci-dashboard-web \
  web=$IMAGE
kubectl -n ci-dashboard rollout status deployment/ci-dashboard-web

# 5. 更新 Agent
kubectl -n ci-dashboard set image deployment/ci-dashboard-agent \
  agent=$IMAGE
kubectl -n ci-dashboard rollout status deployment/ci-dashboard-agent
```

### 18.2 回滚

```bash
kubectl -n ci-dashboard rollout undo deployment/ci-dashboard-web
kubectl -n ci-dashboard rollout undo deployment/ci-dashboard-agent
```

注意：

- Django 迁移默认不保证可逆；
- 如果新版本包含破坏性 schema 变更，镜像回滚后可能无法运行；
- 升级前必须做 RDS 快照；
- 推荐使用“扩展-收缩”迁移模式：先加字段/表，发版稳定后再删除旧结构。

### 18.3 集群配置变更

- 新增/修改集群、Token、命名空间、Selector 后：

```bash
kubectl -n ci-dashboard rollout restart deployment/ci-dashboard-agent
```

- 只修改 `config.yaml` 中的采集参数也需要重启 Agent；
- Web 读取配置是每请求加载，通常不需要重启。

---

## 19. 故障排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 办公网无法解析私网域名 | DNS 记录未加、PrivateZone 未关联、企业 DNS 未转发 | 检查 CNAME、VPC 关联、条件转发 |
| 域名解析到 ALB 但连接超时 | 安全组/CEN/专线路由/防火墙未放行 443 | 检查 ALB 安全组、网络 ACL、CEN 路由 |
| Pod 一直不 Ready | 探针 400 `DisallowedHost` | 给探针加 `Host` 头，或调整 `ALLOWED_HOSTS` |
| ALB 502/503 | 后端未 Ready、Service 端口错误、安全组未放行 8000 | 检查 Endpoints、探针、安全组 |
| 登录 403 CSRF | `CSRF_TRUSTED_ORIGINS` 缺失或 scheme 错误 | 配置 `https://私网域名`，确认 `X-Forwarded-Proto` |
| 登录后反复跳登录 | Cookie Secure + 通过 HTTP 访问 | 强制使用 HTTPS；检查证书/跳转 |
| 启动报 `REDIS_URL is required` | `DEBUG=false` 但未配置 Redis | 配置 `REDIS_URL` |
| Redis 连接失败 | 密码/白名单/TLS scheme 错误 | 检查 `redis://` vs `rediss://`、白名单 |
| Agent 离线 | 租约未获取、DB 不通、进程崩溃 | 看 Agent 日志、`AgentLease` 心跳、RDS 连接 |
| Agent 启动后没有 Pod 数据 | 集群未启用、namespace/selector 不匹配、RBAC 不足 | 检查集群配置、`kubectl auth can-i`、Agent 日志 |
| 多集群数据混合 | 中心 Prometheus 缺少 cluster 标签 | 配置 `prometheus_cluster_label/value` 或独立 URL |
| 水位无数据 | KSM 指标缺失、Prometheus 地址错误、recording rule 未安装 | 验证 `kube_pod_container_resource_requests` 等指标 |
| 历史水位缺失 | Agent 未运行、快照未生成、超出保留期 | 检查 `WatermarkSnapshot`、Agent 日志、保留期 |
| Webhook 被拒绝 | SSRF 防护拦截内网地址 | 将主机加入 `WEBHOOK_ALLOWED_HOSTS`，保持 `ALLOW_PRIVATE=false` |
| 静态资源 404 | 镜像未执行 `collectstatic` 或 `staticfiles` 不存在 | 重新构建镜像；确认 WhiteNoise 生效 |
| 数据库连接过多 | 副本/线程过多、`CONN_MAX_AGE` 长 | 降副本、提高 RDS 上限、加 PgBouncer |
| 迁移冲突 | 多个副本同时执行 `migrate` | Web/Agent 设 `RUN_MIGRATIONS=false`，只用 Job |
| 集群 Token 解密失败 | `CLUSTER_CREDENTIAL_KEY` 变更 | 恢复旧 key，或重新填写所有 Token |
| Prometheus 查询超时 | 查询范围过大、Prometheus 负载高 | 缩小范围、提高超时、优化 PromQL |
| 内部证书不受信任 | 终端未安装内部 CA 根证书 | 分发根证书，或改用公网 CA 证书 |

---

## 20. 安全加固清单

- [ ] 修改 `admin/123`，创建个人账号，按最小权限授权
- [ ] `DJANGO_SECRET_KEY`、`CLUSTER_CREDENTIAL_KEY`、数据库/Redis 密码使用强随机值
- [ ] Secret 存 KMS/密码管理系统，不提交 Git
- [ ] 生产 `DJANGO_DEBUG=false`
- [ ] 强制 HTTPS，`DJANGO_COOKIE_SECURE=true`
- [ ] `DJANGO_ALLOWED_HOSTS` 不使用 `*`
- [ ] 私网 ALB 安全组只允许办公网/VPN/CEN 网段
- [ ] 可选：ALB ACL 白名单、公司零信任网关/堡垒机
- [ ] RDS/Redis 不开公网，白名单只放 ACK 网段
- [ ] Agent RBAC 使用命名空间级 Role，避免 ClusterRole 过大
- [ ] Webhook 保持 `WEBHOOK_ALLOW_PRIVATE=false`，使用主机白名单
- [ ] 镜像扫描，禁止 `latest`
- [ ] 容器非 root、关闭 privilege escalation（确认镜像权限后启用）
- [ ] 开启 SLS 日志审计、ALB 访问日志、RDS SQL 审计
- [ ] RDS 自动备份 + PITR，定期恢复演练
- [ ] `CLUSTER_CREDENTIAL_KEY` 异地备份
- [ ] 内部 CA 根证书分发与更新机制

---

## 21. 附录：推荐文件组织

```text
deploy/
├── app.example.yaml                  # 现有通用示例（需按本文调整）
├── prometheus-rules.example.yaml     # 水位 recording rules
├── rbac.yaml                         # 现有 ClusterRole 示例
├── aliyun-production-deployment.md   # 本文（私网架构与完整 YAML）
├── aliyun-private-step-by-step.md    # 分步操作手册
└── aliyun/                           # 建议新增的生产清单
    ├── 00-namespace.yaml
    ├── 01-secret.yaml
    ├── 02-configmap.yaml
    ├── 03-rbac.yaml
    ├── 04-migrate-job.yaml
    ├── 05-web.yaml
    ├── 06-agent.yaml
    ├── 07-alb-intranet.yaml
    └── 08-agent-lease-check.yaml      # 可选：Agent 租约监控
```

### 21.1 快速自检命令

```bash
# 迁移状态
kubectl -n ci-dashboard exec deploy/ci-dashboard-web -- \
  python manage.py showmigrations pods

# Django 检查
kubectl -n ci-dashboard exec deploy/ci-dashboard-web -- \
  python manage.py check

# Web 日志
kubectl -n ci-dashboard logs deploy/ci-dashboard-web --tail=100

# Agent 日志
kubectl -n ci-dashboard logs deploy/ci-dashboard-agent --tail=100

# Agent 租约
kubectl -n ci-dashboard exec deploy/ci-dashboard-web -- python manage.py shell -c "
from django.utils import timezone
from pods.models import AgentLease
l = AgentLease.objects.filter(singleton_id=1).first()
print('expires_at=', l.expires_at if l else None)
print('online=', bool(l and l.expires_at and l.expires_at > timezone.now()))
"

# 健康检查
kubectl -n ci-dashboard run curl-test --rm -it --image=curlimages/curl --restart=Never -- \
  curl -sS https://ci.ops.example.com/healthz
```

### 21.2 与现有文档的关系

- `README.md`：本地开发、功能说明、通用 Docker/K8s 部署；
- `PROJECT_FLOW.md`：运行时流程、状态机、线程模型、故障处理；
- 本文：阿里云**私网**生产架构、现有 VPC/DNS 对接、私网 ALB、RDS/Redis 高可用、上线 Runbook。

如果本文与代码行为不一致，以代码为准；发现差异后应同步更新本文。

---

## 22. 交付检查表（Go/No-Go）

上线前逐项确认，全部为“是”才允许开放办公网访问：

- [ ] 现有 VPC/CEN/专线/VPN 路由和防火墙已放行 443
- [ ] 私网域名解析在办公网和 Pod 内均验证通过
- [ ] 内部 CA 根证书已分发，或使用受信任的 ACM 证书
- [ ] 私网 ALB 多 AZ、后端健康
- [ ] RDS 高可用版、自动备份、PITR 已开启
- [ ] Redis 高可用版、白名单已配置
- [ ] Web 至少 2 副本，跨 AZ
- [ ] Agent 至少 2 副本，Leader 租约正常
- [ ] 迁移 Job 成功，`showmigrations` 到 0008
- [ ] admin 密码已修改，强制改密流程验证通过
- [ ] 探针与 ALB 健康检查均携带正确 Host
- [ ] `DJANGO_ALLOWED_HOSTS` / `CSRF_TRUSTED_ORIGINS` 包含私网域名
- [ ] `REDIS_URL` 已配置，`DEBUG=false` 启动正常
- [ ] Prometheus 指标验证通过，水位今天/历史均可查
- [ ] 告警 Webhook 测试通过
- [ ] SLS 日志可检索，CloudMonitor 告警已配置
- [ ] Agent 租约告警已配置
- [ ] 完成一次 Web/Agent 故障演练
- [ ] 完成一次 RDS 备份恢复演练
- [ ] 确认没有任何公网 ALB/EIP/公网域名暴露
