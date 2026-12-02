# K8S CI Pod 资源分析看板 · 项目流程详细介绍

> 本文基于当前仓库实现编写，重点说明运行时数据流、Agent 线程模型、Pod 状态机、Prometheus 采集、数据库留存、Web 查询、部署和故障处理。
>
> 快速上手和配置字段见 [README.md](README.md)，核心配置见 [config.yaml](config.yaml)。

## 0. 一页总结

一句话概括：

> **Kubernetes Watch 负责回答“Pod 是谁、什么时候存在、limit 是多少”，Prometheus 负责回答“实际用了多少 CPU/Memory”，Agent 负责在 Pod 结束后补齐全生命周期数据，数据库负责留存，Web 只读展示历史数据；运行中 Pod 的详情是唯一需要实时查询 Prometheus 的例外。**

整体链路：

```text
K8s API Server Watch
        │
        ▼
run_agent ── 生命周期 / 标签 / limit ──► PodRecord
        │
        ├── 运行中采样 ───────────────► 峰值 / 当前值 / A-B-C
        │
        └── 结束后采集 ── Prometheus ──► 全生命周期峰值 / P95 / P99 / 失败原因

Django Web ──► PodRecord ──────────────────► 汇总页 / 详情页元数据
          └──► Prometheus（PromQL）────────► 详情页曲线
                    │
                    └── Redis / LocMem Cache（按 Pod + 时间窗口缓存）

run_agent ──► 按保留时间清理 PodRecord
```

核心设计决策：

1. **不把 Watch 当监控指标源**：Watch 没有 CPU/Memory 使用值，实际使用必须来自 Prometheus。
2. **不让用户打开页面才触发全量采集**：已完成 Pod 由 Agent 自动采集，汇总页只读数据库。
3. **不保存原始 Watch 事件流**：只按 Pod UID 维护最新状态，避免事件表无限膨胀。
4. **数据库不保存完整曲线**：只保存 Pod 删除后无法补查的元数据（峰值、P95/P99、生命周期、request/limit 等）。详情页按需查 Prometheus，并缓存到 Redis/LocMem。
5. **详情页按状态选择查询窗口**：运行中查询实时窗口并 30s 自动刷新；已结束查询 `created_at → finished_at` 历史窗口，已结束曲线可缓存更久。
6. **Agent Leader 租约**：多副本通过数据库租约选出一个 Leader，避免重复 Watch、重复采集和重复 Prometheus 查询。
7. **分类可配置**：默认 A/B/C 只是初始数据，用户可创建自己的阈值、优先级和兜底规则。
8. **集群调度水位独立成页**：按全部 Pod（Pending + Running）requests / Node allocatable 周期采样；单日看周期点，多日看每天 Max / Avg，并支持图表阈值高亮和后台 Webhook 告警。

---

## 1. 项目目标与边界

### 1.1 业务背景

- K8S 集群作为 CI 构建集群，存在 400+ 条 CI 流水线。
- 每次构建动态创建临时 Pod，Pod 生命周期通常很短。
- 需要识别：
  - 资源紧张：实际使用接近 limit，存在 OOM / CPU throttling / 构建超时风险。
  - 资源浪费：CPU 和 Memory 峰值都远低于 limit，可以下调 requests/limits。
  - 普通：介于两者之间。
- 需要保留历史数据，便于跨天分析资源调优，而不是只依赖 Prometheus 当前保留期。

### 1.2 项目目标

1. Pod 生命周期、标签、流水线、limit 记录准确。
2. 已完成 Pod 自动计算全生命周期 CPU/Memory 峰值，并按可配置分类规则判定。
3. 数据默认保留 30 天，网页可调整。
4. 运行中 Pod 可查看实时曲线，结束后可查看完整历史曲线。
5. Web 汇总页不因用户刷新而对 Prometheus 造成全量查询压力。
6. 支持 K8s Watch 断线、Agent 重启、Prometheus 短暂不可用等常见故障。

### 1.3 非目标

- 不依赖 Grafana。
- 不做通用监控平台，只关注 CI Pod 资源水位。
- 不保存每个 Watch 事件的完整历史。
- 不实现多 Agent 协同采集。
- 不做多租户和细粒度用户权限（认证交给 Ingress/Gateway）。

---

## 2. 总体架构

### 2.1 组件拓扑

```mermaid
flowchart LR
    subgraph K8S["Kubernetes Cluster"]
        API["K8s API Server"]
        PROM["Prometheus"]
        WEB["Django Web\n(1..N replicas)"]
        AGENT["run_agent\n(1 replica)"]
        DB[("Database\nSQLite / PostgreSQL")]
        CACHE[("Redis / LocMem Cache")]
    end

    BROWSER["Browser"]

    API -- "list/watch Pods" --> AGENT
    PROM -- "query / query_range\nCPU & Memory" --> AGENT
    AGENT -- "PodRecord\npeaks / percentiles / lifecycle\nretention cleanup" --> DB

    BROWSER -- "HTTP" --> WEB
    WEB -- "读元数据" --> DB
    WEB -- "详情页 PromQL" --> PROM
    WEB -- "曲线缓存" --> CACHE
```

### 2.2 组件职责

| 组件 | 职责 | 是否常驻 | 关键状态 |
| --- | --- | --- | --- |
| K8s API Server | 提供 Pod 的 Watch/List 数据 | 集群组件 | Pod 生命周期、labels、limits、phase |
| Prometheus | 提供 CPU/Memory 时序数据 | 集群组件 | cAdvisor 指标、保留期 |
| `run_agent` | Watch Pod、采样运行中峰值、采集已完成 Pod、清理过期数据 | 是，租约选主 | `PodRecord` |
| Django Web | 页面、汇总 API、详情 API、保留设置 API | 是，可多副本 | 只读主流程 |
| Database | 生命周期、峰值、P95/P99、request/limit、保留设置 | 是 | 元数据历史数据源 |
| Redis / LocMem | 详情页 Prometheus 曲线缓存 | 是（生产 Redis） | 按 Pod + 时间窗口缓存 |
| Browser | 展示看板，触发用户查询和设置 | 否 | 页面状态 |

### 2.3 为什么是“Watch + Prometheus + DB”三件套

| 数据 | 来源 | 原因 |
| --- | --- | --- |
| Pod 是否存在、创建/结束时间 | K8s Watch/List | API Server 是 Pod 生命周期权威来源 |
| 流水线标签、namespace | K8s Pod metadata | 不依赖 KSM label allowlist |
| CPU/Memory limit | K8s Pod spec | 比 KSM limit 指标更直接、更准确 |
| CPU/Memory 实际使用 | Prometheus | Watch 不提供 usage |
| 历史峰值和曲线 | Database | 不依赖 Prometheus 长时间保留 |
| 运行中实时曲线 | Prometheus 实时查询 | 需要秒级数据，不适合完全等结束后再查 |

### 2.4 Web 和 Agent 为什么分开

- Web 是请求驱动、可水平扩展的。
- Agent 是事件驱动、同一时刻必须只有一个 Leader 的。
- 两者共享同一个数据库。
- Web 不启动 Watch，也不会因为用户刷新页面而执行全量 Prometheus 查询。
- Agent 独立重启不会影响页面访问；Agent 停机期间的历史数据仍能查看。

生产部署建议：

- Web：Deployment，1..N 副本。
- Agent：Deployment，**固定 1 副本**。
- DB：PostgreSQL。
- 两者使用同一个镜像，通过不同 command 启动：
  - Web：`gunicorn ci_dashboard.wsgi:application`
  - Agent：`python manage.py run_agent`

---

## 3. 数据模型

### 3.1 实体关系

