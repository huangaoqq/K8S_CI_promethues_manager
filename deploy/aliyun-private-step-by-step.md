# K8S CI Pod 资源分析平台 · 阿里云私网分步部署手册

> 配套文档：[aliyun-production-deployment.md](aliyun-production-deployment.md)（架构、原理、完整 YAML）
> 本文只讲**执行顺序**：从第一步到完全上线，每一步都包含“目的 → 操作 → 验证 → 失败处理”。
> 部署边界：**纯私网，不创建公网 ALB / EIP / 公网域名，不需要 ICP 备案。**
> 建议：严格按顺序执行；每一步验证通过后再进入下一步。

---

## 0. 开始前：准备参数和工具

### 0.1 填写参数表

先把下面参数整理好，后续命令直接替换。不要把这些值提交到 Git。

| 参数 | 示例 | 说明 |
|---|---|---|
| `REGION` | `cn-hangzhou` | 阿里云地域 |
| `NS` | `ci-dashboard` | Kubernetes 命名空间 |
| `DOMAIN` | `ci.ops.example.com` | 私网域名 |
| `ACR_REGISTRY` | `registry-vpc.cn-hangzhou.aliyuncs.com` | 集群拉取镜像用的 VPC 端点 |
| `ACR_NAMESPACE` | `devops` | ACR 命名空间 |
| `IMAGE_TAG` | `20261202-1` | 镜像 tag，不要用 latest |
| `PULL_IMAGE` | `registry-vpc.../devops/ci-pod-dashboard:20261202-1` | Deployment 中使用的镜像 |
| `PUSH_IMAGE` | `registry.cn-hangzhou.../devops/ci-pod-dashboard:20261202-1` | 构建机推送用的镜像 |
| `RDS_HOST` | `rm-xxxxxxxx.pg.rds.aliyuncs.com` | RDS 内网地址 |
| `RDS_PORT` | `5432` | |
| `RDS_DB` | `ci_dashboard` | |
| `RDS_USER` | `ci_dashboard` | |
| `REDIS_HOST` | `r-xxxxxxxx.redis.rds.aliyuncs.com` | Redis 内网地址 |
| `REDIS_PORT` | `6379` | |
| `REDIS_DB` | `3` | 建议独立 DB index |
| `PROM_URL` | `http://prometheus.monitoring.svc:9090` | 不要带 `/api/v1` |
| `ALB_VSWITCH_A` | `vsw-xxxxxxxx-alb-a` | 私网 ALB，AZ-A |
| `ALB_VSWITCH_B` | `vsw-xxxxxxxx-alb-b` | 私网 ALB，AZ-B |
| `CERT_ID` | `cert-xxxxxxxx` | ACM 证书 ID，或内部 CA 证书 |
| `CI_NAMESPACE` | `ci-build` | CI Pod 所在命名空间 |
| `CI_LABEL_SELECTOR` | `env=ci-build` | CI Pod label selector |

### 0.2 设置 Shell 变量

在 **Git Bash / WSL / Linux / macOS** 中执行：

```bash
export REGION=cn-hangzhou
export NS=ci-dashboard
export DOMAIN=ci.ops.example.com
export ACR_REGISTRY=registry-vpc.cn-hangzhou.aliyuncs.com
export ACR_NAMESPACE=devops
export IMAGE_TAG=20261202-1
export PULL_IMAGE="$ACR_REGISTRY/$ACR_NAMESPACE/ci-pod-dashboard:$IMAGE_TAG"
export PUSH_IMAGE="registry.cn-hangzhou.aliyuncs.com/$ACR_NAMESPACE/ci-pod-dashboard:$IMAGE_TAG"
export RDS_HOST=rm-xxxxxxxx.pg.rds.aliyuncs.com
export RDS_PORT=5432
export RDS_DB=ci_dashboard
export RDS_USER=ci_dashboard
export REDIS_HOST=r-xxxxxxxx.redis.rds.aliyuncs.com
export REDIS_PORT=6379
export REDIS_DB=3
export PROM_URL=http://prometheus.monitoring.svc:9090
export ALB_VSWITCH_A=vsw-xxxxxxxx-alb-a
export ALB_VSWITCH_B=vsw-xxxxxxxx-alb-b
export CERT_ID=cert-xxxxxxxx
export CI_NAMESPACE=ci-build
export CI_LABEL_SELECTOR=env=ci-build

# 密码建议用 read -s 输入，避免出现在 shell history
read -s -p "RDS password: " DB_PASSWORD; echo
export DB_PASSWORD
read -s -p "Redis password: " REDIS_PASSWORD; echo
export REDIS_PASSWORD
```

> 密码不要直接写在命令行里，使用环境变量或临时文件，并在操作结束后清理 shell history。

### 0.3 检查工具和集群连接

```bash
kubectl version --client
kubectl config current-context
kubectl get nodes -o wide
```

预期：

- `kubectl` 能正常连接目标 ACK 集群；
- 节点分布在至少 2 个可用区（`ZONE` 列）；
- 节点状态全部 `Ready`。

失败处理：

- `Unable to connect`：检查 kubeconfig、集群 API Server 白名单、VPN/CEN；
- 节点只有一个 AZ：先扩容节点池到至少 2 AZ，再继续。

### 0.4 准备 Manifest 文件

