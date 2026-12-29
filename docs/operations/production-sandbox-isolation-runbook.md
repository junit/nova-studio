# Linux 生产环境沙箱强隔离部署手册（gVisor / Kata）

本手册指导在多租户对外开放与重度 Coding 场景下，将 Nova Studio 的沙箱执行面以强隔离运行时（`runsc` / `kata`）和 `--internal` 隔离网络部署到 Linux 生产环境。

---

## 1. 架构隔离原则

1. **控制面与执行面彻底分离**：无状态 API 副本（`app:app`）**不挂载** `/var/run/docker.sock`，配置 `NOVA_STUDIO_SANDBOX_BACKEND=remote`，通过 PostgreSQL 自动发现独立网关。
2. **Linux 生产 Fail-Closed 硬拦截**：`core/agent/sandbox/container_runtime.py` 在 `Linux + production` 下默认拒绝裸跑 `runc` 与默认 `bridge` 出网网络。
3. **沙箱双网络隔离**：`analytics` 默认 `--network=none`；`browser` 与开启白名单出网的 `coding` 容器强制挂入 `--internal` 隔离网络，只能通过受控代理出网，阻断直连内网/云元数据地址。

---

## 2. 安装并注册 gVisor（`runsc`）或 Kata Containers

### 2.1 选择建议
- **gVisor（`runsc`，推荐优先）**：启动快、内存开销低、用户态内核拦截系统调用，适合高并发 Python 分析、Coding 终端与无头浏览器。
- **Kata Containers（`kata`）**：基于轻量 VM 提供硬件虚拟化级隔离，适合强合规或跑不可信原生二进制的场景（要求宿主机支持 KVM）。

### 2.2 注册到 Docker Daemon

参考仓库模板 [daemon.gvisor.json.example](../../deploy/production/daemon.gvisor.json.example)，将对应运行时写入 `/etc/docker/daemon.json` 后重启 `dockerd`：

```bash
sudo systemctl restart docker
docker info --format '{{json .Runtimes}}'
```

确认输出中包含 `"runsc"` 或 `"kata"`。

---

## 3. 创建 `--internal` 隔离网络与构建三套镜像

```bash
# 创建隔离网络（无默认路由，阻断直连公网/内网）
docker network create --internal nova-browser-isolated
docker network create --internal nova-coding-isolated

# 验证 Internal=true
docker network inspect nova-browser-isolated --format '{{json .Internal}}'
docker network inspect nova-coding-isolated --format '{{json .Internal}}'

# 构建分析、Coding 与浏览器三套隔离镜像
docker build -f Dockerfile.sandbox -t nova-studio-sandbox:latest .
docker build -f Dockerfile.sandbox.coding -t nova-studio-sandbox-coding:latest .
docker build -f Dockerfile.browser -t nova-studio-browser:latest .
```

> 若 Coding 容器需要访问内网 GitLab 或私有 PyPI/npm 源，请仅通过 `NOVA_STUDIO_SANDBOX_CODING_EGRESS_DOMAINS` 显式配置域名白名单，并在受控代理侧启用 DNS 重绑定防护与流量上限。

---

## 4. 部署模板与环境变量

- **环境变量示例**：[nova-production.env.example](../../deploy/production/nova-production.env.example)（复制后设置 `chmod 600`）。
- **systemd 独立网关单元**：[nova-sandbox-gateway.service](../../deploy/systemd/nova-sandbox-gateway.service)（配套 API 单元 `deploy/systemd/nova-studio-api@.service`）。
  - 启动前会通过 `ExecStartPre` 自动执行 `scripts/check_deployment.py --sandbox-only --check-coding-sandbox --check-browser-sandbox`，任何未注册 runtime、缺失镜像或非 `--internal` 网络都会阻止启动。
- **多节点 Compose 参考编排**：[docker-compose.multinode.yml](../../deploy/production/docker-compose.multinode.yml)。

---

## 5. 上线前一键 Fail-Closed 预检

### 5.1 独立沙箱网关节点预检

```bash
export NOVA_STUDIO_APP_ENV=production
export NOVA_STUDIO_SANDBOX_BACKEND=docker
export NOVA_STUDIO_SANDBOX_DOCKER_RUNTIME=runsc
export NOVA_STUDIO_BROWSER_DOCKER_NETWORK=nova-browser-isolated
export NOVA_STUDIO_BROWSER_REQUIRE_INTERNAL_NETWORK=true
export NOVA_STUDIO_SANDBOX_CODING_DOCKER_NETWORK=nova-coding-isolated
export NOVA_STUDIO_SANDBOX_CODING_REQUIRE_INTERNAL_NETWORK=true

.venv/bin/python scripts/check_deployment.py \
  --sandbox-only \
  --check-coding-sandbox \
  --check-browser-sandbox
```

### 5.2 API 控制面节点全量预检（PostgreSQL + 主密钥 + 沙箱策略）

```bash
.venv/bin/python scripts/check_deployment.py \
  --database "$NOVA_STUDIO_DATABASE_URL" \
  --check-sandbox \
  --skip-docker-inspect
```

返回码为 `0` 且 JSON 中 `"passed": true` / `"ok": true` 方可切流量。

---

## 6. 网关无感排空升级

1. 将待升级网关置为 `draining`（管理接口 `/api/agent/sandbox/gateways/{id}/drain`），新会话自动调度到其他活跃网关。
2. 等待该网关活跃会话与长跑 Coding 后台任务归零。
3. 执行 `sudo systemctl restart nova-sandbox-gateway`（默认 `TimeoutStopSec=30s`，退出时自动从 PG 注册表注销）。
4. 网关重启后自动重新注册并通过心跳恢复调度，随后继续滚动下一台节点。

---

## 7. 租户审计留存与导出合规

- 全平台敏感操作（API Key、限流、配额、只读锁、沙箱终端、MCP 端点与配置变更）写入 `audit_events` 表，并按 `(issuer, tenant_id)` 严格隔离。
- 管理员可在「系统配置 → 安全策略 → 租户审计日志」按时间、动作、结果与资源类型筛选，或导出防公式注入的 **CSV** / **JSONL** 文件（导出行为本身也会生成 `auth.audit_events.export` 审计事件）。
- 通过 `NOVA_STUDIO_AUDIT_RETENTION_DAYS` 控制自动保留天数（推荐生产设为 `180` 或 `365`，长期合规留档请定时调用 `/api/auth/audit-events/export?format=jsonl` 归档至对象存储）。