```mermaid
erDiagram
    DashboardSetting {
        int singleton_id PK
        int retention_days
        datetime updated_at
    }

    Cluster {
        int id PK
        string name
        string auth_mode
        string api_server
        string prometheus_url
        bool enabled
    }

    PodRecord {
        int id PK
        int cluster_id FK
        string uid
        string namespace
        string name
        string pipeline
        datetime created_at
        datetime finished_at
        string status
        string collection_status
        float cpu_request_cores
        bigint memory_request_bytes
        float cpu_peak_cores
        bigint memory_peak_bytes
        float cpu_peak_pct
        float memory_peak_pct
        float cpu_p95_cores
        float cpu_p99_cores
        bigint memory_p95_bytes
        bigint memory_p99_bytes
        datetime scheduled_at
        float pending_seconds
        string termination_reason
        int exit_code
        int restart_count
        bool oom_killed
        bool evicted
        string category
    }

    UserProfile {
        int id PK
        int user_id FK
        bool can_view_dashboard
        bool can_view_watermark
        bool must_change_password
        float pipeline_cpu_max_pct
        float pipeline_cpu_min_pct
        float pipeline_cpu_suggested_pct
        float pipeline_memory_max_pct
        float pipeline_memory_min_pct
        float pipeline_memory_suggested_pct
    }

    AlertSetting {
        int id PK
        int cluster_id FK
        bool enabled
        string webhook_url
    }

    WatermarkSnapshot {
        int id PK
        int cluster_id FK
        date date
        json payload
    }

    WatermarkSample {
        int id PK
        int cluster_id FK
        datetime sampled_at
        float cpu_pct
        float memory_pct
        string metric_style
    }

    LLMSetting {
        int singleton_id PK
        string active_provider
        string deepseek_base_url
        text deepseek_api_key_encrypted
        string deepseek_model
        int deepseek_timeout_seconds
        string qwen_base_url
        text qwen_api_key_encrypted
        string qwen_model
        int qwen_timeout_seconds
    }

    CapacityAnalysis {
        int id PK
        int cluster_id FK
        string status
        string provider
        string model
        int snapshot_count
        text result
        text error
        datetime created_at
    }

    Cluster ||--o{ PodRecord : "watched pods"
    Cluster ||--o| AlertSetting : "per-cluster alert"
    Cluster ||--o{ WatermarkSnapshot : "daily watermark"
    Cluster ||--o{ WatermarkSample : "periodic watermark"
    Cluster ||--o{ CapacityAnalysis : "LLM capacity analyses"
    Cluster }o--o{ UserProfile : "allowed_clusters"
```

### 3.2 `PodRecord`：一个 Pod UID 一行

`PodRecord` 是看板的主表。核心字段分为以下几组：

| 分组 | 字段 | 说明 |
| --- | --- | --- |
| 身份 | `cluster`、`uid`、`namespace`、`name` | `(cluster, uid)` 唯一，跨集群同名/同 UID 不冲突 |
| 业务 | `pipeline`、`build_id`、`labels`、`node_name` | 流水线 / Build ID 来自 Pod label |
| Spec | `container_summary` | 每个容器的 image/request/limit 摘要 |
| 资源 | `cpu_request_cores`、`memory_request_bytes` | 从容器 request 汇总 |
| 资源 | `cpu_limit_cores`、`memory_limit_bytes` | 从容器 limit 汇总 |
| 生命周期 | `created_at`、`started_at`、`finished_at`、`last_seen_at`、`phase` | 来自 K8s Pod 对象 |
| 状态 | `status` | `running` / `finished` |
| limit | `cpu_limit_cores`、`memory_limit_bytes` | 从 Pod spec 汇总 |
| 峰值 | `cpu_peak_cores`、`memory_peak_bytes` | 实际峰值 |
| 百分比 | `cpu_peak_pct`、`memory_peak_pct` | 峰值 / limit |
| 当前值 | `last_cpu_cores`、`last_memory_bytes`、`last_sampled_at` | 运行中采样结果 |
| 分类 | `category` | 分类 key（默认 A/B/C，可由用户自定义） |
| 采集 | `collection_status`、`collection_attempts`、`collection_error`、`collection_warning`、`next_collection_at`、`collected_at` | 完成后的异步采集状态 |

关键索引：

- `(namespace, name, created_at)`：详情页查找和同名 Pod 处理。
- `(status, category)`：看板按状态/分类筛选。
- `(collection_status, next_collection_at)`：后台采集队列扫描。

### 3.3 时序曲线不落库

数据库只保存 Pod 删除后无法再从 Prometheus 补查的元数据：

- Pod 名称、namespace、集群、pipeline / build 标签
- 创建/结束时间、request / limit
- CPU / Memory 全生命周期峰值、P95 / P99、样本数
- 终止原因、exit code、重启次数、OOMKilled / Evicted、Pending 时长

完整 CPU/Memory 曲线由详情 API 在用户打开页面时通过 PromQL 从 Prometheus 获取：

- 运行中 Pod 缓存 `CACHE_TTL_SECONDS`（默认 30s）
- 已结束 Pod 缓存 `QUERY.DETAIL_CACHE_TTL_SECONDS`（默认 600s）
- 缓存后端在设置 `REDIS_URL` 时为 Redis，本地 DEBUG 为 LocMem
- 缓存 key 包含集群、Pod UID、起止时间、步长和配置指纹

已结束 Pod 超出 Prometheus 保留期后，曲线不可恢复；峰值、P95/P99、分类和生命周期信息仍从数据库展示。

### 3.4 `DashboardSetting`：单例设置

`DashboardSetting` 只保留一行：

- `singleton_id = 1`
- `retention_days`：默认 30，范围 1~3650
- `updated_at`

`get_solo()` 会在第一次访问时创建默认行，之后网页设置的保留天数以数据库为准。

### 3.5 分类与告警设置

- `ResourceCategory`：用户自定义分类规则。
  - `key` / `name`
  - `cpu_threshold_pct` / `memory_threshold_pct`
  - `operator`：`gte` / `lt`
  - `logic`：`any` / `all`
  - `priority` / `color` / `is_fallback`
- `AlertSetting`：单例集群水位告警配置。
  - 开关、CPU/Memory 阈值
  - Webhook URL、Content-Type、重复间隔、消息模板
  - 最近告警状态、时间、指标、值和错误
  - 水位详情页不再提供「告警设置」入口，告警配置通过 API 或数据库维护
- `WatermarkSample`：Agent 周期写入的全 Pod 水位采样点。
  - `cluster`、`sampled_at`、`cpu_pct`、`memory_pct`、`metric_style`
  - `(cluster, sampled_at)` 唯一
- `Cluster.watermark_sample_interval_seconds`：每集群采样周期，默认 600s，最小 60s。
- `Cluster.watermark_cpu_threshold_pct` / `watermark_memory_threshold_pct`：图表阈值，仅用于曲线高亮。
- `AgentLease`：Agent 单例租约与心跳。
  - `instance_id`、`hostname`、`pid`
  - `heartbeat_at`、`expires_at`
  - Web 通过它判断 Agent 在线/离线

### 3.6 为什么使用 Pod UID 而不是 Pod 名称

- Pod 名称在 namespace 内可能因为重建被复用。
- UID 是 Pod 的唯一身份。
- Watch 的 ADDED/MODIFIED/DELETED 事件都以 UID 幂等更新。
- 详情链接带 `uid` 参数，避免同名 Pod 歧义。

---

## 4. 状态机

### 4.1 Pod 生命周期状态

```mermaid
stateDiagram-v2
    [*] --> RUNNING: Watch ADDED / LIST running
    RUNNING --> FINISHED: phase Succeeded/Failed
    RUNNING --> FINISHED: Watch DELETED
    RUNNING --> FINISHED: reconcile 发现 Pod 消失
    FINISHED --> FINISHED: 重复终态事件 / 旧事件不回退
```

规则：

- `phase in {Succeeded, Failed}` → `finished`。
- Watch 收到 `DELETED` → `finished`。
- 周期性 reconcile 发现数据库里 `running` 的 Pod 已不在 API 列表 → `finished`。
- 已 `finished` 的记录收到延迟到达的旧 `MODIFIED` 事件时，**不会回退为 running**。
- 已采集完成的记录收到重复终态事件时，**不会重置采集状态**。

### 4.2 采集状态

```mermaid
stateDiagram-v2
    [*] --> COLLECTION_RUNNING: Pod 刚创建
    COLLECTION_RUNNING --> PENDING: Pod 结束并设置延迟
    PENDING --> COLLECTING: Collector 抢占任务
    COLLECTING --> COLLECTED: Prometheus 有可用数据
    COLLECTING --> ERROR: 查询失败 / 暂无数据
    ERROR --> COLLECTING: 到达 next_collection_at 后重试
    ERROR --> ERROR: attempts >= max，永久失败
    COLLECTED --> [*]: 超过保留期删除
```

说明：

- `collection_status=running` 表示 Pod 仍在运行，走实时采样，不需要完成采集。
- `pending`：已结束，等待延迟后采集。
- `collecting`：已被 Collector 抢占，正在查询 Prometheus。
- `collected`：全生命周期数据已入库。
- `error`：上次失败；如果 `next_collection_at` 不为空则继续重试，为空表示达到最大次数、永久失败。

API 对前端暴露的 `data_status` 是采集状态的友好映射：

| `collection_status` | 条件 | `data_status` |
| --- | --- | --- |
| `running` | Pod 运行中 | `running` |
| `collected` | 已完成采集 | `collected` |
| `pending` / `collecting` | 等待/正在采集 | `collecting` |
| `error` | 还有下一次重试 | `retrying` |
| `error` | 无下一次重试 | `error` |

### 4.3 时间语义

- `created_at`：Pod metadata 创建时间。
- `started_at`：Pod status.start_time，缺省用创建时间。
- `finished_at`：
  - 正常终态：取容器 termination.finishedAt 的最大值。
  - 删除事件：退化为 deletionTimestamp 或当前时间。
  - reconcile 发现消失：使用当前时间，存在一定近似。
