# K8S CI Pod 资源分析看板

面向 CI 构建集群的 Pod 资源水位看板。后台 Agent 通过 **Kubernetes API Server Watch** 记录 Pod 生命周期、标签和 limit；运行中 Pod 定期采样峰值；Pod 结束后从 Prometheus 计算全生命周期峰值、P95/P99、失败原因等无法在 Pod 删除后补查的元数据并持久化。数据库不保存完整时序曲线；用户打开详情页时按需查询 Prometheus，并将结果缓存到 Redis（本地调试为 LocMem），避免同一 Pod 反复查询。

- 后端：Django + SQLite（本地默认）/ PostgreSQL（K8s 生产推荐）
- 后台 Agent：Django management command + Kubernetes watch + Prometheus HTTP API
- 前端：原生 HTML + Tailwind CSS v3 + Chart.js 4
- 前端静态资源全部本地化，不依赖公网 CDN
- 不依赖 Grafana

> 完整的运行时流程、状态机、线程模型、采集时序、故障处理和部署验收见 [PROJECT_FLOW.md](PROJECT_FLOW.md)。

## 架构

```text
                 ┌──────────────────────────────┐
K8s API Server ──│ run_agent                    │
  watch Pods     │  ├─ Watch: ADDED/MODIFIED/   │
                 │  │         DELETED           │
                 │  ├─ 运行中峰值采样（60s）     │
                 │  ├─ 完成后采集 + 重试         │
                 │  └─ 保留期清理                │
                 └──────────────┬───────────────┘
                                │
                 ┌──────────────▼───────────────┐
                 │ Database                     │
                 │  PodRecord（元数据/峰值/     │
                 │    P95/P99/生命周期）         │
                 │  DashboardSetting            │
                 └──────────────┬───────────────┘
                                │
                 ┌──────────────▼───────────────┐
                 │ Django Web                   │
                 │  汇总页：只读数据库           │
                 │  详情页：Prometheus 时序      │
                 └───────┬──────────────┬───────┘
                         │ 缓存          │ PromQL
                 ┌───────▼───────┐  ┌───▼────────────┐
                 │ Redis/LocMem  │  │ Prometheus     │
                 └───────────────┘  └────────────────┘
```

### 为什么不能只靠 Watch

Kubernetes Watch 能拿到 Pod 的生命周期、namespace、labels、resources.limits、phase 等对象信息，但 **拿不到容器实际 CPU / Memory 使用率**。所以：

- 生命周期、标签、limit：以 Kubernetes API 为准
- CPU / Memory 实际使用：仍然从 Prometheus（cAdvisor 指标）获取
- 完成后由 Agent 自动采集，不需要用户在页面上点击

### 计算时机

1. Watch 收到 Pod 新增/更新：写入 `PodRecord`，状态为 `running`。
2. Agent 每 `SAMPLE_INTERVAL_SECONDS`（默认 60s）采样所有运行中 Pod 的当前 CPU/Memory，更新“截至当前”的峰值。
3. Pod 进入 `Succeeded` / `Failed`，或 Watch 收到 `DELETED`：标记结束，进入待采集队列。
4. 延迟 `COLLECTION_DELAY_SECONDS`（默认 30s）后，查询该 Pod 从创建到结束的 Prometheus 时序，计算全生命周期峰值并入库。
5. 如果 Prometheus 还没写入最后一个采样点，自动重试；失败记录保留错误状态。
6. 汇总页从数据库读取。运行中的 Pod 点击详情时实时查 Prometheus，并每 30s 自动刷新；已结束 Pod 的详情直接读数据库。

## 功能

### 首页

- 时间范围：最近 1h / 6h / 24h / 自定义
- 动态分类卡片：默认 A 资源紧张 / B 资源浪费 / C 普通，可自定义
- 点击分类名称进入分类详情页，查看该分类的统计概览、Pod 明细和模糊搜索
- 表格字段：Pod、流水线 / Build ID、CPU/Memory 峰值（实际值 + 比例）、CPU/Memory request、CPU/Memory limit、创建时间、结束时间
- 运行中 Pod 展示“截至当前”的峰值；结束后自动校准为全生命周期精确值
- 已结束但采集未完成的 Pod 显示“采集中 / 重试中 / 采集失败”
- 数据保留天数可在页面右上角设置

### 详情页

- 已结束 Pod：按需从 Prometheus 查询全生命周期曲线 + request/limit 参考线，结果缓存到 Redis/LocMem
- 运行中 Pod：Prometheus 实时曲线 + request/limit 参考线，30s 自动刷新
- CPU/Memory request、实际峰值、limit 同时展示
- 基础信息、Build ID、运行状态、数据来源（历史 Prometheus / 实时 Prometheus）
- 返回首页

### 流水线规格优化清单