在本地创建目录：

```bash
mkdir -p deploy/aliyun
```

从主文档复制对应 YAML，保存为以下文件。不要跳过文件名对应关系：

| 文件 | 来源 | 内容 |
|---|---|---|
| `00-namespace.yaml` | 主文档 9.1 | Namespace |
| `01-secret.yaml` | 主文档 9.2 | Secret（填真实值） |
| `02-configmap.yaml` | 主文档 9.3 | ConfigMap |
| `03-rbac.yaml` | 主文档 9.4 | ServiceAccount / Role / RoleBinding |
| `04-migrate-job.yaml` | 主文档 9.6 | 迁移 Job |
| `05-web.yaml` | 主文档 9.7 | Web Deployment + Service |
| `06-agent.yaml` | 主文档 9.8 | Agent Deployment + PDB |
| `07-alb-intranet.yaml` | 主文档 10.2 | AlbConfig + IngressClass + Ingress |
| `08-agent-lease-check.yaml` | 主文档 16.3 | Agent 租约检查 CronJob（可选） |

> 这些文件里包含占位符，请按第 0.1 节参数替换。`01-secret.yaml` 不要提交到 Git。

---

## 第一阶段：基础设施确认（Step 1 ~ Step 6）

### Step 1：创建命名空间

**目的**：后续所有资源都放在独立命名空间，便于权限、日志和清理。

```bash
kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f -
kubectl get namespace "$NS"
```

预期：

```text
NAME           STATUS   AGE
ci-dashboard   Active   5s
```

失败处理：

- 已存在：正常，继续；
- `Forbidden`：当前 kubeconfig 没有创建命名空间权限，换有权限的账号。

---

### Step 2：确认 ACK 节点跨可用区

**目的**：保证 Web/Agent 在单个 AZ 故障时仍能调度。

```bash
kubectl get nodes -o wide
kubectl get nodes -L topology.kubernetes.io/zone
```

预期：

- 至少 2 个节点处于 `Ready`；
- `ZONE` 至少覆盖 2 个可用区。

失败处理：

- 只有一个 AZ：在 ACK 控制台给节点池增加其他 AZ 的 vSwitch，并扩容节点；
- 节点 NotReady：检查节点安全组、VPC 路由、ACK 系统组件。

---

### Step 3：安装/确认 ALB Ingress Controller

**目的**：让 ACK 能根据 AlbConfig/Ingress 自动创建私网 ALB。

控制台操作：

1. 进入 ACK 集群；
2. 「运维管理」→「组件管理」；
3. 找到 **ALB Ingress Controller**；
4. 安装或确认已安装；
5. 确认集群 RAM 角色具备 ALB 管理权限。

验证：

```bash
kubectl get crd albconfigs.alibabacloud.com
kubectl get ingressclass
```

预期：

- CRD 存在；
- 能看到 `alb` 相关的 IngressClass（或后续自定义的 `alb-ci-intranet`）。

失败处理：

- 没有 CRD：组件未安装，回控制台安装；
- 创建 ALB 时报权限错误：给 ACK 集群 RAM 角色补充 ALB 权限。

---

### Step 4：确认 RDS PostgreSQL

**目的**：确认 Web/Agent 能连上数据库，且备份已开启。

控制台确认：

- RDS 为**高可用版**；
- 数据库 `ci_dashboard` 已创建；
- 账号 `ci_dashboard` 已创建；
- ACK 节点/Pod 网段已加入白名单；
- 自动备份 + PITR 已开启。

连通性验证（在 `$NS` 中启动临时 Pod）：

```bash
kubectl -n "$NS" run pg-test --rm -it --image=postgres:16 --restart=Never -- \
  env PGPASSWORD="$DB_PASSWORD" \
  psql -h "$RDS_HOST" -p "$RDS_PORT" -U "$RDS_USER" -d "$RDS_DB" -c "select 1;"
```

预期：

```text
 ?column?
----------
        1
(1 row)
```

失败处理：

- `timeout`：RDS 白名单、安全组、VPC 路由；
- `password authentication failed`：账号/密码错误；
- `database does not exist`：先创建数据库。

---

### Step 5：确认 Redis

**目的**：确认 Web/Agent 能连上 Redis；生产 `DEBUG=false` 时 Redis 是启动必需项。

```bash
kubectl -n "$NS" run redis-test --rm -it --image=redis:7 --restart=Never -- \
  env REDISCLI_AUTH="$REDIS_PASSWORD" \
  redis-cli -h "$REDIS_HOST" -p "$REDIS_PORT" ping
```

预期：

```text
PONG
```

失败处理：

- `NOAUTH`：密码错误或未传；
- `Connection refused/timeout`：白名单、安全组；
- TLS 实例：`redis-cli --tls ...`，同时应用使用 `rediss://`。

---

### Step 6：确认 Prometheus 和 KSM 指标

**目的**：确认详情页、水位页有数据源。

先确认 Pod 内能访问 Prometheus：

```bash
kubectl -n "$NS" run curl-test --rm -it --image=curlimages/curl --restart=Never -- \
  curl -sS "$PROM_URL/api/v1/query?query=up"
```

预期：返回 `"status":"success"`。

再确认 KSM 指标存在：

