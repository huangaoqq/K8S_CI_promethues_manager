# Claude Code 接手开发 Prompt

> 项目：K8S CI Pod 资源分析看板  
> 文档更新时间：2026-12-02  
> 适用对象：后续接手本项目的 Claude Code / 开发人员

---

## 0. 你的工作方式

你正在接手一个已经持续开发多轮的项目。请先完整阅读本文档，再检查代码、数据库和运行状态；不要从零重新设计，不要擅自替换现有架构。

工作原则：

1. 先读相关文件，不要直接大改。
2. 修改前确认是否影响：数据源边界、多集群权限、Agent 线程/租约、迁移兼容性、P95/P99 与建议口径、导航与返回行为。
3. 每次后端修改后运行：
   ```bash
   .venv/Scripts/python.exe manage.py check
   .venv/Scripts/python.exe manage.py makemigrations --check --dry-run
   .venv/Scripts/python.exe manage.py test pods
   ```
4. 不做无关重构；优先增量完成用户明确提出的需求。
5. 当前目录不是 git 仓库，不要执行 commit/push，除非用户明确要求。
6. 不要重置真实 admin 密码；测试权限请创建临时用户并在测试后删除。
7. UI 保持中文、深色运维风格、无公网 CDN、无 React/Vue/SPA 构建链。

---

## 1. 项目定位

这是一个面向内部 DevOps 工程师的 **CI/CD Pod 资源分析与优化平台**，不是通用监控平台。

它主要回答：

- 哪些流水线的 Pod 资源紧张或浪费？
- 某个 Pipeline / Build 的 Pod 全生命周期情况如何？
- request / limit 应该调整到多少？
- 某一天、某几天或当前周期的集群调度水位如何？
- 集群应该扩容、缩容还是定时弹性扩缩容？
- 大模型基于历史水位能给出什么容量建议？

Grafana 负责通用指标可视化和告警；本系统负责：

- CI Pod 生命周期档案
- P95/P99 与 request/limit 优化建议
- 流水线维度资源报告
- 每日与周期水位数据
- 容量规划与大模型分析
- 多集群权限和后续治理能力

**不要扩展成通用监控、日志、完整告警或 Grafana 替代品。**

---

## 2. 技术栈与硬约束

- 后端：Django 6.0.x
- Python：本地 `.venv`，Python 3.15
- 前端：原生 HTML + 本地预编译 Tailwind CSS + 本地 Chart.js
- 禁止引入 React/Vue/SPA 构建链
- 禁止依赖公网 CDN
- 数据库：本地 SQLite `dashboard.sqlite3`；生产推荐 PostgreSQL
- 缓存：本地可 LocMem；生产 `DJANGO_DEBUG=false` 时必须配置 `REDIS_URL`
- 指标源：Prometheus HTTP API
- K8S 数据源：Kubernetes API Server Watch
- 后台 Agent：Django management command `run_agent`
- UI 语言：中文，深色运维风格

架构必须保持 Web 与 Agent 分离：

- 不要把 K8S Watch 放进 Web 进程
- 不要让 Web worker 执行长时间采集任务
- Agent 使用数据库 Leader Lease，只有一个活跃 Leader
- 不要破坏多集群隔离
- 不要改变现有数据源边界

当前 Agent 线程：

```text
running-sampler
finished-collector
retention-cleanup
watermark-alert
watermark-sampler
watermark-snapshot
```

新增后台任务时，不要重复起多套 Watch/采集；需要时复用现有线程模型。

---

## 3. 当前状态（截至 2026-12-02）

### 迁移与测试

- 迁移已应用到 `0016_cluster_prometheus_password_encrypted_and_more`
- 测试数量：122，全部通过
- `manage.py check` 通过
- `makemigrations --check --dry-run` 无漂移

### 本地数据库

- 12 条 `PodRecord`：4 running / 8 finished
- 3 条 `WatermarkSnapshot`
- 26 条 `WatermarkSample`
- 4 条 `CapacityAnalysis`
- 1 个集群：`default`，enabled=True，is_default=True
- 1 个用户 profile
- 默认分类：A 资源紧张 / B 资源浪费 / C 普通
- 保留天数：20 天
- `LLMSetting` 当前 active_provider=deepseek，DeepSeek URL/Key 已配置；千问尚未配置 Key
  - **不要在输出、日志或文档中打印 API Key**
  - **不要覆盖用户已保存的 DeepSeek 配置**