- 首页导航“生成流水线规格优化清单”点击后弹窗展示当前用户上一次保存的规则，可在弹窗内修改后直接生成
- 规则包含 CPU / Memory 的最大安全阈值、最小安全阈值和建议值，均为“Pod 全生命周期峰值 ÷ 当前 request × 100%”
- 峰值占比高于最大安全阈值或低于最小安全阈值时，建议 request = 峰值 ÷ (建议值% / 100)
- 建议值表示希望达到的“峰值 / request”目标比例，例如 60% 表示新 request = 峰值 ÷ 0.6
- 规则按用户保存在 `UserProfile`，互不影响
- `/pipeline-specs` 以 Pod 明细表格展示已结束 Pod 的建议；同一流水线有几个 Pod 就展示几行
- 每行展示 Pod 名、CPU/Memory 峰值占比、当前 → 建议 request、可释放/需增加量和高低触发标签
- 运行中 Pod 不参与生命周期峰值建议
- 页面“下载 Excel”会导出当前筛选条件和当前规则的 Pod 明细；文件包含“优化清单”和“规则与汇总”两个 sheet

### 流水线资源优化

- `/pipelines` 按流水线聚合所选时间范围内的 Pod，支持集群筛选、模糊搜索、排序和表格查看
- 每条流水线展示 Pod/Build 数、CPU/Memory request 当前值与建议值、可释放容量、浪费评分和主要风险
- 点击流水线进入 `/pipeline`，逐个 Pod 展示 P95/P99、峰值、当前 request/limit 与建议 request/limit
- 建议口径：request = P95 × 1.2；limit = max(P99 × 1.5, 峰值 × 1.1)
- 运行中或采集未完成的 Pod 会自动降低置信度，不把不完整数据当作最终结论

### 容量规划

- `/capacity` 只展示大模型容量分析，不再展示原有算法明细、每日水位表和容量约束表
- 首页点击“容量规划”弹出大模型配置，支持 DeepSeek / 千问两个提供商
- 弹窗的 URL、模型、超时和 API Key 保存到数据库，后续打开默认从数据库回填；填写新 Key 会更新数据库
- 确认后读取数据库中的全部每日水位快照（压缩为日统计 + 24 小时最大值）并调用 OpenAI 兼容大模型
- Prompt 内置三类判断：每日固定时段高水位 → 定时弹性扩缩容；每周固定星期高水位 → 周期弹性扩缩容；无规律且超过 95% 的时间占比 >10% → 扩容
- 分析结论按“集群 + 提供商 + URL + 模型 + 本地日期”写入 Redis，同一天内重复点击直接使用 Redis；没有当日缓存或缓存丢失时才重新调用大模型
- `CapacityAnalysis` 仍保存分析结果，作为页面历史回退；本地 DEBUG 使用 LocMem，生产设置 `REDIS_URL` 后使用 Redis
- 节点规格、目标余量、可用区数、allocatable 折算比例仍通过 `config.yaml` 的 `CAPACITY` 配置，并作为当前容量上下文提供给大模型

```yaml
LLM:
  DEFAULT_PROVIDER: "deepseek"
  MAX_TOKENS: 2000
  ALLOW_PRIVATE: true
  DEEPSEEK:
    BASE_URL: "https://api.deepseek.com"
    MODEL: "deepseek-chat"
    TIMEOUT_SECONDS: 30
  QWEN:
    BASE_URL: "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1"
    MODEL: "qwen3.6-flash"
    TIMEOUT_SECONDS: 60
```

支持 DeepSeek 和千问两个提供商。URL、模型名、超时和 API Key 可在首页弹窗中分别配置；也支持用环境变量覆盖：

```text
LLM_BASE_URL / LLM_MODEL / LLM_TIMEOUT / LLM_API_KEY
QWEN_BASE_URL / QWEN_MODEL / QWEN_TIMEOUT / QWEN_API_KEY
```

API Key 不写入 `config.yaml`；数据库中的 Key 加密保存，环境变量中的 Key 仅作为回退。

### 自定义资源分类

- 默认内置三类：资源紧张 / 资源浪费 / 普通
- 页面右上角「分类规则」可创建、编辑、删除分类
- 每个分类可配置：
  - 名称、颜色、优先级
  - CPU / Memory 阈值（可只配置其中一项）
  - 比较方式：`>=` 或 `<`
  - 匹配逻辑：任一资源满足 / 全部资源满足
  - 是否作为兜底分类
- 按优先级从小到大匹配，命中第一条即停止
- 删除分类不删除 Pod 数据，看板会按剩余规则实时重新分类
- 分类规则变更无需重新采集历史数据，读库时重新计算
- 分类详情页 `/category/<分类key>` 支持：
  - 分类统计：Pod 数、运行中/已结束、CPU/Memory 峰值与均值、request 合计
  - Pod 明细：request、实际峰值、limit、Build ID
  - 按流水线名、Build ID、Pod 名称模糊搜索
  - 集群筛选和最近 1h/6h/24h 时间范围切换

### 集群调度水位