- `last_seen_at`：最近一次 Watch/List 看到该 Pod 的时间。
- 运行中 Pod 的 `ended_at` 为空，前端显示“运行中”。
- 已完成 Pod 的详情页展示全生命周期 `created_at → finished_at`。

---

## 5. 一个 Pod 的完整时间线

以一条典型的 CI 构建 Pod 为例：

```text
T+00:00   Pod 创建
          K8s Watch ADDED
          → PodRecord 创建，status=running，collection_status=running

T+00:05   Watch MODIFIED，记录 labels/phase/limit/last_seen
          → 更新 PodRecord

T+01:00   running-sampler 运行
          → 查询当前 CPU/Memory，更新 peak 和 last_* 字段

T+05:00   Pod 进入 Succeeded
          K8s Watch MODIFIED
          → status=finished
          → finished_at=容器 termination 时间
          → collection_status=pending
          → next_collection_at = now + 30s

T+05:30   finished-collector 扫描到 due
          → collection_status=collecting

T+05:30   Prometheus query_range
          → 查询 [created_at, finished_at + 120s]
          → 降采样、裁剪到生命周期
          → 计算全生命周期峰值、P95/P99 和当前分类
          → 写入 PodRecord（不保存完整曲线）
          → collection_status=collected

T+05:31   用户刷新首页
          → 汇总页从 PodRecord 读取
          → 已结束 Pod 显示全生命周期精确峰值

T+05:32   用户打开详情页
          → 从 PodRecord 读取元数据
          → 通过 PromQL 查询 Prometheus 曲线
          → 结果写入 Redis / LocMem（按 Pod + 时间窗口）

T+30d     保留期清理
          → 删除 PodRecord
```

运行中用户点进详情时走另一条路径：

```text
用户点击运行中 Pod
→ Web /api/pod_detail
→ 识别 status=running
→ 实时 Prometheus query_range（从 Pod 创建/所选起点到 now）
→ 返回 source=prometheus-live
→ 详情页每 30s 自动刷新
```

---

## 6. Agent 启动与线程模型

入口：[pods/management/commands/run_agent.py](pods/management/commands/run_agent.py)

### 6.1 启动流程

```text
1. 加载 config.yaml
2. 检查数据库表是否已迁移
3. 注册 SIGTERM/SIGINT
4. 如果 --once：
     reset_stale_collections()
     sample_running_pods()
     process_due_collections()
     cleanup_retention()
     退出
5. 校验 Kubernetes 客户端配置
6. 按 namespace 启动 PodWatcher
7. reset_stale_collections()
8. 启动 running-sampler 线程
9. 启动 finished-collector 线程
10. 启动 retention-cleanup 线程
11. 主线程每 5s 检查 watcher 是否存活
```

### 6.2 线程/循环列表

| 名称 | 数量 | 周期 | 作用 |
| --- | --- | --- | --- |
| PodWatcher | 每个 namespace 一个；NAMESPACES 为空时 1 个全集群 | watch 流 timeout=RESYNC_SECONDS，流结束后 reconcile | Watch Pod 事件 |
| running-sampler | 1 | `SAMPLE_INTERVAL_SECONDS`，默认 60s | 采样运行中 Pod 当前值并更新峰值 |
| finished-collector | 1 | 固定 15s 扫描一次 | 处理到期的已完成采集任务 |
| retention-cleanup | 1 | `CLEANUP_INTERVAL_SECONDS`，默认 3600s | 删除超保留期数据 |
| watermark-alert | 1 | `CLUSTER_WATERMARK.ALERT_INTERVAL_SECONDS`，默认 300s | 检查当前集群水位并发送 Webhook 告警 |
| main monitor | 主线程 | 5s | 续租 Leader lease、更新心跳、发现 watcher 异常退出时停止 Agent |

### 6.3 启动与关闭语义

- Agent 是常驻进程，Daemon 线程随主线程退出。
- 如果任意 watcher 线程死亡，主线程会设置 `stop_event`，让整个 Agent 停止，由 Kubernetes 重新拉起。
- `--no-watch`：不启动 Watch，只运行采样/采集/清理，适合本地调试。
- `--no-sampler` / `--no-collector` / `--no-cleanup`：分别关闭对应循环。
- `--once`：不启动 Watch，只跑一轮采样、采集、清理。

### 6.4 Agent Leader 租约

- `AgentLease` 表保存当前 Leader、心跳和过期时间。
- 启动时竞争数据库租约，未获得租约的副本保持 Standby，不启动 Watch/采集/告警。
- Leader 主线程按周期续约；进程崩溃或续约失败后，租约过期，其他副本可接管。
- 仍建议只运行 1~2 个 Agent 副本：一个 Leader，一个 Standby；避免不必要的重复资源。

---

## 7. K8s Watch 流程

实现：[pods/k8s_watcher.py](pods/k8s_watcher.py)

### 7.1 Watch 范围

由配置决定：

```yaml
K8S_WATCH:
  NAMESPACES: ["ci-build"]
  LABEL_SELECTOR: "env=ci-build"
```

- `NAMESPACES` 有值：每个 namespace 一个 `PodWatcher`，调用 `list_namespaced_pod`。
- `NAMESPACES` 为空：一个全 namespace watcher，调用 `list_pod_for_all_namespaces`。
- `LABEL_SELECTOR` 是 K8s 原生 label selector，例如 `env=ci-build`。
- 注意：不是 KSM 的 `label_env="..."` 形式。
- RBAC 只需要 Pod 的 `get/list/watch`。

### 7.2 单次 Watch 循环

```text
while not stop:
    load kube client
    reconcile()          # 先做一次全量 List
    watch()              # 建立 watch stream
    # stream 结束/异常后回到 while 重连
```

`watch()` 结束后会再次 `reconcile()`，用来补齐断线期间漏掉的事件。

### 7.3 Pod 解析

`parse_pod_object()` 把 K8s `V1Pod` 转成内部字段：

- `metadata.uid / name / namespace`
- `metadata.labels`
- `metadata.creation_timestamp`
- `metadata.deletion_timestamp`
- `spec.node_name`
- `spec.containers[].resources.requests/limits`
- `status.phase`
- `status.start_time`
- `status.container_statuses[].state.terminated.finished_at`
- `status.init_container_statuses[]` 的终止时间

### 7.4 limit 计算

从 Pod spec 读取，不依赖 kube-state-metrics：

- CPU：所有普通容器 `resources.limits.cpu` 求和，单位 cores。
- Memory：所有普通容器 `resources.limits.memory` 求和，单位 bytes。
- **只有所有普通容器都声明了对应 limit 时**，才形成 Pod 级 limit。
- 如果某个 sidecar 没写 limit，则 Pod 级该资源返回 `None`，看板显示 `N/A`，避免把部分容器的 limit 当成整个 Pod 的上限。

### 7.5 事件处理与幂等

`apply_pod_event()` 在数据库事务中执行：

1. 按 `uid` 查记录并 `select_for_update`。
2. 刷新 metadata、labels、container summary、limit、phase、时间字段。
3. 根据事件判断 running / finished。
4. 已结束记录不被旧 running 事件回退。
5. 已采集记录不被重复终态事件重置。
6. 首次结束：
   - `status=finished`
   - `collection_status=pending`
   - `next_collection_at=now+COLLECTION_DELAY_SECONDS`

### 7.6 Watch 断线与 reconcile

- watch 流有 `timeout_seconds=RESYNC_SECONDS`，到期后结束并重新 List。
- 单次 List 会：
  - 对当前 Pod 全部执行一次 `apply_pod_event(event_type="LIST")`
  - 收集当前 UID 集合
  - 把数据库中该 namespace 下 `running` 但本次 List 未出现的记录标记为 `finished`
  - 给这些记录安排完成采集
- 这解决了大多数“watch 断开期间漏掉 DELETED 事件”的问题。

### 7.7 Delete 事件

- `event_type == DELETED` → 直接按 finished 处理。
- 如果 Pod 处于 deletionTimestamp 但仍 Running，不立即结束；等正式 DELETED 或下一次 reconcile。

---

## 8. 运行中 Pod 峰值采样

实现：`sample_running_pods()`，[pods/collector.py](pods/collector.py)

### 8.1 触发

`running-sampler` 线程每 `SAMPLE_INTERVAL_SECONDS`（默认 60s）执行一次。

### 8.2 查询方式

先取出所有 `status=running` 的 PodRecord，收集它们涉及的 namespace，然后执行两个聚合即时查询：

```promql
sum by (namespace, pod) (
  rate(container_cpu_usage_seconds_total{
    container!="POD",
    container!="",
    pod!="",
    namespace=~"^(?:ci-build|...)$"
  }[2m])
)
```

```promql
sum by (namespace, pod) (
  container_memory_working_set_bytes{
    container!="POD",
    container!="",
    pod!="",
    namespace=~"^(?:ci-build|...)$"
  }
)
```