- 真实 admin 密码已修改，`must_change_password=False`
  - **不要重置真实 admin 密码**

### 运行状态

- Web：`0.0.0.0:8000`
- Agent：`run_agent --no-watch`，持有 Leader 租约
- 本地 mock Prometheus：`http://127.0.0.1:9099`（可选，外部进程）
- 本地没有真实 K8S Watch，因此不会有新的真实 Watch 生命周期事件

---

## 4. 架构与数据流

```text
K8s API Server ── Watch ─────────────────────────────► PodRecord
Prometheus ── 运行中采样 / 完成后采集 / 水位采样 ─────► PodRecord
                                                       WatermarkSample
                                                       WatermarkSnapshot
                                                       CapacityAnalysis

Django Web ── 汇总/流水线/清单 ───────────────────────► 只读数据库
          ── Pod 详情 ────────────────────────────────► Prometheus + Redis/LocMem
          ── 集群水位 ────────────────────────────────► 数据库周期采样
          ── 容量规划 ────────────────────────────────► Redis 当日分析 / DB 分析
          ── 大模型分析 ─────────────────────────────► OpenAI 兼容接口
```

### 数据源边界

- `/pipelines`、`/pipeline`：只读数据库，不查 Prometheus
- 首页汇总：只读数据库
- 流水线规格优化清单 `/pipeline-specs`：只读数据库
- 运行中 Pod 详情：实时 Prometheus
- 已结束 Pod 详情：始终查 Prometheus 历史窗口，结果写入详情缓存；不再读数据库曲线
- `/cluster` 水位页：只读数据库周期采样
- `/capacity` 页面：只展示最近/当日大模型分析；分析触发时从数据库读取全部每日水位快照
- `/capacity` 大模型生成：读取 `WatermarkSnapshot`，可补充当前容量上下文（会查 Prometheus current）

### 多集群

- 所有查询按用户可访问集群过滤
- 默认集群由 `Cluster.is_default` 标记
- 首页集群下拉不再有“全部集群”
- 未指定 `cluster_id` 时默认使用默认集群；默认集群不可访问时回退到用户第一个可访问集群
- 子页链接、筛选、时间预设、返回按钮必须继续保留 `cluster_id`

---

## 5. 核心数据模型

### Cluster

关键字段：

- `name`, `enabled`, `is_default`
- `auth_mode`, `api_server`, `bearer_token_encrypted`, `verify_ssl`
- `prometheus_url`, `prometheus_cluster_label`, `prometheus_cluster_value`
- `prometheus_username`, `prometheus_password_encrypted`
- `namespaces`
- `watermark_sample_interval_seconds`（默认 600s，最小 60s）
- `watermark_cpu_threshold_pct` / `watermark_memory_threshold_pct`（图表阈值，独立于告警）
- `last_watch_at`, `last_error`

说明：

- Prometheus Basic Auth 按集群覆盖全局 `PROMETHEUS_USERNAME/PASSWORD`
- 集群管理页不再维护 Label Selector / 流水线标签 / Build ID 标签
- `Cluster.ensure_default()` 保证最多一个启用的默认集群

### PodRecord

存 Pod 删除后无法从 Prometheus 补查的元数据：

- 身份：`cluster`, `uid`, `namespace`, `name`
- 业务：`pipeline`, `build_id`, `labels`, `node_name`
- 时间：`created_at`, `started_at`, `finished_at`, `last_seen_at`
- Spec：`container_summary`
- request/limit：`cpu_request_cores`, `memory_request_bytes`, `cpu_limit_cores`, `memory_limit_bytes`
- 峰值：`cpu_peak_cores`, `memory_peak_bytes`, `cpu_peak_pct`, `memory_peak_pct`
- 百分位：`cpu_p95_cores`, `cpu_p99_cores`, `memory_p95_bytes`, `memory_p99_bytes`, `*_sample_count`
- 分类：`category`（Agent 写入时点值，Web 读取时重新计算）
- 生命周期：`scheduled_at`, `pending_seconds`, `termination_reason`, `termination_message`, `exit_code`, `restart_count`, `oom_killed`, `evicted`, `last_termination_reason`, `container_status_summary`
- 采集状态：`collection_status`, `collection_attempts`, `collection_error`, `collection_warning`, `next_collection_at`, `collected_at`