- 独立页面 `/cluster`，支持选择单日或开始/结束日期范围
- 全部 Pod 水位 = Pending + Running Pod 的 resource requests 总和 / 节点 allocatable 总和；不再展示 Running-only 曲线
- 单日视图按 Agent 周期采样点绘制；多日视图分别展示每天 Max 和每天 Avg 两条曲线
- CPU、Memory 分开绘制，并叠加图表阈值参考线；超过阈值的线段加粗红色
- 采样周期默认 10 分钟、最小 1 分钟，可在水位页按集群修改
- 图表 CPU / Memory 阈值可在水位页设置，仅用于曲线高亮
- Agent 周期采样写入 `WatermarkSample`；详情页只读数据库，不再因打开页面实时查询 Prometheus
- 旧版 `WatermarkSnapshot` 继续供容量规划和多日无采样日期的回退使用
- 水位页已移除「告警设置」入口；后台告警仍由 Agent 按全 Pod 水位周期检查

## 项目结构

```text
.
├── config.yaml
├── manage.py
├── requirements.txt
├── Dockerfile
├── docker-entrypoint.sh
├── ci_dashboard/
│   ├── settings.py
│   ├── urls.py
│   └── wsgi.py
├── deploy/
│   ├── rbac.yaml              # Agent 需要的 Pod get/list/watch 权限
│   ├── app.example.yaml       # Web + Agent + ConfigMap + Service 示例
│   └── prometheus-rules.example.yaml
└── pods/
    ├── config.py              # 配置加载与校验
    ├── models.py              # Pod / 指标 / 分类 / 告警 / 保留设置
    ├── classification.py      # 自定义分类规则评估
    ├── category_service.py    # 分类 CRUD 与校验
    ├── metrics.py             # PromQL 构造、数值处理
    ├── prometheus.py          # Prometheus HTTP 客户端 + 查询缓存
    ├── k8s_watcher.py         # Kubernetes watch / reconcile
    ├── collector.py           # 运行中采样、完成后采集、保留期清理
    ├── agent_health.py        # Agent Leader 租约、心跳、状态
    ├── watermark.py           # 集群调度水位与逐集群 Webhook 告警
    ├── webhook_security.py    # Webhook SSRF 校验
    ├── authz.py               # 会话认证、功能权限与集群访问控制
    ├── cluster_runtime.py     # 逐集群 K8s client / Prometheus 配置
    ├── credential_crypto.py   # 集群 Bearer Token 加密
    ├── middleware.py          # 强制修改初始密码
    ├── services.py            # Web 汇总/详情/设置
    ├── views.py
    ├── management/commands/
    │   ├── run_agent.py       # 后台 Agent 入口
    │   └── seed_demo.py       # 本地演示数据
    ├── migrations/
    ├── templates/pods/
    │   ├── login.html / password_change.html
    │   ├── dashboard.html
    │   ├── detail.html
    │   ├── cluster.html
    │   ├── users.html
    │   └── clusters.html
    └── static/pods/
        ├── css/tailwind.css   # 本地预编译 Tailwind v3
        ├── vendor/            # 本地 Chart.js + 时间轴适配器
        └── js/
            ├── common.js
            ├── dashboard.js
            ├── detail.js
            └── cluster.js
```

## 快速开始

### 本地演示（无需 K8s / Prometheus）

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
pip install -r requirements.txt

python manage.py migrate
python manage.py seed_demo
python manage.py runserver 0.0.0.0:8000
```

首次打开会跳转到登录页。数据库迁移会创建超级管理员 `admin / 123`，首次登录后必须修改密码。`seed_demo` 会写入 12 个演示 Pod（默认分类 A 3 / B 5 / C 4）及其峰值/P95/P99 元数据。详情页曲线需要可访问的 Prometheus 才能显示；`/cluster` 水位页还需要 KSM requests / allocatable 指标（或本地 mock）。

Windows 如果 `python` 是 Microsoft Store 占位程序，可改用：

```bash
py -m venv .venv
.venv\Scripts\python.exe manage.py runserver
```

### 本地连接真实 K8s

1. 初始化数据库并启动 Web：

```bash
python manage.py migrate
```

3. 启动 Web：

```bash
python manage.py runserver 0.0.0.0:8000
```

4. 另开一个进程启动 Agent（必须且建议只运行一个副本）：

```bash
python manage.py run_agent
```

Agent 会在启动时读取所有启用的集群，为每个集群建立 Watch，同时运行运行中采样、完成后采集、保留期清理和逐集群水位告警线程。新增或修改集群后需要重启 Agent。

常用参数：

```bash
python manage.py run_agent --no-watch       # 本地调试采集线程
python manage.py run_agent --once           # 只跑一轮采样/采集/清理
python manage.py run_agent --no-cleanup     # 不执行保留期清理
```

## 配置

配置文件默认是项目根目录的 `config.yaml`。Web 每次请求重新读取；Agent 启动时读取，修改采集参数后需要重启 Agent。

也可以指定其他配置文件：

```bash
export CI_DASHBOARD_CONFIG=/etc/ci-dashboard/config.yaml
```

### Prometheus

```yaml
PROMETHEUS_URL: "http://prometheus.monitoring.svc:9090"
PROMETHEUS_TIMEOUT_SECONDS: 30
PROMETHEUS_VERIFY_SSL: true
PROMETHEUS_USERNAME: ""
PROMETHEUS_PASSWORD: ""
```

只使用两个指标：

```yaml
METRICS:
  CPU_USAGE: container_cpu_usage_seconds_total
  MEMORY_USAGE: container_memory_working_set_bytes