```bash
kubectl -n "$NS" run curl-test --rm -it --image=curlimages/curl --restart=Never -- \
  curl -sS -G "$PROM_URL/api/v1/query" \
  --data-urlencode 'query=count(kube_pod_container_resource_requests)'

kubectl -n "$NS" run curl-test --rm -it --image=curlimages/curl --restart=Never -- \
  curl -sS -G "$PROM_URL/api/v1/query" \
  --data-urlencode 'query=count(kube_node_status_allocatable)'
```

预期：`data.result[0].value[1]` 大于 0。

失败处理：

- `connection refused`：Prometheus 地址/端口/网络；
- 404：`PROM_URL` 带了 `/api/v1`，去掉；
- KSM 指标为空：安装/修复 kube-state-metrics，或让中心 Prometheus 采集 KSM。

---

## 第二阶段：镜像、配置与迁移（Step 7 ~ Step 11）

### Step 7：构建并推送镜像到 ACR

**目的**：让 ACK 能从 ACR 拉取镜像。

```bash
docker login "$ACR_REGISTRY"
docker buildx build \
  --platform linux/amd64 \
  -t "$PUSH_IMAGE" \
  --push .
```

验证：

```bash
docker manifest inspect "$PUSH_IMAGE" >/dev/null && echo "image ok"
```

或在 ACR 控制台确认镜像 tag 存在。

失败处理：

- `buildx` 不存在：安装 Docker Buildx；
- 推送 401：先 `docker login`；
- 集群拉取失败：确认 Deployment 使用 `$PULL_IMAGE`（VPC 端点），并配置 ACR 免密拉取或 `imagePullSecret`。

---

### Step 8：创建 Secret

**目的**：提供数据库、Redis、Django、集群凭证密钥。

编辑 `deploy/aliyun/01-secret.yaml`，至少包含：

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
  REDIS_URL: "redis://:<Redis 密码>@<REDIS_HOST>:6379/3"
```

生成密钥：

```bash
python -c "import secrets; print(secrets.token_urlsafe(64))"
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

应用并验证：

```bash
kubectl apply -f deploy/aliyun/01-secret.yaml
kubectl -n "$NS" get secret ci-dashboard-secrets
kubectl -n "$NS" get secret ci-dashboard-secrets -o jsonpath='{.data}' | python -m json.tool
```

预期：列出的 key 包含 `DJANGO_SECRET_KEY`、`CLUSTER_CREDENTIAL_KEY`、`DB_NAME`、`DB_USER`、`DB_PASSWORD`、`REDIS_URL`。

失败处理：

- `data` 下值不是预期：确认使用的是 `stringData`，或手动 base64；
- 应用报 Secret 不存在：命名空间是否一致。

> **立即备份 `CLUSTER_CREDENTIAL_KEY`**。更换后数据库里的集群 Token 将无法解密。

---

### Step 9：创建 ConfigMap

**目的**：提供 Prometheus、采集参数、水位和 SSRF 配置。

编辑 `deploy/aliyun/02-configmap.yaml`，重点确认：

- `PROMETHEUS_URL` 指向内网 Prometheus；
- `K8S_WATCH.NAMESPACES` 包含 `ci-build`；
- `K8S_WATCH.LABEL_SELECTOR` 与 CI Pod 一致；
- `SECURITY.WEBHOOK_ALLOW_PRIVATE=false`。

应用并验证：

```bash
kubectl apply -f deploy/aliyun/02-configmap.yaml
kubectl -n "$NS" get configmap ci-dashboard-config
kubectl -n "$NS" get configmap ci-dashboard-config -o jsonpath='{.data.config\.yaml}' | head -30
```

预期：能看到 `PROMETHEUS_URL` 和 `K8S_WATCH`。

失败处理：

- YAML 缩进错误：用主文档 9.3 的完整内容重新复制；
- ConfigMap 更新后 Pod 没变化：确认使用的是目录挂载，不是 `subPath`。

---

### Step 10：创建 RBAC

**目的**：让 Agent 能 Watch `ci-build` 命名空间的 Pod。

应用：

```bash
kubectl apply -f deploy/aliyun/03-rbac.yaml
```

验证：

```bash
kubectl auth can-i list pods -n "$CI_NAMESPACE" \
  --as=system:serviceaccount:ci-dashboard:ci-pod-agent
```

预期：

```text
yes
```

失败处理：

- `no`：检查 RoleBinding 的 `namespace`、`subjects[].namespace` 和 Role 规则；
- `namespace "ci-build" not found`：先创建 CI 命名空间，或改成实际命名空间。

> 如果 Agent 要 Watch 多个命名空间，为每个命名空间重复 Role/RoleBinding。

---

### Step 11：执行数据库迁移

**目的**：建表、创建 `default` 集群和初始 `admin` 账号。

应用 Job：

```bash
kubectl apply -f deploy/aliyun/04-migrate-job.yaml
kubectl -n "$NS" wait --for=condition=complete \
  job/ci-dashboard-migrate-20261202 --timeout=10m
kubectl -n "$NS" logs job/ci-dashboard-migrate-20261202
```

预期：

- Job 状态 `Complete`；
- 日志出现 `Applying pods.0001_initial... OK` 到 `0008... OK`；
- 没有数据库连接错误。

失败处理：