**重要：旧记录生命周期字段可能为空/None，必须显示“未知”，不能把 None 当成 0 次重启或健康。**

### WatermarkSnapshot

- 每集群每天一条
- `date`, `payload`
- payload 内含旧版 300s 序列 / summary / warnings
- 主要用于容量规划、LLM 多日回退、历史兼容

### WatermarkSample

- 每集群按周期写入一条全 Pod 水位点
- `sampled_at`, `cpu_pct`, `memory_pct`, `metric_style`
- `(cluster, sampled_at)` 唯一
- 集群水位单日图直接读取它；多日图按天聚合 Max/Avg
- 不再有 Running-only 曲线

### UserProfile

- 权限：`can_view_dashboard`, `can_manage_categories`, `can_view_watermark`, `can_manage_alerts`, `can_manage_retention`
- `must_change_password`
- `allowed_clusters`
- 流水线规格优化规则（每用户独立）：
  - `pipeline_cpu_max_pct`
  - `pipeline_cpu_min_pct`
  - `pipeline_cpu_suggested_pct`
  - `pipeline_memory_max_pct`
  - `pipeline_memory_min_pct`
  - `pipeline_memory_suggested_pct`

### DashboardSetting

- 单例
- `retention_days`：当前 20 天，全局生效
- 清理范围：已结束 `PodRecord`、`WatermarkSnapshot`、`WatermarkSample`、`CapacityAnalysis`
- 运行中 Pod 不物理删除

### LLMSetting

- 单例
- 双提供商：DeepSeek / 千问
- 每个提供商独立保存：URL、加密 API Key、模型、超时
- URL/模型/超时可以来自数据库、环境变量或 `config.yaml` 默认值
- 当前 DeepSeek 已配置；千问未配置 Key
- 容量规划弹窗会从数据库回填 URL、模型、超时和 API Key；有权限的用户可修改后重新保存

### CapacityAnalysis

- 每集群大模型分析记录
- `status`, `provider`, `model`, `snapshot_count`, `base_url`, `result`, `error`, `created_at`
- 页面优先展示当日 Redis 缓存，Redis 缺失时回退到最近一条 DB 记录
- 按保留期清理

### AgentLease

- 单例数据库租约
- `instance_id`, `hostname`, `pid`, `heartbeat_at`, `expires_at`
- Web 用它判断 Agent 在线/离线

---

## 6. 后端模块职责

| 文件 | 职责 |
| --- | --- |
| `pods/models.py` | Cluster / UserProfile / PodRecord / WatermarkSnapshot / WatermarkSample / LLMSetting / CapacityAnalysis / AlertSetting / DashboardSetting / AgentLease |
| `pods/k8s_watcher.py` | K8S Watch、Pod 生命周期解析、终态合并、reconcile |
| `pods/collector.py` | 运行中峰值采样、结束后 Prometheus 采集、P95/P99、保留期清理 |
| `pods/recommendations.py` | P95/P99 request/limit 建议 + 生命周期风险 |
| `pods/pipeline_report.py` | `/pipelines`、`/pipeline` 的 DB-only 资源报告 |
| `pods/spec_optimization.py` | 流水线规格优化规则、单 Pod 计算、Pod 明细报表 |
| `pods/spec_export.py` | 规格优化清单 Excel 导出 |
| `pods/services.py` | 首页汇总、分类详情、Pod 详情、Prometheus 详情缓存 |
| `pods/watermark.py` | 水位周期采样、单日/多日 API、每日快照、告警、阈值设置 |
| `pods/capacity.py` | 原有容量算法（现在主要作为 LLM 上下文，不再直接展示在容量页） |
| `pods/capacity_llm.py` | 双提供商 LLM 设置、快照压缩、Prompt、LLM 调用、Redis 当日缓存 |
| `pods/classification.py` / `category_service.py` | 资源分类规则 |
| `pods/cluster_runtime.py` | 每集群 K8s client、Prometheus URL/matcher/认证 |
| `pods/authz.py` | 登录、权限、可访问集群、默认集群解析 |
| `pods/config.py` | YAML/环境变量配置加载与校验 |
| `pods/prometheus.py` | Prometheus HTTP 客户端 + Django Cache |
| `pods/management/commands/run_agent.py` | Agent 线程编排、Leader 租约 |
| `pods/views.py` | 页面、API、权限边界、错误处理 |