```

limit 不再依赖 kube-state-metrics，直接读 Kubernetes Pod spec，更准确：

- CPU：`sum(spec.containers[].resources.limits.cpu)`
- Memory：`sum(spec.containers[].resources.limits.memory)`
- 只有所有普通容器都配置了对应 limit 时才计算 Pod 级比例；如果有 sidecar 未配置 limit，则显示 `N/A`，避免把部分容器的 limit 当成整个 Pod 的上限

因此本项目 **不再需要 KSM 的 `kube_pod_container_resource_limits_*` 指标来做 Pod limit 分类**。

但「集群调度水位」页面和告警需要 KSM 的 requests / allocatable 指标：

```promql
kube_pod_container_resource_requests{resource="cpu"}
kube_pod_container_resource_requests{resource="memory"}
kube_node_status_allocatable{resource="cpu"}
kube_node_status_allocatable{resource="memory"}
```

也兼容旧版：

```text
kube_pod_container_resource_requests_cpu_cores
kube_pod_container_resource_requests_memory_bytes
kube_node_status_allocatable_cpu_cores
kube_node_status_allocatable_memory_bytes
```

以及用于区分 `Pending|Running` 和 `Running` 口径的 `kube_pod_status_phase`。

### Kubernetes Watch

```yaml
K8S_WATCH:
  IN_CLUSTER: true
  KUBECONFIG: ""
  NAMESPACES:
    - "ci-build"
  LABEL_SELECTOR: "env=ci-build"
  PIPELINE_LABEL: "pipeline"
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
```

> 多集群版本中，`NAMESPACES` 在「集群管理」页面配置；`LABEL_SELECTOR` / `PIPELINE_LABEL` / `BUILD_ID_LABEL` 属于流水线动态配置，不再在集群管理页面维护。`KUBECONFIG` / `IN_CLUSTER` 不再直接驱动 Agent；本地调试请改用 In-cluster ServiceAccount 或 UI 中配置 API Server + Token。若某个集群的 Prometheus 需要 Basic Auth，可在集群管理页填写该集群独立的 Prometheus 用户名和密码；密码加密保存，留空表示沿用全局配置或保持原值。

- `NAMESPACES`：空列表会 watch 所有 namespace，需要 ClusterRole。
- `LABEL_SELECTOR`：K8s API 原生 label selector，写 Pod YAML 里的 `env=ci-build`，**不要加 KSM 的 `label_` 前缀**。
- `PIPELINE_LABEL`：Pod 上哪个 label 存流水线名，例如 `pipeline`。
- `BUILD_ID_LABEL`：Pod 上哪个 label 存 CI Build/Run ID，默认 `build_id`；分类详情页会展示该字段。若缺失，会尝试常见标签（`build-id`、`ci-build-id`、`pipeline_run_id`、`tekton.dev/pipelineRun`、`github.run_id`）。
- `SAMPLE_INTERVAL_SECONDS`：运行中 Pod 峰值采样间隔，只做当前值采样，开销小。
- `COLLECTION_DELAY_SECONDS`：结束后延迟，等待 Prometheus 写完最后一个 scrape。
- `COLLECTION_END_PAD_SECONDS`：查询结束时间额外向后延伸。
- `METRICS_STEP_SECONDS` / `METRICS_MAX_POINTS`：完成后曲线降采样粒度和每条曲线点数上限。

### 集群调度水位与告警

```yaml
CLUSTER_WATERMARK:
  STEP_SECONDS: 300
  ALERT_INTERVAL_SECONDS: 300
  ALERT_TIMEOUT_SECONDS: 10
  DAILY_SNAPSHOT: true
  SNAPSHOT_CHECK_INTERVAL_SECONDS: 60
  SNAPSHOT_BACKFILL_DAYS: 2