```bash
kubectl -n "$NS" describe job ci-dashboard-migrate-20261202
kubectl -n "$NS" logs job/ci-dashboard-migrate-20261202 --tail=200
```

常见原因：

- RDS 连接失败：Secret/白名单/路由；
- `config.yaml` 找不到：Job 的 ConfigMap 挂载路径；
- 迁移锁冲突：确认没有其他 Pod 同时迁移。

修复后重新执行：删除旧 Job，改一个新名字再 apply（Job 不可重复执行）。

> 此步会创建 `admin / 123`（强制改密）。此时 Web 尚未暴露，先继续下一步。

---

## 第三阶段：Web 与 Agent（Step 12 ~ Step 14）

### Step 12：部署 Web

**目的**：启动 Django + Gunicorn，先只在集群内验证。

应用：

```bash
kubectl apply -f deploy/aliyun/05-web.yaml
kubectl -n "$NS" rollout status deployment/ci-dashboard-web --timeout=5m
kubectl -n "$NS" get pods -l app=ci-dashboard-web -o wide
```

预期：

```text
NAME                                READY   STATUS    ...
ci-dashboard-web-xxxxxxxxx-xxxxx    1/1     Running
ci-dashboard-web-xxxxxxxxx-yyyyy    1/1     Running
```

验证健康检查（Web 还没有 ALB，用 port-forward）：

```bash
kubectl -n "$NS" port-forward svc/ci-dashboard 8000:80
```

另开一个终端：

```bash
curl -sS -H "Host: $DOMAIN" http://127.0.0.1:8000/healthz
```

预期：

```json
{"status": "ok", "agent_online": false}
```

验证迁移和 Django 配置：

```bash
kubectl -n "$NS" exec deploy/ci-dashboard-web -- \
  python manage.py showmigrations pods

kubectl -n "$NS" exec deploy/ci-dashboard-web -- \
  python manage.py check
```

预期：

- `0001` 到 `0008` 全部 `[X]`；
- `System check identified no issues`。

失败处理：

- Pod `CrashLoopBackOff`：`kubectl logs`，重点看 `REDIS_URL`、数据库、`ALLOWED_HOSTS`；
- Pod 不 Ready：`kubectl describe pod`，重点看 readiness 是否 400；
- 400 `DisallowedHost`：确认探针带 `Host: $DOMAIN`，且 `DJANGO_ALLOWED_HOSTS` 包含 `$DOMAIN`。

> 此时 Web 只有 ClusterIP，没有 ALB，外网/办公网都访问不到，是安全的。

---

### Step 13：修改 admin 初始密码

**目的**：在开放 ALB 前移除 `admin/123`。

```bash
kubectl -n "$NS" exec -it deploy/ci-dashboard-web -- \
  python manage.py changepassword admin
```

输入一个临时强密码。此时 `must_change_password` 仍为 `True`，首次登录会强制改密。

验证（可选）：

```bash
kubectl -n "$NS" exec deploy/ci-dashboard-web -- python manage.py shell -c "
from django.contrib.auth.models import User
u = User.objects.get(username='admin')
print('password_is_123=', u.check_password('123'))
"
```

预期：

```text
password_is_123= False
```

失败处理：

- `exec` 无法交互：确认使用 `-it`，且 Pod 处于 Running；
- 忘记密码：用主文档 12.2 的 shell 方式重置。

---

### Step 14：部署 Agent

**目的**：启动 K8s Watch、采样、采集、水位快照和告警。

应用：

```bash
kubectl apply -f deploy/aliyun/06-agent.yaml
kubectl -n "$NS" rollout status deployment/ci-dashboard-agent --timeout=5m
kubectl -n "$NS" get pods -l app=ci-dashboard-agent -o wide
kubectl -n "$NS" logs deploy/ci-dashboard-agent --tail=100
```

预期日志：

```text
Agent acquired leader lease: instance=... host=... pid=...
Kubernetes watchers started for N enabled clusters
CI Pod agent is running as leader ...
```

验证租约：

```bash
kubectl -n "$NS" exec deploy/ci-dashboard-web -- python manage.py shell -c "
from django.utils import timezone
from pods.models import AgentLease
l = AgentLease.objects.filter(singleton_id=1).first()
print('hostname=', l.hostname if l else None)
print('expires_at=', l.expires_at if l else None)
print('online=', bool(l and l.expires_at and l.expires_at > timezone.now()))
"
```

预期：

```text
online= True
```

失败处理：

- 日志 `Cluster default client setup failed`：检查 `default` 集群的认证方式、API Server、Token/ServiceAccount；
- 日志 `Kubernetes watch skipped: no enabled clusters`：Web 的「集群管理」里没有启用集群；
- 租约 `online=False`：检查 Agent 是否拿到 Leader、数据库是否可写；
- 没有 Pod 数据：检查 `ci-build` 命名空间、Label Selector、RBAC。

> 此时 Agent 已运行，但 Web 仍只在集群内可见。下一步创建私网 ALB。

---

## 第四阶段：私网 ALB 与 DNS（Step 15 ~ Step 18）

### Step 15：创建私网 ALB

**目的**：通过 ACK 自动创建多可用区私网 ALB。

编辑 `deploy/aliyun/07-alb-intranet.yaml`，确认：