---

## 7. 页面与 API

### 页面

| 路径 | 说明 |
| --- | --- |
| `/` | 首页分类汇总 + 导航 + 集群选择 + 规格优化规则弹窗 + 容量规划弹窗 |
| `/pod/<name>` | Pod 详情：数据库元数据 + Prometheus 时序 + 生命周期 |
| `/category/<key>` | 分类详情 |
| `/pipelines` | P95/P99 流水线资源优化报表 |
| `/pipeline` | 单条流水线 P95/P99 Pod 明细 |
| `/pipeline-specs` | 流水线规格优化清单（按 Pod 逐行） |
| `/pipeline-specs/export` | 下载当前清单 Excel |
| `/capacity` | 只展示大模型容量分析 |
| `/cluster` | 集群调度水位：单日/日期范围、采样周期、图表阈值 |
| `/manage/clusters/` | 集群管理（含默认集群、Prometheus Basic Auth） |
| `/manage/users/` | 用户与集群权限 |

### 关键 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/pod_summary` | 首页汇总，只读数据库 |
| GET | `/api/pod_detail` | Pod 详情，运行中实时 / 已结束历史 Prometheus |
| GET/POST | `/api/settings` | 保留天数 |
| GET/POST | `/api/categories` | 分类规则 |
| GET | `/api/cluster_watermark?start_date=&end_date=` | 水位单日/多日 |
| GET/POST | `/api/watermark_sample_settings` | 采样周期 + 图表阈值 |
| GET/POST | `/api/alert_settings` | 后台告警配置（页面已无入口） |
| GET/POST | `/api/pipeline_optimization_rule` | 当前用户规格优化规则 |
| GET/POST | `/api/capacity_llm_settings` | DeepSeek/千问配置，需 `can_manage_alerts`，会回填 Key |
| POST | `/api/capacity_llm_analysis?cluster_id=` | 保存配置、Redis 当日缓存、必要时调用大模型 |
| GET | `/healthz` | 健康检查 / Agent 在线 |

---

## 8. 关键业务口径

### 资源分类

- CPU% = CPU peak / CPU limit
- Memory% = Memory peak / Memory limit
- request 不参与分类
- 按 `ResourceCategory.priority` 命中第一条
- 分类规则变更不影响历史原始数据，Web 读取时重新计算

### P95/P99 建议

- request = P95 × 1.2
- limit = max(P99 × 1.5, 峰值 × 1.1)
- 运行中 Pod 只有增量峰值，置信度降级
- 生命周期风险码：`oom_killed`, `evicted`, `high_restart_count`（≥3）, `long_pending`（≥300s）

### 流水线规格优化清单

- 首页导航“生成流水线规格优化清单”打开规则弹窗
- 规则按用户保存：
  - CPU/Memory 最大安全阈值、最小安全阈值、建议值
  - 都是“Pod 全生命周期峰值 / 当前 request”的百分比
- 峰值占比 > 最大阈值或 < 最小阈值时：
  ```text
  建议 request = 峰值 ÷ (建议值% / 100)
  ```
- 例如峰值 1.2 core、建议值 60% → 建议 request = 2.0 core
- 只统计已结束 Pod
- 页面按 Pod 逐行展示，同一流水线可有多个 Pod 行
- Excel 导出为 Pod 级清单 + 规则与汇总

### 集群调度水位