```

- 每个集群的周期采样间隔保存在 `Cluster.watermark_sample_interval_seconds`，默认 600 秒，最小 60 秒，可在 `/cluster` 页面直接修改，Agent 下一轮检查生效。
- Agent 每次采样只查询全 Pod（Pending + Running）口径，写入 `WatermarkSample`；详情页单日曲线直接读这些采样点。
- 多日视图按每天采样点计算日 Max / 日 Avg 两条曲线；没有周期采样的历史日期可回退到旧的每日快照摘要。
- `STEP_SECONDS`：旧版每日快照 / 容量规划的 24h 曲线步长
- `ALERT_INTERVAL_SECONDS`：Agent 检查当前水位并判断告警的周期
- `ALERT_TIMEOUT_SECONDS`：Webhook 请求超时
- `DAILY_SNAPSHOT`：是否由 Agent 自动生成每日水位快照（供容量规划与多日回退）
- `SNAPSHOT_CHECK_INTERVAL_SECONDS`：Agent 检查缺失快照的周期
- `SNAPSHOT_BACKFILL_DAYS`：启动或运行时补生成最近多少天的缺失快照

水位页的 CPU / Memory 图表阈值保存在 `Cluster.watermark_cpu_threshold_pct` / `watermark_memory_threshold_pct`，只用于曲线高亮，与后台告警阈值独立。`/cluster` 页面已移除「告警设置」入口；告警配置仍保存在 `AlertSetting`，可通过 API 或数据库维护。

消息模板支持占位符：

```text
{time} {date} {triggered} {cpu} {memory}
{cpu_threshold} {memory_threshold} {metric} {value}
```

当 Content-Type 为 `application/json` 时，模板渲染后必须是合法 JSON。

### 数据库

本地默认 SQLite：

```text
dashboard.sqlite3
```

K8s 生产建议 PostgreSQL。Web 和 Agent 必须共享同一个数据库：

```bash
DB_ENGINE=django.db.backends.postgresql
DB_NAME=ci_dashboard
DB_USER=ci_dashboard
DB_PASSWORD=...
DB_HOST=postgres.database.svc
DB_PORT=5432
```

> SQLite 只适合单机演示。多个 Web Pod + Agent 使用独立容器文件系统时，数据不会共享。

### 保留时间

- 配置默认值：`DEFAULT_RETENTION_DAYS: 30`
- 页面右上角“保留 N 天”可修改，保存到 `DashboardSetting`，对所有集群统一生效
- 后台清理线程每 `CLEANUP_INTERVAL_SECONDS`（默认 1 小时）按当前设置清理：
  - 已结束且超过保留期的 `PodRecord`
  - 超过保留期的每日 `WatermarkSnapshot`
  - 超过保留期的周期 `WatermarkSample`
  - 超过保留期的 `CapacityAnalysis` 大模型分析记录
- 运行中的 Pod 不会被清理（避免活跃 Pod 被 Watch 反复重建）
- 修改保留时间后，Web 查询会立即隐藏超出保留期的历史 Pod；物理删除由后台清理线程在下一轮执行
- 曲线不写入数据库；超出 Prometheus 保留期后，详情页只能展示数据库中保留的峰值、P95/P99 和生命周期元数据

## 分类规则

### 默认规则

系统通过数据迁移创建三个默认分类：

| 名称 | 规则 | 优先级 | 兜底 |
| --- | --- | --- | --- |
| 资源紧张 | CPU ≥ 95% 或 Memory ≥ 95% | 10 | 否 |
| 资源浪费 | CPU < 60% 且 Memory < 60% | 20 | 否 |
| 普通 | 无条件 | 999 | 是 |

### 自定义规则

每个分类的字段：

- `name`：显示名称
- `cpu_threshold_pct` / `memory_threshold_pct`：可为空
- `operator`：`gte`（>=）或 `lt`（<）
- `logic`：`any`（任一资源）或 `all`（全部资源）
- `priority`：数字越小越先匹配
- `color`：分类卡片主色
- `is_fallback`：兜底分类，忽略阈值，在所有普通规则未命中时匹配

匹配逻辑：

1. 按优先级遍历所有非兜底分类。
2. 对配置了阈值的资源执行比较；N/A 比例视为不满足该条件。
3. `any` 任一条件满足即命中；`all` 所有已配置条件都满足才命中。
4. 命中第一条即停止。
5. 全部未命中时使用兜底分类；没有兜底分类则进入「未分类」。

百分比仍然沿用：

```text
CPU%    = CPU 峰值 / CPU limit * 100
Memory% = Memory 峰值 / Memory limit * 100
```

已结束 Pod 使用全生命周期峰值；运行中 Pod 使用截至当前的采样峰值。
limit 来自 Pod spec；只有所有普通容器都声明了对应 limit 时才计算 Pod 级比例，否则显示 `N/A`。

## API

### `GET /api/pod_summary?start=<epoch>&end=<epoch>`

从数据库查询时间范围内存在过的 Pod。响应中每个 Pod 增加：

- `uid`
- `status`: `running` / `finished`
- `data_status`: `running` / `collecting` / `collected` / `retrying` / `error`
- `last_sampled_at`
- `build_id`
- `cpu_request_cores` / `memory_request_bytes`
- `cpu_limit_cores` / `memory_limit_bytes`
- 响应顶层 `agent`：Agent 在线状态和最后心跳
- 响应顶层 `clusters`：当前用户可访问的集群列表

### `GET /api/pod_detail?pod_name=<name>&namespace=<ns>&uid=<uid>&start=<epoch>&end=<epoch>`

- `uid` 可选，但同名 Pod 被重建时建议传入
- 已结束 Pod：从 Prometheus 查询 `created_at → finished_at` 曲线，`source=prometheus-history`；结果按 Pod + 时间窗口缓存
- 运行中 Pod：实时查询 Prometheus，`source=prometheus-live`，`live_refresh_seconds=30`
- 超出 Prometheus 保留期：曲线为空并给出 warning；数据库中的峰值、P95/P99 和生命周期字段仍返回
- 响应中的 `cpu` / `memory` 同时包含 `usage`、`request`、`limit`、峰值及 `peak_request_pct`

### `GET /api/settings`

返回当前保留设置。

### `POST /api/settings`

```json
{ "retention_days": 30 }
```

需要 CSRF Token（页面加载会设置 `csrftoken` cookie，并在 `<meta name="csrf-token">` 中提供）。

### 分类详情页

`GET /category/<分类key>?start=<epoch>&end=<epoch>&search=<keyword>&cluster_id=<id>`

服务端渲染分类详情。`search` 会对流水线名、Build ID 和 Pod 名称做不区分大小写的模糊匹配。

### 分类规则 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/categories` | 分类列表 |
| POST | `/api/categories` | 创建分类 |
| PUT | `/api/categories/<id>` | 修改分类 |
| DELETE | `/api/categories/<id>` | 删除分类 |