结果在 Python 里按 `(namespace, pod)` 过滤，只更新数据库里处于 running 的记录。

### 8.3 更新字段

对每个匹配的 Pod：

- `cpu_peak_cores = max(旧峰值, 当前 CPU)`
- `memory_peak_bytes = max(旧峰值, 当前 Memory)`
- `last_cpu_cores` / `last_memory_bytes`
- `cpu_peak_pct` / `memory_peak_pct`
- `category`
- `last_sampled_at`

**注意**：运行中峰值是每 60s 采样的近似值，可能漏掉两次采样之间的短时尖峰。Pod 结束后会从 Prometheus 重新计算全生命周期精确峰值。

### 8.4 为什么不在数据库保存曲线

- 曲线体积随 Pod 数量和生命周期增长，写入与存储成本高。
- 详情页本来就是按需查看；直接查 Prometheus 更简单，也避免数据库成为时序库。
- 已结束 Pod 的曲线在 Prometheus 保留期内仍可查询，结果按 Pod + 时间窗口缓存到 Redis/LocMem。
- 数据库只保留峰值、P95/P99、分类和生命周期等 Pod 删除后无法补查的元数据。

---

## 9. 已完成 Pod 采集

实现：`collect_finished_pod()` 和 `process_due_collections()`，[pods/collector.py](pods/collector.py)

### 9.1 进入采集队列的时机

以下任一条件发生：

1. Watch 看到 Pod `phase=Succeeded/Failed`。
2. Watch 看到 `DELETED`。
3. reconcile 发现数据库 running 记录已不在 API 中。
4. 上一次采集失败后到达重试时间。

结束事件会设置：

```text
status = finished
collection_status = pending
next_collection_at = now + COLLECTION_DELAY_SECONDS (默认 30s)
```

延迟的目的是等待 Prometheus 完成最后一次 scrape，避免刚结束时查询不到尾部数据。

### 9.2 Collector 扫描

`finished-collector` 每 15s 扫描一次：

```text
status = finished
collection_status in (pending, error)
collection_attempts < COLLECTION_MAX_ATTEMPTS
next_collection_at <= now 或 为空
order by next_collection_at, created_at
limit COLLECTION_BATCH_SIZE (默认 10)
```

### 9.3 抢占任务

对每个候选记录：

- 条件更新 `collection_status in (pending,error)` → `collecting`
- 记录 `collection_started_at`
- 清空 `collection_error`
- 只有条件更新成功的进程才继续查询 Prometheus

这样即使出现重复扫描，也不会正常地重复采集同一任务。

### 9.4 查询全生命周期

时间范围：

```text
start = PodRecord.created_at
end   = PodRecord.finished_at + COLLECTION_END_PAD_SECONDS
        (finished_at 缺失时用 last_seen_at)
```

查询：

- CPU：`sum by(namespace,pod)(rate(container_cpu_usage_seconds_total{...}[2m]))`
- Memory：`sum by(namespace,pod)(container_memory_working_set_bytes{...})`
- 都使用 `/api/v1/query_range`
- 步长：`max(METRICS_STEP_SECONDS, ceil(duration / METRICS_MAX_POINTS))`
- 查询结束后再裁剪到 `[created_at, finished_at]`，避免尾部 padding 点进入最终曲线

### 9.5 计算与入库

1. 解析第一条非空时序。
2. 如果 CPU 和内存都为空 → 抛出可重试错误。
3. 计算峰值：
   - `cpu_peak = max(本次采集峰值, 运行中采样峰值)`
   - `memory_peak = max(本次采集峰值, 运行中采样峰值)`
4. 计算 P95 / P99 和样本数。
5. 用 Pod spec limit 计算百分比。
6. 根据当前自定义分类规则判定。
7. 写入 `PodRecord`：
   - peak / pct / P95 / P99 / sample_count
   - `category`、`last_*`、`collected_at`、`pending_seconds`
   - `collection_status=collected`
   - 清空 error / next_collection_at
   - 不写入完整时序曲线

### 9.6 重试与永久失败

失败时：

```text
collection_attempts += 1
collection_status = error
collection_error = 错误信息
next_collection_at = now + min(
  3600,
  COLLECTION_RETRY_SECONDS * 2^(attempts-1) 的 1~8 倍
)
```

- 达到 `COLLECTION_MAX_ATTEMPTS` 后：
  - `collection_status=error`
  - `next_collection_at=NULL`
  - 看板显示“采集失败”，不再自动重试。
- Agent 启动时或每次采集扫描前，会重置超过 900s 仍停留在 `collecting` 的记录，防止 Agent 崩溃后任务永久卡住。

---

## 10. 数据保留流程

实现：`cleanup_retention()`，[pods/collector.py](pods/collector.py)

### 10.1 保留设置

- 默认值来自 `DEFAULT_RETENTION_DAYS`，默认 30 天。
- 数据库中的 `DashboardSetting.retention_days` 优先。
- 网页右上角“保留 N 天”可修改。
- 范围 1~3650 天。

### 10.2 两个层面的生效

**查询层面（立即生效）**

汇总页和详情页查询都会计算：

```text
retention_cutoff = now - retention_days
visible_floor = max(query_start, retention_cutoff)
```

- 已完成 Pod：只有 `finished_at >= visible_floor` 才返回。
- 运行中 Pod：始终可见，不受保留期删除。
- 详情页也应用同样过滤，所以修改保留时间后刷新页面，超出保留期的历史记录立即消失。

**物理删除层面（后台周期）**

`retention-cleanup` 线程每 `CLEANUP_INTERVAL_SECONDS`（默认 3600s）执行：

```text
删除 status=finished 且 finished_at < now - retention_days 的 PodRecord
删除 date < local_today - retention_days 的 WatermarkSnapshot
删除 sampled_at < local_today - retention_days 的 WatermarkSample
删除 created_at < now - retention_days 的 CapacityAnalysis
```

- 清理对所有集群统一生效。
- 曲线不存储在数据库中；Prometheus 保留期外的曲线无法恢复。
- 运行中 Pod 不会被删除，避免活跃 Pod 被 Watch 反复重建。
- 保留设置从数据库读取，因此网页修改后不需要重启 Agent 就能在下一轮清理生效。

### 10.3 存储策略

- 数据库只保存 Pod 删除后无法补查的元数据：request/limit、峰值、P95/P99、生命周期、水位快照和周期采样。
- 完整时序曲线按需查询 Prometheus，并缓存到 Redis/LocMem。
- 保留期外的 Pod/水位/大模型分析记录由 Agent 定期物理删除。

---

## 11. 首页汇总流程

实现：`get_pod_summary()`，[pods/services.py](pods/services.py)

### 11.1 用户触发

首页数据只在以下情况请求：

- 首次打开页面。
- 点击最近 1h / 6h / 24h。
- 应用自定义时间范围。
- 点击“刷新数据”。

首页没有自动轮询。后台 Agent 仍会持续更新数据库，但页面需要用户刷新或重新选择时间范围才会看到新数据。

### 11.2 时间范围校验

- `start`/`end` 支持 Unix 秒，也兼容毫秒。
- 必须 `end > start`。
- 范围不能超过 `MAX_RANGE_HOURS`，默认 8760 小时（1 年）。
- 时间戳统一转换为 UTC aware datetime。

### 11.3 数据库查询条件

```sql
-- 伪 SQL
SELECT *
FROM pod_record
WHERE created_at <= :end
  AND (
       status = 'running'
       OR finished_at >= :visible_floor
       OR (finished_at IS NULL AND last_seen_at >= :visible_floor)
  )
```

`visible_floor = max(start, now - retention_days)`。

含义：

- 查询范围与 Pod 生命周期有交集就展示。
- 运行中 Pod 始终展示。
- 超出保留期的已完成 Pod 不返回。

### 11.4 分类和排序

对每条记录：

1. 用存储的 peak 和 limit 重新计算百分比。
2. 用 `classify_pod()` 按当前分类规则重新计算并分组。
3. 组装前端字段。
4. 按类别分组：
   - A：按最高比例降序。
   - B：按最高比例升序（越浪费越靠前）。
   - C：按流水线、Pod 名称排序。

### 11.5 data_status

每个 Pod 额外返回：

- `status`: `running` / `finished`
- `data_status`: `running` / `collecting` / `collected` / `retrying` / `error`
- `last_sampled_at`
- `uid`

前端根据 `data_status` 显示“采集中 / 重试中 / 采集失败”。

### 11.6 warnings

首页可能返回以下 warning：

- 查询起始时间早于保留期。
- 有已完成 Pod 正在采集。
- 有已完成 Pod 采集失败/等待重试。
- 有运行中 Pod 还没有采到峰值。
- 数据库中没有记录（可能 Agent 未启动或过滤条件错误）。

### 11.7 首页不查 Prometheus

这是本方案的核心优化：