- Agent 按每集群 `watermark_sample_interval_seconds` 周期采样，最小 60s
- 只采样全 Pod（Pending + Running），不再展示 Running-only
- 单日：按采样点画图
- 多日：日 Max 图 + 日 Avg 图
- 图表 CPU/Memory 阈值来自 `Cluster.watermark_*_threshold_pct`，只影响曲线高亮
- 超过阈值的线段红色加粗
- `/cluster` 页面已移除「告警设置」入口；后台告警仍通过 `AlertSetting` 运行

### 容量规划大模型

- 支持 DeepSeek / 千问双提供商
- 配置保存在 `LLMSetting`，API Key 加密
- 环境变量可作为回退：
  - `LLM_BASE_URL / LLM_MODEL / LLM_TIMEOUT / LLM_API_KEY`
  - `QWEN_BASE_URL / QWEN_MODEL / QWEN_TIMEOUT / QWEN_API_KEY`
- Prompt 原则：
  1. 某个小时/时间段在 ≥80% 可用日 >95% → 每日定时弹性扩缩容，并给出具体数据
  2. 某个星期几在 ≥80% 该星期几样本 >95% → 周几定时弹性扩缩容
  3. 无规律时计算 >95% 分钟数占比，任一资源 >10% → 扩容，并给出扩容数据
- 分析数据：全部 `WatermarkSnapshot`，压缩为日统计 + 24 小时最大值，最多最近 90 天
- Redis 缓存：
  ```text
  capacity-llm:<cluster_id>:<provider>:<local_date>:<url+model hash>
  ```
  TTL 到当天 24:00；同日重复点击直接返回缓存，不重复调用大模型
- `/capacity` 页面只展示大模型分析，不再展示旧容量算法明细/表格
- `CapacityAnalysis` 作为 DB 历史回退

### 保留期

- `DashboardSetting.retention_days` 当前 20 天，所有集群统一
- Web 查询立即按保留期隐藏
- Agent `retention-cleanup` 每小时清理：
  - 已结束 `PodRecord`
  - `WatermarkSnapshot`
  - `WatermarkSample`
  - `CapacityAnalysis`
- 运行中 Pod 不物理删除

### 默认集群

- `Cluster.is_default`
- 集群管理页勾选“设为默认集群”
- 系统保证最多一个启用默认
- 首页集群下拉无“全部集群”
- 未指定 `cluster_id` 的页面/API 使用默认集群
- 默认集群不可访问时回退到用户第一个可访问集群

---

## 9. 本地运行与验证

### 启动 Web

```bash
PROMETHEUS_URL=http://127.0.0.1:9099 \
  .venv/Scripts/python.exe manage.py runserver 0.0.0.0:8000 --noreload
```

### 启动 Agent

```bash
PROMETHEUS_URL=http://127.0.0.1:9099 \
  .venv/Scripts/python.exe manage.py run_agent --no-watch
```

注意：

- 不要同时启动多个 Agent
- 修改 Python 后必须重启 Web
- 修改模板后也建议重启 Web，不要依赖 `--noreload` 进程自动感知
- 修改 JS 后提升模板中的 `?v=` 版本

### 验证命令

```bash
.venv/Scripts/python.exe manage.py showmigrations pods
.venv/Scripts/python.exe manage.py check
.venv/Scripts/python.exe manage.py makemigrations --check --dry-run
.venv/Scripts/python.exe manage.py test pods
```

### 页面冒烟

- `/`
- `/pipelines`
- `/pipeline?pipeline=...&cluster_id=...`
- `/pipeline-specs`
- `/capacity?cluster_id=...`
- `/cluster?cluster_id=...`
- `/category/A?cluster_id=...`
- `/pod/<name>?cluster=...`
- `/manage/clusters/`
- `/manage/users/`

---

## 10. 测试地图

| 文件 | 覆盖 |
| --- | --- |
| `tests.py` | 分类、配置、集群运行时、页面/API 基础、设置 |
| `tests_agent.py` | Watch 解析、生命周期、采集、保留期、水位样本/分析清理 |
| `tests_optimization.py` | P95/P99 建议、流水线报告、容量算法、页面 |
| `tests_spec_optimization.py` | 规格优化规则、Pod 级报表、Excel、页面 |
| `tests_watermark.py` | 水位采样、单日/多日、阈值、告警 |
| `tests_capacity_llm.py` | LLM 配置、快照压缩、Prompt、双提供商、Redis 缓存、容量页 |
| `tests_services.py` | 首页汇总、分类详情、Pod 详情、默认集群 |
| `tests_security.py` | 权限、集群访问、集群管理、默认集群、Prometheus 认证 |