写操作需要 CSRF Token。删除分类只删除规则，不删除历史 Pod 记录。

### 流水线规格优化规则 API

`GET/POST /api/pipeline_optimization_rule`

```json
{
  "cpu_max_pct": 80,
  "cpu_min_pct": 30,
  "cpu_suggested_pct": 60,
  "memory_max_pct": 80,
  "memory_min_pct": 30,
  "memory_suggested_pct": 60
}
```

规则按用户保存在 `UserProfile`。`POST` 保存后，页面 `/pipeline-specs` 使用该规则计算清单；建议 request 为 `峰值 ÷ (suggested_pct / 100)`。

`GET /pipeline-specs/export?start=&end=&cluster_id=&search=` 下载当前筛选结果的 `.xlsx` 文件，包含“优化清单”和“规则与汇总”两个 sheet。

### 容量规划大模型 API

- `GET /api/capacity_llm_settings`：返回 DeepSeek / 千问两个提供商的 URL、模型、超时和数据库中的 API Key，用于弹窗回填；仅具备容量/告警管理权限的用户可访问。
- `POST /api/capacity_llm_analysis?cluster_id=<id>`：保存所选提供商的 URL / Key / 模型 / 超时（Key 留空则沿用已保存值或环境变量），优先读取当日 Redis 分析缓存；无缓存时读取该集群全部每日水位快照并调用大模型。

```json
{
  "provider": "qwen",
  "base_url": "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1",
  "model": "qwen3.6-flash",
  "timeout_seconds": 60,
  "api_key": "sk-..."
}
```

大模型使用 OpenAI 兼容 `/chat/completions`；未以该路径结尾时服务端自动补全。支持 DeepSeek 和千问，模型名与超时按提供商分别配置。

### 集群调度水位 API

`GET /api/cluster_watermark?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD`

- `start_date == end_date`：返回单日周期采样曲线
  - `series.cpu` / `series.memory`：Agent 按采样周期写入数据库的点
  - `summary.cpu` / `summary.memory`：峰值、均值、最新值、采样点数
- `start_date < end_date`：返回两个日聚合序列
  - `days`：每天 `cpu_max` / `cpu_avg` / `memory_max` / `memory_avg` / `sample_count`
  - `series_max`：每天 Max 值组合
  - `series_avg`：每天 Avg 值组合
  - 没有周期采样的历史日期可回退到旧版每日快照摘要
- `thresholds`：集群图表 CPU/Memory 阈值，仅用于曲线高亮
- `alert`：后台告警最近状态（不再由水位页配置）
- `sample_interval_seconds` / `sample_settings`：当前集群采样周期
- `mode`：`day` 或 `range`

日期使用服务端 `TIME_ZONE`（默认 `Asia/Shanghai`）的本地日期。旧参数 `date=` 仍兼容单日查询。

`GET/POST /api/watermark_sample_settings` 读取或修改每集群采样周期与图表阈值：

```json
{
  "interval_seconds": 600,
  "cpu_threshold_pct": 80,
  "memory_threshold_pct": 85
}
```

采样周期最小 60 秒；阈值可为空，仅影响曲线高亮，不影响后台告警阈值。

### `GET /healthz`

公开健康检查接口，返回 `{"status":"ok","agent_online":true/false}`。

### 告警设置 API

水位详情页已不再提供「告警设置」入口；告警配置仍可通过以下 API 维护。

- `GET /api/alert_settings`
- `POST /api/alert_settings`

```json
{
  "enabled": true,
  "cpu_threshold_pct": 80,
  "memory_threshold_pct": 85,
  "webhook_url": "https://hooks.example.com/...",
  "content_type": "application/json",
  "repeat_interval_minutes": 30,
  "message_template": "{\"cpu\": {cpu}, \"memory\": {memory}}"
}
```

该接口需要 CSRF Token。

## 安全、Agent 高可用与共享缓存

### 登录、用户与权限

系统使用 Django Session + Cookie 登录，不再依赖 Basic Auth。

- 数据库迁移会创建超级管理员 `admin / 123`，`UserProfile.must_change_password=true`，首次登录强制修改密码。
- 超级管理员在 `/manage/users/` 创建用户、重置密码、勾选功能权限与可访问集群。
- 功能权限：查看 Pod 看板、创建/编辑资源分类、查看集群水位、配置告警、修改保留时间。
- 超级管理员可访问全部集群；普通用户只能访问分配给自己的集群，API 与页面均做校验。
- 「集群管理」可勾选默认集群，系统保证最多一个启用的默认集群；首页右上角集群下拉只展示可访问集群，不再提供“全部集群”选项。
- 首页和所有子页在未指定 `cluster_id` 时默认使用该默认集群；如果默认集群不在当前用户的可访问范围内，回退到其第一个可访问集群。
- 页面和 API 未登录时：页面跳转 `/login/`，API 返回 JSON 401；无权限时返回 403。
- 登录页、`/healthz`、`/static/*` 公开；登录后未改初始密码会被中间件拦截。