- 已完成 Pod 的峰值、分类都来自数据库。
- 运行中 Pod 的峰值来自后台采样。
- 首页 API 不调用 Prometheus，因此几百个 Pod、多个用户刷新不会产生 Prometheus 全量查询风暴。

---

## 12. 详情页流程

实现：`get_pod_detail()`，[pods/services.py](pods/services.py)

### 12.1 查找记录

根据：

- `pod_name`（必填）
- `namespace`（可选）
- `uid`（可选，推荐）
- `start` / `end`

按 UID 和保留期过滤。

同名 Pod 处理：

- 如果没传 namespace 且匹配到多个 namespace，返回二义性错误。
- 如果 Pod 名称被重建，优先选择与时间范围重叠的最新记录。
- 首页生成的详情链接会带 `uid`，避免歧义。

### 12.2 已结束 Pod

流程：

1. 使用记录生命周期的 `created_at → finished_at` 作为图表范围，忽略前端传入的范围（详情页展示全生命周期）。
2. 从数据库读取 Pod 元数据、峰值、P95/P99 和生命周期字段。
3. 通过 PromQL 查询 Prometheus 的 CPU/Memory 曲线。
4. 曲线结果写入 Django Cache（生产 Redis，本地 LocMem），缓存 key 包含集群、UID、起止时间、步长和配置指纹。
5. `source = prometheus-history`。
6. 如果 Prometheus 已无数据（超出保留期），返回空曲线并提示；峰值、P95/P99 等元数据仍展示。
7. 如果采集状态是 pending/collecting/error，附加相应 warning。

已结束详情不会每 30s 自动刷新。

### 12.3 运行中 Pod

流程：

1. 图表范围：
   - `start = max(created_at, 请求 start)`
   - `end = min(请求 end, now)`
   - 如果 end <= start，则 end=now。
2. 实时调用 Prometheus `/api/v1/query_range`：
   - CPU usage
   - Memory usage
   - 步长由详情步长规则计算。
3. `source = prometheus-live`。
4. 返回 `live_refresh_seconds=30`。
5. 前端每 30s 自动刷新，并更新 URL 的 end 时间。
6. 如果 Prometheus 查询失败，返回空曲线 + warning，而不是直接 500；页面上仍能看到 Pod 基础信息。

### 12.4 峰值展示

详情返回的峰值：

```text
peak = max(曲线最大值, PodRecord 已保存峰值)
```

这样即使当前图表窗口没有覆盖到历史最高点，也能保留运行中已采样到的峰值。

### 12.5 数据来源标记

| source | 含义 | 前端展示 |
| --- | --- | --- |
| `prometheus-history` | 已完成 Pod，查询 Prometheus 历史窗口并缓存 | 历史曲线 · Prometheus · Redis 缓存 |
| `prometheus-live` | 运行中 Pod，实时查询 | 实时 · Prometheus |

---

## 13. 保留设置流程

实现：[pods/services.py](pods/services.py)、[pods/views.py](pods/views.py)

### 13.1 页面入口

- 首页右上角“保留 N 天”按钮。
- 弹窗输入 1~3650 的整数。
- 支持 30 天默认值。

### 13.2 API

- `GET /api/settings`
- `POST /api/settings`

POST：

```json
{ "retention_days": 30 }
```

需要 CSRF Token。首页通过 `ensure_csrf_cookie` 设置 cookie，并在 `<meta name="csrf-token">` 中提供 token，前端 POST 时放 `X-CSRFToken` 请求头。

### 13.3 校验与保存

- 必须是 1~3650 的整数。
- 保存到 `DashboardSetting` 单例行。
- 保存成功后：
  - Web 查询立即按新保留期隐藏超期历史 Pod。
  - 后台清理线程在下一轮清理时物理删除。

### 13.4 为什么清理不立即执行

- 清理可能涉及大量 delete，不应阻塞 Web 请求。
- 当前实现将物理删除交给后台固定周期任务。
- 读取侧已经按新保留期过滤，所以用户不会看到旧的超期数据。

---

## 14. 分类规则与指标计算

实现：[pods/metrics.py](pods/metrics.py)

### 14.1 百分比

```text
CPU%    = CPU 峰值 / CPU limit * 100
Memory% = Memory 峰值 / Memory limit * 100
```

### 14.2 分类规则（默认 + 自定义）

数据迁移会创建三个默认分类：

| 类别 | 条件 | 优先级 | 兜底 |
| --- | --- | --- | --- |
| A 资源紧张 | CPU% ≥ 95 **或** Memory% ≥ 95 | 10 | 否 |
| B 资源浪费 | CPU% < 60 **且** Memory% < 60 | 20 | 否 |
| C 普通 | 无条件 | 999 | 是 |

用户可以在首页右上角「分类规则」中创建、编辑、删除分类。每条规则包含：

- CPU / Memory 阈值，可只配置其中一个
- 比较方式：`>=` 或 `<`
- 匹配逻辑：任一资源 / 全部资源
- 优先级、颜色、是否兜底

评估时按优先级遍历非兜底规则，第一条匹配即停止；没有命中时使用兜底规则；没有兜底则进入「未分类」。分类规则在 Web 读库时重新计算，因此修改规则会影响历史 Pod 的展示分类，但不会删除任何数据。

### 14.3 已结束 vs 运行中

| Pod 状态 | 峰值含义 |
| --- | --- |
| 已结束 | 完成后从 Prometheus 全生命周期曲线计算的精确峰值 |
| 运行中 | 每 60s 采样并取 max 的“截至当前”近似峰值 |

运行中结束以后，完成采集会覆盖/校准为全生命周期峰值。

### 14.4 limit 规则

- 来自 Pod spec，而不是 kube-state-metrics。
- CPU：所有普通容器 limits.cpu 求和。
- Memory：所有普通容器 limits.memory 求和。
- 只有所有普通容器都声明了对应资源 limit 才有效。
- 如果任一容器缺失该资源 limit → Pod 级 limit = None → 比例 N/A。
- CPU 单位是核；Memory 原始值是 bytes，前端自动转 KiB/MiB/GiB/TiB。

### 14.5 PromQL

CPU：

```promql
sum by (namespace, pod) (
  rate(container_cpu_usage_seconds_total{
    container!="POD",
    container!="",
    pod!="",
    namespace="ci-build",
    pod="build-xxx"
  }[2m])
)
```

Memory：

```promql
sum by (namespace, pod) (
  container_memory_working_set_bytes{
    container!="POD",
    container!="",
    pod!="",
    namespace="ci-build",
    pod="build-xxx"
  }
)
```

排除 `container="POD"` 和空 container，避免 pause 容器影响。

运行中采样会把 `namespace` 换成一组运行中 Pod 涉及的 namespace 正则，再在 Python 侧过滤到数据库中的 `(namespace, pod)` 集合。

---

### 14.6 集群调度水位与告警

实现：[pods/watermark.py](pods/watermark.py)

口径：

```text
CPU%    = 全部 Pod（Pending + Running）CPU requests 总和 / 节点 CPU allocatable 总和 * 100
Memory% = 全部 Pod（Pending + Running）Memory requests 总和 / 节点 Memory allocatable 总和 * 100
```

PromQL 优先使用新版 KSM 指标：

```promql
kube_pod_container_resource_requests{resource="cpu"}
kube_pod_container_resource_requests{resource="memory"}
kube_node_status_allocatable{resource="cpu"}
kube_node_status_allocatable{resource="memory"}
```

旧版 `*_cpu_cores` / `*_memory_bytes` 指标会在新版查询为空时自动回退。

水位查询使用 Pod 状态过滤：

- 全部 Pod：`kube_pod_status_phase{phase=~"Pending|Running"}`
- Running Pod：`kube_pod_status_phase{phase="Running"}`

Web `/cluster` 页面同时保留两组曲线：

- 全部 Pod（Pending + Running）：告警口径，叠加阈值参考线
- Running Pod：用于与实际运行负载对比

Agent 的 `watermark-alert` 线程按 `ALERT_INTERVAL_SECONDS` 查询**全部 Pod** 的当前水位：

1. 读取 `AlertSetting`，未启用则跳过。
2. 当前 CPU/Memory 任一达到阈值即触发。
3. 从正常变为触发、或持续触发且超过重复间隔时，POST 到配置的 Webhook。
4. 发送成功记录 `last_alert_at / last_state / last_alert_metric`。
5. 恢复正常后清除告警状态；不发送单独的恢复通知。
6. 消息模板支持 `{time}`、`{date}`、`{triggered}`、`{cpu}`、`{memory}`、阈值和 `{metric}` / `{value}` 占位符。

告警配置存储在数据库，通过页面配置。Webhook URL 由 Agent 服务端请求，生产上应限制为可信地址。

## 15. 缓存、并发与性能

### 15.1 缓存