---

## 11. 绝对不要破坏的东西

1. **Tailwind 是预编译文件**
   - 新的任意值 class 可能不存在
   - 新样式优先写在模板 `<style>` 或内联 style

2. **静态资源缓存版本**
   - 修改 JS 后同步提升模板中的 `?v=`

3. **`runserver --noreload`**
   - 修改 Python 后必须重启 Web
   - 修改模板后也建议重启

4. **不要重置 admin 密码**
   - 本地真实 admin 密码已修改

5. **不要覆盖 LLM 配置和 Key**
   - 当前 DeepSeek 已配置
   - 不要在日志/输出/文档中打印 Key

6. **不要破坏数据源边界**
   - `/pipelines`、`/pipeline`、`/pipeline-specs`、首页汇总：只读数据库
   - `/cluster`：只读数据库周期采样
   - 运行中详情：Prometheus 实时
   - 已结束详情：Prometheus 历史 + 缓存
   - 容量页：只展示大模型分析

7. **不要破坏多集群隔离**
   - 所有查询按 `allowed_clusters` 过滤
   - 后端必须继续校验显式 `cluster_id`

8. **不要恢复“全部集群”**
   - 首页下拉只列具体集群
   - 未指定集群时使用默认集群

9. **不要破坏刚完成的导航行为**
   - 首页第二行导航
   - `cluster_id` 贯穿
   - 子页隐藏集群选择
   - `data-back` 返回真实上一页
   - 子页只显示用户名

10. **旧数据生命周期未知**
    - 空 `restart_count`、`termination_reason`、`oom_killed` 等显示“未知”
    - 不要用 0 / False 冒充健康

11. **不要重新引入数据库时序表**
    - `PodMetricSeries` 已删除
    - 曲线按需查 Prometheus + Redis/LocMem

12. **运行中 Pod 不按保留期删除**
    - 避免活跃 Pod 被 Watch 反复重建

13. **LLM 调用安全**
    - URL 校验、禁止重定向、超时
    - API Key 加密
    - 权限受限用户才可读取回填 Key

14. **不要在 `/pipelines`、`/pipeline`、`/pipeline-specs` 页面加载时查 Prometheus**
    - 生命周期/P95/P99 数据来自数据库

---

## 12. 已知未完成 / 建议后续

- 本地 Agent 使用 `--no-watch`，真实 Watch 生命周期仍需在可访问 K8S 环境中验证。
- 生产必须配置 `REDIS_URL`；本地 LocMem 不跨进程共享。
- 当前 LLM 分析在 Web 请求内同步执行，超时由 `LLM.TIMEOUT_SECONDS` 控制；如生产 LLM 很慢，可考虑后台任务化（不要直接塞进 Agent Watch 线程）。
- 容量页目前没有“一键重新分析”按钮；重新分析通过首页“容量规划”弹窗触发。
- `/pipelines` 旧 P95/P99 报表仍保留在代码中，但首页已改为规格优化清单入口。
- 当前数据库已有用户真实 DeepSeek 配置和分析记录，测试时不要覆盖；如需测试请新建临时集群/用户或使用回滚事务。
- 如需进一步治理：按集群容量参数、CSV 导出、策略门禁、CI 系统集成、SSO/OIDC、操作审计，应单独立项，不要混入当前维护任务。

---

## 13. 交付说明要求

每次修改完成后至少说明：

1. 改了哪些文件
2. 新增/修改的迁移
3. 新增/修改的 API 字段
4. 测试结果
5. 旧数据如何显示
6. 是否需要重启 Web / Agent
7. 未完成或需要用户确认的问题

不要在没有明确要求时进入高风险闭环（自动改 YAML、提交 PR/MR、审批流、发布门禁）。