会话与 Cookie 关键配置：

```bash
DJANGO_COOKIE_SECURE=true                 # HTTPS 环境必须为 true
SESSION_COOKIE_AGE=43200                  # 12 小时
DJANGO_CSRF_TRUSTED_ORIGINS=https://ci-dashboard.example.com
```

Django Session 默认使用数据库。Prometheus 查询缓存通过 `REDIS_URL` 在 Web 与 Agent 之间共享；**生产环境 `DJANGO_DEBUG=false` 时必须配置 `REDIS_URL`，否则启动失败**，本地 DEBUG 可使用进程内缓存。

### 集群凭证与多集群

- 集群 Token 使用 `CLUSTER_CREDENTIAL_KEY` 加密；未配置时从 `DJANGO_SECRET_KEY` 派生并打印警告。生产环境应设置独立的 Fernet key：

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

- 每个集群独立配置告警阈值、Webhook、消息模板和去重状态。
- 中央 Prometheus 场景下，为每个集群配置 `prometheus_cluster_label` 与 `prometheus_cluster_value`，查询会追加对应 matcher。
- Dashboard 可查看「全部可访问集群」或单独选择某个集群；Pod 详情携带集群 ID。
- 新增/修改集群后重启 Agent；Agent 会为所有 `enabled=true` 的集群启动 watcher。

### Webhook SSRF 防护

告警 Webhook 在保存和发送前都会校验：

- 只允许 `http` / `https`
- 禁止 URL 内嵌用户名/密码
- 禁止服务端跟随重定向
- 默认拒绝回环、内网、链路本地和保留地址
- 如需内网 Webhook，必须配置允许主机：

```yaml
SECURITY:
  WEBHOOK_ALLOWED_HOSTS:
    - "alertmanager.monitoring.svc"
  WEBHOOK_ALLOW_PRIVATE: false
```

配置了允许列表后，只有列表中的主机可以发起请求；允许列表中的主机可以使用内网地址。也可以通过环境变量 `WEBHOOK_ALLOWED_HOSTS`、`WEBHOOK_ALLOW_PRIVATE` 覆盖。

发送前会再次做 DNS 解析和地址检查，降低 DNS rebinding 风险；但最稳妥的方式仍是配合网络策略和明确的主机白名单。

### Agent Leader 锁与心跳

Agent 使用数据库租约：

```yaml
AGENT:
  LEADER_LEASE_SECONDS: 60
  HEARTBEAT_INTERVAL_SECONDS: 15
  LEADER_RETRY_SECONDS: 15
```

- 多个 Agent 副本同时启动时，只有一个能获得 Leader 租约
- 其他副本保持 Standby，不会执行 Watch、采样、采集和告警
- Leader 定期续约；进程崩溃后租约过期，Standby 可自动接管
- 页面会通过 `Agent 离线` 横幅提示最后心跳时间
- `/healthz` 返回 `agent_online`，可用于探针或外部监控

### Redis 共享缓存

默认使用进程内 LocMemCache。配置 `REDIS_URL` 后，Web 多个 worker 和 Agent 共享 Prometheus 查询缓存：

```bash
REDIS_URL=redis://redis.database.svc:6379/0
```

没有设置 `REDIS_URL` 时仍可运行，但每个进程缓存独立。

### Prometheus Recording Rules

安装 [deploy/prometheus-rules.example.yaml](deploy/prometheus-rules.example.yaml) 后，在 `config.yaml` 开启：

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

开启后，水位页和告警优先读取 recording rule；如果 record 指标为空且 `FALLBACK_TO_RAW_KSM=true`，自动回退到原始 KSM 查询。

## 部署

> 阿里云**私网**生产部署（ACK + 私网 ALB + 现有 VPC/DNS + RDS/Redis 高可用）见 [deploy/aliyun-production-deployment.md](deploy/aliyun-production-deployment.md)。
> 从第一步到上线的分步操作手册见 [deploy/aliyun-private-step-by-step.md](deploy/aliyun-private-step-by-step.md)。

### Docker

```bash
docker build -t ci-pod-dashboard:latest .
docker run --rm -p 8000:8000 \
  -v "$(pwd)/config.yaml:/app/config.yaml:ro" \
  -e DJANGO_DEBUG=false \
  -e DJANGO_SECRET_KEY=replace-me \
  -e DB_ENGINE=django.db.backends.postgresql \
  -e DB_NAME=ci_dashboard \
  -e DB_USER=ci_dashboard \
  -e DB_PASSWORD=replace-me \
  -e DB_HOST=postgres.example \
  ci-pod-dashboard:latest
```

镜像入口默认执行 `migrate`，可通过 `RUN_MIGRATIONS=false` 关闭。

### Kubernetes

1. 修改 `deploy/rbac.yaml`，创建 ServiceAccount 和 Pod `get/list/watch` 权限。