- `addressType: Intranet`；
- `zoneMappings` 使用两个不同 AZ 的 vSwitch；
- Ingress 的 `host` 是 `$DOMAIN`；
- `healthcheck-host` 是 `$DOMAIN`；
- `certificate-id` 是 `$CERT_ID`。

应用：

```bash
kubectl apply -f deploy/aliyun/07-alb-intranet.yaml
kubectl get albconfig ci-dashboard-intranet
kubectl -n "$NS" get ingress ci-dashboard-intranet
kubectl -n "$NS" describe ingress ci-dashboard-intranet
```

等待 ALB 创建完成（通常 1~5 分钟），获取 DNS：

```bash
kubectl get albconfig ci-dashboard-intranet \
  -o jsonpath='{.status.loadBalancer.dnsName}'
echo
```

如果为空，等待后重试；或在控制台查看 ALB 实例 DNS。

在 ALB 控制台确认：

- 实例类型为**私网**；
- 监听 80/443 已创建；
- 后端服务器组健康检查为 **healthy**；
- 没有任何公网 IP/EIP。

失败处理：

- AlbConfig 没有状态：查看 ALB Ingress Controller 日志；
- 后端 unhealthy：检查 `healthcheck-host`、Pod readiness、安全组 8000；
- 502/503：检查 Service `ci-dashboard:80` 和 Endpoints。

---

### Step 16：在 DNS 生效前，直接用 ALB DNS 验证

**目的**：先确认 ALB → Service → Web 链路通，再动 DNS。

```bash
ALB_DNS=$(kubectl get albconfig ci-dashboard-intranet \
  -o jsonpath='{.status.loadBalancer.dnsName}')
echo "$ALB_DNS"
```

从集群内访问（`-k` 是因为证书是给 `$DOMAIN` 签的，SNI 暂时不匹配）：

```bash
kubectl -n "$NS" run curl-test --rm -it --image=curlimages/curl --restart=Never -- \
  curl -vk -H "Host: $DOMAIN" "https://$ALB_DNS/healthz"
```

预期：

```json
{"status": "ok", "agent_online": true}
```

失败处理：

- 连接超时：ALB 安全组、CEN/ VPN 路由；
- 400：Host 头或 `ALLOWED_HOSTS`；
- 502：ALB 后端不健康，回到 Step 15；
- 证书错误：`-k` 仅用于此步，DNS 生效后应正常。

---

### Step 17：配置私网 DNS

**目的**：让办公网用户通过 `$DOMAIN` 访问私网 ALB。

#### 方式 A：阿里云 PrivateZone

1. 进入「云解析 DNS」→「PrivateZone」；
2. 复用或创建 Zone（例如 `ops.example.com`）；
3. 关联 ACK 所在 VPC，以及办公网通过 VPN/CEN 接入的中转 VPC；
4. 添加记录：

| 记录类型 | 主机记录 | 记录值 | TTL |
|---|---|---|---|
| CNAME | `ci` | 上一步的 ALB DNS | 60 |

#### 方式 B：公司现有企业 DNS

1. 在现有 Zone 中添加 CNAME：
   - `$DOMAIN` → 私网 ALB DNS；
2. 确认企业 DNS 能解析私网 ALB 的 DNS 名称；
3. 如果解析不了，让网络团队配置条件转发到 VPC 内 DNS/PrivateZone 解析器。

验证：

```bash
nslookup "$DOMAIN"
dig +short "$DOMAIN"
```

从办公网终端：

```bash
curl -I "https://$DOMAIN/login/"
```

从集群 Pod：

```bash
kubectl -n "$NS" run dns-test --rm -it --image=busybox:1.36 --restart=Never -- \
  nslookup "$DOMAIN"
```

失败处理：

- `NXDOMAIN`：CNAME 未添加或 Zone 未关联；
- 解析到错误地址：检查 CNAME 目标；
- 办公网解析失败、集群内正常：企业 DNS 未转发到 PrivateZone/VPC DNS；
- 连接超时：安全组/CEN/专线/VPN 防火墙未放行 443。

---

### Step 18：验证 HTTPS 和登录页

**目的**：确认最终用户入口可用。

```bash
curl -I "https://$DOMAIN/login/"
curl -sS "https://$DOMAIN/healthz"
```

预期：

- `/login/` 返回 `200`；
- `/healthz` 返回 `{"status":"ok","agent_online":true}`；
- HTTP 自动跳转 HTTPS（如果配置了 `ssl-redirect`）。

失败处理：

- 证书不受信任：安装内部 CA 根证书，或换受信任证书；
- 403 CSRF：检查 `DJANGO_CSRF_TRUSTED_ORIGINS`；
- 登录后反复跳转：检查 `DJANGO_COOKIE_SECURE`、是否 HTTPS、`SECURE_PROXY_SSL_HEADER`；
- 502：回到 Step 15 检查后端健康。

---

## 第五阶段：业务初始化（Step 19 ~ Step 24）

### Step 19：首次登录并完成强制改密

**目的**：验证登录、强制改密和 Session。

1. 浏览器打开 `https://$DOMAIN/`；
2. 用户名 `admin`，密码使用 Step 13 设置的临时密码；
3. 系统应跳转到改密页；
4. 设置最终强密码；
5. 退出并使用新密码重新登录。

验证：

- 能正常进入首页；
- 不再被强制改密；
- 刷新页面 Session 保持。