- `CACHE_TTL_SECONDS` 默认 30s。
- 缓存的是 **Prometheus HTTP 查询结果**。
- 使用 Django LocMemCache，进程内缓存。
- Web 多 worker 时每个 worker 各有独立缓存。
- 首页汇总不缓存 API 响应，直接读数据库；数据库写入后立即可见。
- 运行中详情每次请求会按当前时间查询，时间变化会自然绕过旧 key。
- 已结束详情读数据库，不查 Prometheus。

### 15.2 并发

- `apply_pod_event()` 使用事务 + `select_for_update`。
- Collector 使用条件更新抢占任务：
  - `pending/error` → `collecting`
  - 条件更新失败则不处理。
- 运行中采样使用 `bulk_update` 批量更新。
- SQLite 默认开启 WAL + busy_timeout（见 `pods/apps.py`），但生产多进程仍建议 PostgreSQL。

### 15.3 查询负载

| 场景 | Prometheus 查询 |
| --- | --- |
| 首页 | 0 次 |
| 已结束详情 | 2 次 query_range（CPU/Memory；缓存命中时 0 次） |
| 运行中详情 | 2 次 query_range（30s 缓存内重复请求为 0 次） |
| 运行中采样一轮 | 2 次即时聚合查询 |
| 单个完成采集 | 2 次 query_range（只计算峰值/P95/P99，不保存曲线） |
| 采集批量 | 最多 `COLLECTION_BATCH_SIZE` 个 Pod/轮，每 Pod 2 次查询 |

### 15.4 数据量控制

- 运行中不逐点入库。
- 已完成曲线降采样。
- 每条曲线最多 1200 点。
- 过期数据按保留期删除。
- 原始 Watch 事件不落库。

---

## 16. API 与错误处理

### 16.1 页面

| 路径 | 说明 |
| --- | --- |
| `/` | 分类汇总看板；“生成流水线规格优化清单”从此处弹窗发起 |
| `/pod/<pod_name>` | Pod 详情页，推荐带 `uid`、`namespace`、`start`、`end` 查询参数 |
| `/pipeline-specs` | 按用户规则生成 Pod 级流水线规格优化清单，支持下载 Excel |
| `/pipeline-specs/export` | 导出当前筛选条件下的 `.xlsx` 优化清单 |
| `/pipelines` | 保留的 P95/P99 流水线资源优化报表 |
| `/pipeline` | 单条流水线 P95/P99 Pod 明细 |
| `/capacity` | 仅展示大模型容量分析；同一天优先读取 Redis 结论，数据库分析作为历史回退 |
| `/cluster` | 集群调度水位页面，支持单日 / 日期范围、采样周期和图表阈值 |

### 16.2 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/pod_summary?start=&end=` | 数据库汇总 |
| GET | `/api/pod_detail?pod_name=&namespace=&uid=&start=&end=` | 已完成读库 / 运行中实时 |
| GET | `/api/settings` | 读取保留设置 |
| POST | `/api/settings` | 修改保留天数，需要 CSRF |
| GET/POST | `/api/categories` | 分类列表 / 创建分类 |
| PUT/DELETE | `/api/categories/<id>` | 修改 / 删除分类 |
| GET/POST | `/api/pipeline_optimization_rule` | 读取 / 保存当前用户的流水线规格优化规则 |
| GET | `/api/capacity_llm_settings` | 读取 DeepSeek / 千问 URL、模型、超时和 API Key 掩码 |
| POST | `/api/capacity_llm_analysis?cluster_id=` | 保存所选提供商配置、读取全部水位快照并调用大模型 |
| GET | `/api/cluster_watermark?start_date=&end_date=` | 单日周期采样曲线或日期范围日 Max / Avg 曲线 |
| GET/POST | `/api/watermark_sample_settings` | 读取 / 修改每集群采样周期和图表阈值 |
| GET/POST | `/api/alert_settings` | 读取 / 修改 Watermark 告警设置（不再由水位页提供入口） |
| GET | `/healthz` | 公开健康检查与 Agent 在线状态 |

### 16.3 响应约定

成功：

```json
{ "success": true, "data": { } }
```

失败：

```json
{
  "success": false,
  "error": {
    "code": "invalid_range",
    "message": "面向用户的错误信息",
    "detail": "可选技术细节"
  }
}
```

常见错误码：

- `invalid_range`：时间参数错误/范围过大。
- `invalid_pod` / `ambiguous_pod`：Pod 参数缺失或同名。
- `prometheus_unavailable`：Prometheus 连接失败。
- `prometheus_query_failed`：PromQL/Prometheus 查询失败。
- `config_error`：配置错误。
- `invalid_retention`：保留天数非法。
- `internal_error`：未预期错误。

### 16.4 错误处理原则

- 可预期错误转换为友好 JSON。
- 已完成详情查询 Prometheus 失败时尽量降级为 warning + 空图，而不是整页失败。
- 首页不依赖 Prometheus，因此 Prometheus 故障不影响历史汇总。
- Agent 的失败写日志和采集状态，不把异常抛给 Web。

---

## 17. 故障处理矩阵

| 故障 | 检测 | 当前行为 | 恢复方式 |
| --- | --- | --- | --- |
| K8s API 不可达/403 | watcher 异常捕获 | 记录日志，按 RECONNECT_SECONDS 重连 | 修复 RBAC/网络后自动重连 |
| Watch 断线 | 流超时/异常 | 重新 List reconcile，补齐漏事件 | 自动 |
| Watch 漏 DELETED | 周期 reconcile | 数据库 running 但 API 不存在 → finished + 采集 | 自动 |
| Agent 崩溃 | 进程退出 | 由 K8s 拉起；启动时重置 stale collecting | 自动 |
| 采集时 Agent 崩溃 | 记录停留 collecting | 900s 后重置为 pending | 自动 |
| Prometheus 不可用 | 请求异常 | 首页不受影响；运行详情 warning；完成采集进入重试 | Prometheus 恢复后重试 |
| Prometheus 无 Pod 数据 | 曲线为空 | 完成采集重试；达到上限后 error | 检查指标/scrape/时间范围 |
| 缺失 limit | Pod spec 无完整 limit | 比例 N/A，Category C | 修正 Pod 资源声明 |
| 数据库未迁移 | Agent 启动检查 | Agent 报错退出 | 执行 migrate |
| SQLite 多进程/多 Pod | 部署配置 | 不建议；数据不共享 | 换 PostgreSQL |
| 重复终态事件 | UID + 状态检查 | 不回退、不重置已采集数据 | 自动 |
| 旧 running 事件迟到 | 状态检查 | 不回退已 finished 记录 | 自动 |
| 保留设置修改 | 读取 DB | 查询立即隐藏；清理下一周期删除 | 自动/等待清理周期 |
| 前端静态资源缓存 | 版本查询参数 | 本地资源带版本号 | 强刷/发布新版本号 |

---

## 18. 部署与运行流程

### 18.1 生产拓扑

```text
Browser
  │
  ▼
Ingress / Gateway
  │
  ▼
Django Web Deployment (1..N)
  │
  ▼
PostgreSQL

run_agent Deployment (replicas=1)
  ├── K8s API Server (ServiceAccount + RBAC)
  ├── Prometheus
  └── PostgreSQL
```

### 18.2 部署顺序

1. 创建数据库和账号。
2. 构建镜像。
3. 执行数据库迁移：
   - 镜像入口默认执行 `migrate`，或使用独立 migration Job。
   - 多 Web 副本时建议独立 Job，避免并发迁移。
4. 部署 Web。
5. 创建 ServiceAccount 和 RBAC。
6. 部署 Agent（replicas=1）。
7. 验证：
   - Agent 日志出现 watcher 启动。
   - 新建测试 Pod 后数据库出现 running 记录。
   - Pod 结束后进入 pending → collected。
   - 首页能看到该 Pod。
   - 运行中详情能看到实时曲线。

### 18.3 配置生效方式

- Web 每次请求重新读取 `config.yaml`。
- Agent 启动时读取采集参数；修改采样/采集/重连参数后需重启 Agent。
- 保留天数存在数据库，网页修改不需要重启 Agent。
- ConfigMap 挂载的文件更新可能有延迟，生产发布通常直接 rollout 重启。

### 18.4 关键配置