如果只 watch 一个固定 namespace，建议把 ClusterRole/ClusterRoleBinding 换成该 namespace 下的 Role/RoleBinding。

2. 修改 `deploy/app.example.yaml`：
   - 镜像地址
   - ConfigMap 中的 Prometheus、namespace、label selector
   - PostgreSQL 地址和 Secret
   - Ingress/域名

3. 部署前先建库表：

```bash
python manage.py migrate
```

或使用镜像自带入口。多 Web 副本时，建议使用独立 migration Job，并给 Web/Agent 设置 `RUN_MIGRATIONS=false`，避免并发迁移。

4. Agent 多副本运行时通过数据库租约自动选主，只有一个 Leader 执行 Watch/采集/告警，其余保持 Standby。生产仍建议至少保留 1 个副本，必要时可运行 2 个副本做故障接管。

5. 反向代理使用 HTTPS 时，如果浏览器 POST 设置接口被 CSRF 拒绝，配置：

```bash
DJANGO_CSRF_TRUSTED_ORIGINS=https://ci-dashboard.example.com
```

## 保留期与存储

数据库只保存 Pod 删除后无法再从 Prometheus 补查的元数据：

- Pod 名称、namespace、集群、pipeline / build 标签
- 创建/结束时间、request / limit
- 生命周期内 CPU / Memory 峰值、P95 / P99 与样本数
- 终止原因、exit code、重启次数、OOMKilled / Evicted、Pending 时长

完整 CPU/Memory 曲线不写入数据库。打开详情页时通过 PromQL 从 Prometheus 获取，并按 Pod + 时间窗口缓存：

- 运行中 Pod：缓存 `CACHE_TTL_SECONDS`（默认 30s）
- 已结束 Pod：缓存 `QUERY.DETAIL_CACHE_TTL_SECONDS`（默认 600s）
- 生产环境设置 `REDIS_URL` 后使用 Redis；本地 DEBUG 使用 LocMem

超出 Prometheus 保留期的已结束 Pod 仍可显示峰值、P95/P99、分类和生命周期信息，但曲线不可恢复。

## 已知限制

- Watch 只能观察 Agent 在线期间出现的 Pod。Agent 停机期间“创建后又删除”的 Pod 无法从 K8s API 补回；如果之前已经写入 `PodRecord`，重启后的 reconcile 会将其结束并尝试从 Prometheus 补齐。
- 完成后采集依赖 Prometheus 保留期。如果 Prometheus 指标在采集重试完成前就被删除，该 Pod 会进入采集失败状态。
- 所有详情页曲线都按需查询 Prometheus；已结束 Pod 超出 Prometheus 保留期后，曲线无法从数据库恢复。
- 运行中峰值是 60s 采样近似值，Pod 结束后会重新计算全生命周期精确峰值。
- 每日水位快照依赖 Agent 运行；Agent 启动时会补最近 `SNAPSHOT_BACKFILL_DAYS` 天，之后每分钟检查缺失日期。若 Prometheus 无数据，Agent 会按冷却时间重试。
- 分类详情搜索会匹配流水线名、Build ID 和 Pod 名称（不区分大小写）。
- 多 Agent 副本可以同时运行，但数据库租约只允许一个 Leader；其余为 Standby。
- 新集群或集群凭证变更后需要重启 Agent；Agent 启动时会创建所有启用集群的 watcher。
- 中央 Prometheus 若没有集群标签，不同集群可能混合查询；此时应为每个集群配置独立 Prometheus URL，或配置唯一集群标签。
- 集群 Token 加密依赖 `CLUSTER_CREDENTIAL_KEY`；更换该 key 后旧 Token 无法解密，需要重新填写。
- 前端 Tailwind CSS 是本地预编译文件。如果修改页面并新增 Tailwind class，需要重新生成 `pods/static/pods/css/tailwind.css`。
- 集群调度水位依赖 KSM requests / allocatable 指标；指标缺失时水位页会显示友好错误。
- Webhook URL 由服务端发起请求，部署时应限制为可信地址，避免被滥用为 SSRF。
- 分类规则变更会对历史 Pod 按当前规则重新分类；`PodRecord.category` 字段是 Agent 写入时的快照，不作为 Web 分组依据。

## 测试

```bash
python manage.py test
python manage.py check
```

覆盖：

- 默认分类和自定义分类的优先级、阈值、兜底、N/A 行为
- PromQL 构造与容器过滤
- 时间范围校验
- Kubernetes Pod 解析、运行/结束事件、reconcile
- 完成后采集、失败重试状态、运行中峰值采样
- 数据库汇总、已完成详情、运行中实时详情
- 保留期清理
- 设置 API 与 CSRF 页面
- 分类 CRUD API
- 集群调度水位周期采样、单日曲线、多日 Max/Avg 聚合
- 逐集群告警配置、消息模板和 Webhook 去重（告警设置不再位于水位页）
- 每日水位快照、历史日期回退和图表阈值高亮
- request/build_id 解析、分类详情与流水线模糊搜索
- 会话登录/登出、强制改密、功能权限、集群访问隔离
- Webhook SSRF 策略、Agent 租约/心跳和 Recording Rules 回退