失败处理：

- 仍提示改密：`must_change_password` 未清除，重新登录或检查 middleware；
- 登录失败：用 Step 13 的方式重置密码；
- Cookie 丢失：确认 HTTPS 和 `DJANGO_COOKIE_SECURE`。

---

### Step 20：配置默认集群

**目的**：让 Agent 知道要 Watch 哪个集群、哪个命名空间、哪个 Prometheus。

1. 进入「集群管理」`/manage/clusters/`；
2. 编辑 `default` 集群：
   - `auth_mode`：Agent 与 CI Pod 同集群时选 `in_cluster`；跨集群选 `token`；
   - `api_server`：跨集群时填目标集群内网 API Server；
   - `namespaces`：`ci-build`；
   - `label_selector`：`env=ci-build`；
   - `pipeline_label`：`pipeline`；
   - `build_id_label`：`build_id`；
   - `prometheus_url`：`$PROM_URL`；
   - `prometheus_cluster_label/value`：中心 Prometheus 场景必填；
   - `enabled`：勾选。
3. 保存。

如果 CI Pod 在其他集群：

1. 新增集群；
2. 填 API Server、Token、namespace、selector、Prometheus；
3. 保存。

验证：

- 集群列表显示启用；
- 没有明显错误信息。

失败处理：

- 保存后 Agent 仍连不上：先继续 Step 21 重启 Agent，再看日志；
- Token 解密失败：`CLUSTER_CREDENTIAL_KEY` 是否变更；
- `verify_ssl` 与证书不匹配：按实际调整。

---

### Step 21：重启 Agent 使集群配置生效

**目的**：Agent 只在启动时创建 watcher，新增/修改集群后必须重启。

```bash
kubectl -n "$NS" rollout restart deployment/ci-dashboard-agent
kubectl -n "$NS" rollout status deployment/ci-dashboard-agent --timeout=5m
kubectl -n "$NS" logs deploy/ci-dashboard-agent --tail=100
```

预期：

```text
Agent acquired leader lease: ...
Kubernetes watchers started for N enabled clusters
```

验证租约和集群错误：

```bash
kubectl -n "$NS" exec deploy/ci-dashboard-web -- python manage.py shell -c "
from pods.models import Cluster, AgentLease
from django.utils import timezone
l = AgentLease.objects.filter(singleton_id=1).first()
print('agent_online=', bool(l and l.expires_at and l.expires_at > timezone.now()))
for c in Cluster.objects.filter(enabled=True):
    print(c.name, c.auth_mode, c.last_watch_at, c.last_error[:120])
"
```

预期：

- `agent_online=True`；
- 集群的 `last_watch_at` 逐渐更新；
- `last_error` 为空或可解释。

失败处理：

- `last_error` 有 API Server 连接错误：检查网络、Token、`verify_ssl`；
- `last_watch_at` 不更新：Watch 线程未启动，检查日志和 RBAC。

---

### Step 22：创建用户和权限

**目的**：避免多人共用 admin。

1. 进入「用户管理」`/manage/users/`；
2. 新建用户，设置初始密码；
3. 分配权限：
   - `can_view_dashboard`
   - `can_view_watermark`
   - `can_manage_alerts`
   - `can_manage_retention`
   - `can_manage_categories`
4. 分配可访问集群；
5. 让用户首次登录后改密。

验证：

- 用普通用户登录；
- 只能看到授权集群；
- 无权限页面返回 403。

失败处理：

- 普通用户看不到数据：检查 `allowed_clusters`；
- 登录后被强制改密：正常，首次登录需改密。

---

### Step 23：配置告警

**目的**：让水位超阈值时能通知到人。

1. 进入集群页面；
2. 配置告警：
   - 启用；
   - CPU/内存阈值；
   - Webhook URL；
   - 消息模板；
   - 重复间隔；
3. 保存；
4. 发送测试消息。

如果 Webhook 是内网地址：

编辑 ConfigMap 的 `SECURITY.WEBHOOK_ALLOWED_HOSTS`，加入主机名，然后**重启 Agent**（Agent 启动时读取配置）：

```bash
kubectl -n "$NS" rollout restart deployment/ci-dashboard-agent
```

验证：

- 测试 Webhook 收到消息；
- 告警状态在页面可见；
- Webhook 失败时不产生大量重试。

失败处理：

- `SSRF blocked`：主机名加入白名单，保持 `WEBHOOK_ALLOW_PRIVATE=false`；
- 401/403：Webhook 认证；
- 超时：网络/防火墙。

---

### Step 24：验证首页、详情和水位

**目的**：确认核心功能全部可用。

按顺序检查：

1. 首页：
   - 有 Pod 数据；
   - 分类卡片正常；
   - 表格显示 CPU/内存峰值、request/limit、Build ID。
2. 点击 Pod：
   - 运行中 Pod：数据来源 `prometheus-live`；
   - 已结束 Pod：优先 `database`，缺失时 `prometheus-fallback`。
3. 分类详情页：
   - 搜索流水线、Build ID、Pod 名称；
   - 集群筛选；
   - 时间范围切换。
4. 水位页：
   - 今天：`data_source=prometheus-live`；
   - 昨天/历史：`data_source=database`；
   - 缺失历史会自动回填（`prometheus-backfill`）。