完整说明见 [README.md](README.md)，默认值如下：

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `CACHE_TTL_SECONDS` | 30 | Prometheus 查询缓存 |
| `DEFAULT_RETENTION_DAYS` | 30 | 默认保留天数 |
| `MAX_RANGE_HOURS` | 8760 | Web 查询最大时间范围 |
| `K8S_WATCH.NAMESPACES` | `["ci-build"]` | Watch 范围 |
| `K8S_WATCH.LABEL_SELECTOR` | `env=ci-build` | K8s 原生 label selector |
| `K8S_WATCH.PIPELINE_LABEL` | `pipeline` | 流水线 label |
| `RESYNC_SECONDS` | 120 | watch 流/周期性 reconcile 周期 |
| `RECONNECT_SECONDS` | 5 | 断线重连间隔 |
| `SAMPLE_INTERVAL_SECONDS` | 60 | 运行中峰值采样间隔 |
| `COLLECTION_DELAY_SECONDS` | 30 | 结束后延迟采集 |
| `COLLECTION_END_PAD_SECONDS` | 120 | 采集结束向后 padding |
| `COLLECTION_RETRY_SECONDS` | 60 | 基础重试间隔 |
| `COLLECTION_MAX_ATTEMPTS` | 20 | 最大采集次数 |
| `COLLECTION_BATCH_SIZE` | 10 | 每轮最多处理 Pod 数 |
| `METRICS_STEP_SECONDS` | 30 | 完成曲线步长 |
| `METRICS_MAX_POINTS` | 1200 | 完成曲线最大点数 |
| `CLEANUP_INTERVAL_SECONDS` | 3600 | 清理周期 |
| `CPU_RATE_WINDOW` | `2m` | CPU rate 窗口 |
| `DETAIL_MAX_POINTS` | 1200 | 详情曲线最大点数 |
| `DETAIL_STEP_MIN_SECONDS` | 15 | 详情最细步长 |
| `DETAIL_STEP_MAX_SECONDS` | 300 | 详情最大步长 |
| `CLUSTER_WATERMARK.STEP_SECONDS` | 300 | 24h 水位采样步长 |
| `CLUSTER_WATERMARK.ALERT_INTERVAL_SECONDS` | 300 | 告警检查周期 |
| `CLUSTER_WATERMARK.ALERT_TIMEOUT_SECONDS` | 10 | Webhook 超时 |
| `CLUSTER_WATERMARK.RECORDING_RULES.ENABLED` | false | 优先查询 recording rule |
| `AGENT.LEADER_LEASE_SECONDS` | 60 | Agent Leader 租约 TTL |
| `AGENT.HEARTBEAT_INTERVAL_SECONDS` | 15 | Agent 心跳续约周期 |
| `SECURITY.WEBHOOK_ALLOWED_HOSTS` | `[]` | Webhook 主机白名单 |

另外：

- Collector 扫描循环固定 15s。
- Agent 主线程每 5s 检查 watcher。
- stale collecting 重置阈值 900s。

### 18.5 RBAC

Agent 需要：

```yaml
resources: ["pods"]
verbs: ["get", "list", "watch"]
```

示例见 [deploy/rbac.yaml](deploy/rbac.yaml)。如果只 watch 一个固定 namespace，优先使用 namespaced Role，而不是 ClusterRole。

### 18.6 安全

- 页面无内置登录认证，建议部署在内网或由 Ingress/Gateway 统一认证。
- Agent ServiceAccount 只授予 Pod 只读权限。
- Prometheus Basic Auth / TLS 通过配置或环境变量。
- 设置接口有 CSRF 保护。
- 数据库密码、Django SECRET_KEY 使用 Secret 注入。
- 反向代理 HTTPS 时配置 `DJANGO_CSRF_TRUSTED_ORIGINS`。

---

## 19. 项目落地/开发流程

从需求到上线，这个项目可以拆成以下步骤：

| 阶段 | 工作内容 | 对应实现 |
| --- | --- | --- |
| 1. 指标定义 | 确定 CPU/Memory 指标、limit 来源、默认分类规则 | `pods/metrics.py`、`pods/classification.py` |
| 2. 生命周期建模 | 用 Watch 记录 Pod、UID、标签、limit | `pods/k8s_watcher.py` |
| 3. 数据建模 | PodRecord / 保留设置 | `pods/models.py` |
| 4. 后台采集 | 运行中采样、结束后采集、重试、清理 | `pods/collector.py` |
| 5. Agent 编排 | Watcher + 采样 + 采集 + 清理线程 | `run_agent.py` |
| 6. Web API | 汇总、详情、设置、错误处理 | `pods/services.py`、`pods/views.py` |
| 7. 前端 | 看板、详情、设置弹窗、自动刷新 | templates + static/js |
| 8. 测试 | 单元/服务/事件/采集/保留测试 | `pods/tests*.py` |
| 9. 容器化 | Dockerfile、入口、migrate | `Dockerfile`、`docker-entrypoint.sh` |
| 10. K8s 部署 | Web/Agent/DB/RBAC | `deploy/` |
| 11. 验收 | Watch、采集、历史、保留、实时详情 | 下方验收清单 |

当前自动化测试：`manage.py test` 共 51 个测试通过。

---

## 20. 本地演示与验收

### 20.1 本地演示

```bash
python manage.py migrate
python manage.py seed_demo
python manage.py runserver 0.0.0.0:8000
```

- 写入 12 个演示 Pod（A 3 / B 5 / C 4）。
- 已结束 Pod 同时写入曲线。
- 运行中详情需要可用的 Prometheus（或 mock）才能显示实时曲线。

### 20.2 Agent 单轮验证

```bash
python manage.py run_agent --once
```

会执行一轮：

- 运行中采样
- 到期采集
- 保留期清理

### 20.3 生产验收清单

- [ ] `kubectl auth can-i watch pods` 使用 Agent ServiceAccount 返回 yes。
- [ ] Agent 日志出现 `Starting Kubernetes Pod watch`。
- [ ] 创建带目标 label 的测试 Pod，数据库出现 `running` 记录。
- [ ] 运行中首页显示峰值（采样后）。
- [ ] 点击运行中 Pod，详情显示实时曲线和“实时刷新”。
- [ ] 测试 Pod 结束，记录变为 `finished` + `pending`。
- [ ] 延迟后变为 `collected`，`PodRecord` 有峰值、P95/P99 和样本数。
- [ ] 首页刷新显示全生命周期峰值。
- [ ] 已完成详情显示“历史曲线 · Prometheus · Redis 缓存”；Prometheus 无数据时提示超出保留期。
- [ ] 修改保留天数，超期数据从查询中消失。
- [ ] 等待清理周期，数据库物理删除超期记录。
- [ ] 重启 Agent，已结束数据仍可访问，watch 自动恢复。

---

## 21. 已知限制与后续优化

### 21.1 当前限制

1. **Agent 停机窗口的数据缺口**
   - Watch 只能观察 Agent 在线期间出现的 Pod。
   - 如果 Pod 在 Agent 停机期间“创建后又删除”，K8s API 已无法列出，当前无法自动补录。
   - 如果记录在停机前已写入 DB，重启后的 reconcile 会结束它并尝试从 Prometheus 采集。

2. **完成后采集依赖 Prometheus 保留期**
   - 如果 Prometheus 在采集成功前删掉了该 Pod 的指标，采集会最终失败。

3. **运行中峰值是近似值**
   - 60s 采样可能漏掉短时尖峰。
   - Pod 结束后才有全生命周期精确峰值。

4. **运行中详情必须实时查 Prometheus**
   - 这是秒级曲线的必要依赖。
   - Prometheus 故障时运行中详情会只有基础信息和 warning。

5. **Agent Leader 故障切换依赖租约**
   - 多副本通过数据库租约选主；租约过期后 Standby 接管。
   - SQLite 不适合多副本生产，使用 PostgreSQL。

6. **不保存原始 Watch 事件**
   - 只保留最新 Pod 状态，不保留事件回放。

7. **内置认证为 Session + Cookie**
   - 超级管理员创建用户并分配功能权限与集群范围；首次登录强制改密。
   - 生产建议配合 HTTPS；如需 SSO，可在 Ingress/Gateway 层接入。

8. **静态 Tailwind CSS 需要预编译**
   - 新增 Tailwind class 后需要重新生成 `pods/static/pods/css/tailwind.css`。

9. **Agent 状态只在页面和 /healthz 暴露**
   - 已提供心跳/离线提示；尚未接入外部监控告警系统。
- 集群调度水位依赖 KSM requests / allocatable 指标；缺失时 `/cluster` 返回友好错误。
- 告警 Webhook 由服务端发起，部署时需限制可信 URL，避免 SSRF 风险。

### 21.2 可继续优化

- 增加 Prometheus backfill 命令，补 Agent 停机期间已消失的 Pod。
- 将 Agent 心跳接入外部监控和告警。
- 将 DB 队列替换为 Celery/RQ，实现更可靠的重试和分布式锁。
- 对运行中采样使用 Prometheus recording rules，降低即时查询压力。
- 按时间分区/归档 PodRecord，支持更大规模。
- 增加用户操作审计日志。
- 将集群配置变更做成 Agent 热加载，免重启。
- 将全量 Watch/reconcile 改造成更精细的 resourceVersion + watch bookmark 方案。

---

## 22. 生产加固流程（最新）

### 22.1 会话登录、用户与权限