5. 流水线优化页 `/pipelines`：
   - 能按流水线聚合；
   - 能看到 CPU/Memory P95/P99 与建议 request/limit；
   - 点击流水线能进入 `/pipeline` 查看单个 Pod 建议。
6. 容量规划页 `/capacity`：
   - 能看到最近 7 天水位快照；
   - 能看到 CPU/Memory/Pod 数三个约束和建议节点数；
   - 能显示“建议扩容 / 可评估缩容 / 保持”。
7. 告警页：
   - 配置可保存；
   - 测试消息可发送。

失败处理：

- 首页无数据：Agent 是否在线、集群是否启用、namespace/selector、RBAC；
- 详情无曲线：Prometheus 指标名/标签、Pod 是否已结束、保留期；
- 水位无数据：KSM 指标、集群标签、recording rules；
- 历史水位缺失：Agent 是否运行、`SNAPSHOT_BACKFILL_DAYS`、保留期。

---

## 第六阶段：运维收尾（Step 25 ~ Step 30）

### Step 25：确认 Agent 在线状态

**目的**：确认页面和 `/healthz` 的 Agent 状态一致。

```bash
curl -sS "https://$DOMAIN/healthz"
```

预期：

```json
{"status": "ok", "agent_online": true}
```

页面右上角/横幅不应显示“Agent 离线”。

失败处理：

- `agent_online=false`：检查 Agent Pod、租约、数据库；
- 页面离线但 healthz 在线：浏览器缓存，强刷。

---

### Step 26：配置 SLS 日志采集

**目的**：集中检索 Web/Agent 日志，便于排障和审计。

控制台操作：

1. 进入 ACK 集群；
2. 安装/确认 Logtail 组件；
3. 为 `ci-dashboard` 命名空间创建日志采集配置；
4. 选择 stdout/stderr；
5. 指定 Project/Logstore；
6. 保存并等待采集。

验证：

```bash
kubectl -n "$NS" logs deploy/ci-dashboard-web --tail=20
kubectl -n "$NS" logs deploy/ci-dashboard-agent --tail=20
```

然后在 SLS 中检索相同时间段的日志。

失败处理：

- SLS 无日志：Logtail 未安装、采集配置未覆盖命名空间、RAM 权限不足；
- 日志乱码：确认容器输出 UTF-8。

---

### Step 27：配置 CloudMonitor 告警

**目的**：在用户发现问题前发现故障。

至少配置：

| 对象 | 指标 | 阈值 |
|---|---|---|
| 私网 ALB | 5xx 比例 | > 1% 持续 5 分钟 |
| 私网 ALB | 后端不健康数量 | > 0 |
| RDS | CPU/连接数/磁盘 | 80% |
| RDS | 主备切换 | 任意 |
| Redis | 内存/连接数 | 80% |
| ACK | 节点 NotReady | 任意 |
| ACK | Pod 重启次数 | 5 分钟 > 3 |

Agent 租约监控（可选但推荐）：

```bash
kubectl apply -f deploy/aliyun/08-agent-lease-check.yaml
kubectl -n "$NS" get cronjob ci-agent-lease-check
kubectl -n "$NS" create job --from=cronjob/ci-agent-lease-check lease-check-manual
kubectl -n "$NS" logs job/lease-check-manual
```

预期日志：

```text
AGENT_LEASE_OK
```

失败处理：

- `AGENT_LEASE_STALE`：Agent 离线或租约过期；
- CronJob Pod 启动失败：镜像、Secret、数据库连接。

---

### Step 28：确认备份与恢复

**目的**：确保数据可恢复。

控制台确认：

1. RDS 自动备份已开启；
2. 日志备份/PITR 已开启；
3. 备份保留天数 ≥ 30；
4. 手动创建一个快照，确认成功。

建议做一次恢复演练：

1. 用 PITR 恢复到临时实例；
2. 用临时实例启动一套 Web（可改 `DB_HOST`）；
3. 校验用户、集群、Pod 数量、水位快照；
4. 删除临时资源。

失败处理：

- 没有备份：立即开启；
- 恢复失败：检查备份集、账号权限、VPC 白名单。

---

### Step 29：高可用演练

**目的**：确认故障时系统能自动恢复。

#### 29.1 Web 副本故障

```bash
# 只删除一个 Web 副本，验证另一个副本继续服务
POD=$(kubectl -n "$NS" get pod -l app=ci-dashboard-web \
  -o jsonpath='{.items[0].metadata.name}')
echo "$POD"
kubectl -n "$NS" delete pod "$POD"
kubectl -n "$NS" get pods -l app=ci-dashboard-web -w
```

观察：

- 新 Pod 在 30s 内 Ready；
- `https://$DOMAIN/healthz` 仍返回 200；
- 已登录用户不掉线（Session 在 DB）。

#### 29.2 Agent Leader 故障

```bash
# 通过租约找到当前 Leader 的 Pod 名（Agent 的 hostname 默认就是 Pod 名）
LEADER=$(kubectl -n "$NS" exec deploy/ci-dashboard-web -- python manage.py shell -c "
from pods.models import AgentLease
print(AgentLease.objects.get(singleton_id=1).hostname)
" 2>/dev/null | tail -n 1 | tr -d '\r')
echo "leader pod: $LEADER"
kubectl -n "$NS" delete pod "$LEADER"
kubectl -n "$NS" logs deploy/ci-dashboard-agent --tail=100
```