- 使用 Django `contrib.auth` + Session Cookie，无需 Basic Auth。
- 迁移创建 `admin / 123` 超级管理员，`must_change_password=true`；中间件拦截未改密用户。
- `/login/`、`/logout/`、`/password/change/` 为认证页面。
- `/manage/users/` 由超级管理员维护用户、功能权限、允许访问的集群。
- `/manage/clusters/` 由超级管理员维护 K8s 集群、Prometheus、Token。
- API 未登录返回 JSON 401，页面跳转登录；权限不足返回 403。
- 生产 `DJANGO_DEBUG=false` 时必须配置 `REDIS_URL`；Cookie 在 HTTPS 下设置 `Secure`。

### 22.2 Webhook SSRF 防护

`webhook_security.py` 在保存和发送时校验：

- 仅 http/https，无 URL 内嵌凭据
- 禁止重定向
- 默认拒绝回环、内网、链路本地、保留地址
- `SECURITY.WEBHOOK_ALLOWED_HOSTS` 配置白名单；白名单主机允许内网
- 发送前再次 DNS 解析检查

### 22.3 Agent Leader 锁与心跳

- `AgentLease` 表保存 `instance_id / hostname / pid / heartbeat_at / expires_at`
- 启动时竞争租约，未获得者保持 Standby
- 主线程每 15s 续约；租约丢失则停止
- 页面 API 返回 `agent.online`，离线时显示横幅
- `/healthz` 提供公开的 `agent_online` 状态

### 22.4 共享缓存与 Recording Rules

- 设置 `REDIS_URL` 后使用 Django RedisCache，Web 多 worker 与 Agent 共享 Prometheus 查询缓存
- 提供 [deploy/prometheus-rules.example.yaml](deploy/prometheus-rules.example.yaml)
- `CLUSTER_WATERMARK.RECORDING_RULES.ENABLED=true` 时优先读取 record 指标
- record 为空且 `FALLBACK_TO_RAW_KSM=true` 时回退原始 KSM 查询

### 22.5 多集群

- `Cluster` 保存认证方式、API Server、加密 Token、Prometheus URL / 集群标签 / Basic Auth 用户名和加密密码、命名空间、采样周期和图表阈值。Label Selector / 流水线标签 / Build ID 标签属于流水线动态配置，不再在集群管理页维护。
- Agent 启动时遍历所有 `enabled=true` 的集群，为每个集群建立独立 watcher；记录写入时带 `cluster` 外键。
- 运行中采样按集群分组，分别使用该集群的 Prometheus 配置与 matcher。
- 完成后采集按 Pod 所属集群选择 Prometheus。
- 水位页、采样周期、图表阈值、告警去重状态均按集群隔离。
- 用户只能访问 `UserProfile.allowed_clusters` 中的集群；超级管理员不受限制。
- `Cluster.is_default` 标记唯一默认集群，在「集群管理」勾选；首页集群下拉不再提供“全部集群”，只展示当前用户可访问集群。
- 首页和所有子页在未指定 `cluster_id` 时使用默认集群；默认集群对当前用户不可访问时回退到其第一个可访问集群。
- 中央 Prometheus 可通过 `prometheus_cluster_label/value` 追加 matcher。
- 新增/修改集群后需重启 Agent。
- 升级迁移会创建 `default` 集群并把历史 `PodRecord` / 旧告警配置迁移过去；历史 `NAMESPACES` / `LABEL_SELECTOR` / `PIPELINE_LABEL` 曾回填到默认集群，但当前集群管理页只维护命名空间。

### 22.6 周期水位采样、每日快照与分类详情

- `WatermarkSample` 保存 Agent 按每集群采样周期写入的全 Pod 水位点。
  - 采样周期来自 `Cluster.watermark_sample_interval_seconds`，默认 600s，最小 60s。
  - Agent 每 15s 检查一次哪些集群到期；只有到期才查询 Prometheus。
  - 采样只使用全 Pod（Pending + Running）口径，不再查询 Running-only。
- 单日水位曲线直接读取 `WatermarkSample`；多日视图按每天采样点计算日 Max / 日 Avg。
- `WatermarkSnapshot` 仍保存每日 300s 序列与摘要，供容量规划和多日无采样日期回退。
- 水位详情页只读数据库，不再因用户打开页面触发 Prometheus 实时查询。
- 图表 CPU / Memory 阈值来自 `Cluster.watermark_cpu_threshold_pct` / `watermark_memory_threshold_pct`，仅用于曲线高亮；Agent 告警阈值仍来自 `AlertSetting`。
- 水位页已移除「告警设置」入口；告警配置通过 API 或数据库维护。
- 快照和采样点随保留期清理，避免无限增长。
- 分类详情页 `/category/<key>` 从 `get_pod_summary` 复用分类结果，按 `pipeline` / `build_id` / `pod_name` 做大小写不敏感模糊搜索。
- Pod 资源档案新增 request 与 Build ID；详情曲线同时绘制 request 和 limit 参考线。
- 容量大模型分析支持 DeepSeek / 千问：
  - `LLMSetting` 分别保存两个提供商的 URL、加密 Key、模型和超时，弹窗默认从数据库回填。
  - 当日分析结论缓存在 Django Cache（生产 Redis）：key 包含集群、提供商、URL、模型和本地日期，TTL 到当天结束。
  - 同日重复触发优先返回缓存，只有缓存缺失/丢失才调用大模型；`CapacityAnalysis` 作为页面历史回退。
  - `/capacity` 只展示大模型分析，不再展示原算法明细、每日水位表和约束表。

## 附录 A：关键源码索引

| 文件 | 职责 |
| --- | --- |
| [config.yaml](config.yaml) | 运行配置 |
| [pods/config.py](pods/config.py) | 配置加载、校验、默认值 |
| [pods/models.py](pods/models.py) | Cluster / UserProfile / PodRecord / DashboardSetting / ResourceCategory / AlertSetting / WatermarkSnapshot / WatermarkSample / LLMSetting / CapacityAnalysis |
| [pods/authz.py](pods/authz.py) | 会话登录、功能权限、集群访问控制 |
| [pods/cluster_runtime.py](pods/cluster_runtime.py) | 逐集群 K8s client 与 Prometheus 配置 |
| [pods/credential_crypto.py](pods/credential_crypto.py) | 集群 Token 加解密 |
| [pods/classification.py](pods/classification.py) | 自定义分类规则评估 |
| [pods/category_service.py](pods/category_service.py) | 分类 CRUD 与校验 |
| [pods/watermark.py](pods/watermark.py) | 集群调度水位、Webhook 告警、Recording Rule 优先 |
| [pods/agent_health.py](pods/agent_health.py) | Agent Leader 租约、心跳、状态 |
| [pods/webhook_security.py](pods/webhook_security.py) | Webhook SSRF 校验 |
| [pods/middleware.py](pods/middleware.py) | 强制修改初始密码 |
| [pods/metrics.py](pods/metrics.py) | PromQL、百分比、点处理 |
| [pods/prometheus.py](pods/prometheus.py) | Prometheus HTTP 客户端、30s 查询缓存 |
| [pods/k8s_watcher.py](pods/k8s_watcher.py) | K8s Watch、Pod 解析、reconcile |
| [pods/collector.py](pods/collector.py) | 运行中采样、完成采集、重试、保留清理 |
| [pods/management/commands/run_agent.py](pods/management/commands/run_agent.py) | Agent 入口和线程编排 |
| [pods/services.py](pods/services.py) | 汇总、分类详情、Pod 详情、保留设置 |
| [pods/views.py](pods/views.py) | API 和页面视图 |
| [pods/management/commands/seed_demo.py](pods/management/commands/seed_demo.py) | 本地演示数据 |
| [pods/templates/pods/dashboard.html](pods/templates/pods/dashboard.html) | 首页模板 |
| [pods/templates/pods/detail.html](pods/templates/pods/detail.html) | 详情模板 |
| [pods/templates/pods/cluster.html](pods/templates/pods/cluster.html) | 集群调度水位、单日 / 多日视图与采样/阈值设置模板 |
| [pods/static/pods/js/dashboard.js](pods/static/pods/js/dashboard.js) | 首页交互、分类管理、保留设置 |
| [pods/static/pods/js/detail.js](pods/static/pods/js/detail.js) | 详情图、运行中自动刷新 |
| [pods/static/pods/js/cluster.js](pods/static/pods/js/cluster.js) | 单日 / 多日水位图、采样周期和图表阈值 |
| [deploy/app.example.yaml](deploy/app.example.yaml) | Web + Agent 部署示例 |
| [deploy/rbac.yaml](deploy/rbac.yaml) | Agent Pod 只读 RBAC |
| [deploy/prometheus-rules.example.yaml](deploy/prometheus-rules.example.yaml) | 水位 Recording Rules 示例 |

## 附录 B：一句话记忆

> Watch 记生命周期，采样保运行峰值，结束查 Prometheus 全生命周期，DB 留存历史，Web 只读展示；运行中详情实时查 Prometheus，首页不查。