观察：

- 另一个副本在租约过期后接管；
- `/healthz` 的 `agent_online` 恢复；
- 水位快照/采集继续。

#### 29.3 RDS 主备切换

在 RDS 控制台执行切换：

- 观察 Web 是否短暂 5xx；
- 切换完成后自动恢复；
- 连接数恢复正常。

#### 29.4 可用区故障

- 封禁一个 AZ 的节点；
- 确认 Pod 迁移到其他 AZ；
- 私网 ALB 仍有健康后端。

记录每次演练的结果和耗时。

---

### Step 30：最终 Go/No-Go 检查

全部勾选后才算部署完成：

- [ ] 私网域名在办公网和 Pod 内都能解析
- [ ] `https://$DOMAIN/login/` 返回 200
- [ ] 私网 ALB 多 AZ、后端 healthy、无公网 IP/EIP
- [ ] Web 2/2 Ready，跨 AZ
- [ ] Agent 2/2 Running，`agent_online=true`
- [ ] 迁移到 `0008` 全部 `[X]`
- [ ] admin 密码已修改，强制改密流程验证通过
- [ ] `DJANGO_ALLOWED_HOSTS` / `CSRF_TRUSTED_ORIGINS` 正确
- [ ] `REDIS_URL` 已配置，`DEBUG=false` 启动正常
- [ ] 首页有数据，分类正常
- [ ] Pod 详情曲线正常，数据来源标识正确
- [ ] 水位今天/历史都可查
- [ ] `/pipelines` 有 P95/P99、建议 request/limit 和可释放容量
- [ ] `/capacity` 有节点数建议和每日水位快照
- [ ] 告警 Webhook 测试通过
- [ ] SLS 日志可检索
- [ ] CloudMonitor 告警已配置
- [ ] Agent 租约告警已配置
- [ ] RDS 备份 + PITR 已开启
- [ ] 完成 Web/Agent 故障演练
- [ ] 完成 RDS 恢复演练
- [ ] 确认没有公网 ALB / EIP / 公网域名

---

## 附录 A：命令速查

### A.1 部署顺序

```bash
kubectl apply -f deploy/aliyun/00-namespace.yaml
kubectl apply -f deploy/aliyun/01-secret.yaml
kubectl apply -f deploy/aliyun/02-configmap.yaml
kubectl apply -f deploy/aliyun/03-rbac.yaml
kubectl apply -f deploy/aliyun/04-migrate-job.yaml
kubectl -n "$NS" wait --for=condition=complete job/ci-dashboard-migrate-20261202 --timeout=10m
kubectl apply -f deploy/aliyun/05-web.yaml
kubectl -n "$NS" rollout status deployment/ci-dashboard-web --timeout=5m
kubectl apply -f deploy/aliyun/06-agent.yaml
kubectl -n "$NS" rollout status deployment/ci-dashboard-agent --timeout=5m
kubectl apply -f deploy/aliyun/07-alb-intranet.yaml
```

### A.2 状态检查

```bash
kubectl -n "$NS" get pods,svc,ingress
kubectl -n "$NS" get albconfig 2>/dev/null || kubectl get albconfig
kubectl -n "$NS" exec deploy/ci-dashboard-web -- python manage.py check
kubectl -n "$NS" exec deploy/ci-dashboard-web -- python manage.py showmigrations pods
```

### A.3 日志

```bash
kubectl -n "$NS" logs deploy/ci-dashboard-web --tail=200
kubectl -n "$NS" logs deploy/ci-dashboard-agent --tail=200
kubectl -n "$NS" describe pod -l app=ci-dashboard-web
kubectl -n "$NS" describe pod -l app=ci-dashboard-agent
```

### A.4 健康检查

```bash
curl -sS "https://$DOMAIN/healthz"
kubectl -n "$NS" port-forward svc/ci-dashboard 8000:80
# 另一个终端
curl -sS -H "Host: $DOMAIN" http://127.0.0.1:8000/healthz
```

---

## 附录 B：失败时先看哪里

| 阶段 | 失败现象 | 优先检查 |
|---|---|---|
| 基础设施 | Pod 起不来、镜像拉取失败 | ACR VPC 端点、imagePullSecret、节点出网 |
| 数据库 | Job/Pod 连接超时 | RDS 白名单、安全组、VPC 路由 |
| Redis | 启动报 `REDIS_URL is required` | Secret、Redis 地址/密码/TLS |
| RBAC | Agent 日志无 Pod 权限 | Role/RoleBinding namespace、ServiceAccount |
| 迁移 | Job Failed | Job 日志、ConfigMap 挂载、迁移锁 |
| Web | 400/403/502 | Host 头、`ALLOWED_HOSTS`、CSRF、探针 |
| Agent | `agent_online=false` | 租约、数据库、集群配置、日志 |
| ALB | 后端 unhealthy | `healthcheck-host`、readiness、安全组 8000 |
| DNS | 办公网解析失败 | CNAME、PrivateZone 关联、条件转发 |
| 数据 | 首页/水位无数据 | 集群启用、namespace/selector、KSM、Prometheus |

更完整的故障排查见主文档第 19 节。
