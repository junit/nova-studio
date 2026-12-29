# PostgreSQL 集群部署与 SQLite 平滑迁移运维手册

本文档指导如何将 Nova Studio 从单机 SQLite 模式切换为支持多副本无状态扩展的 PostgreSQL（>= 14）模式。

---

## 1. 架构前提与环境变量

在启动应用前，所有业务副本节点必须共享同一套 PostgreSQL 连接串与凭据主密钥，否则节点间将无法互相解密统一凭据库（`UnifiedCredentialVault`）及多协议密文：

```bash
# 必须：PostgreSQL 14+ 连接串
export NOVA_STUDIO_DATABASE_URL="postgresql://nova_app:<STRONG_PASSWORD>@pg-primary.internal:5432/nova_studio"

# 必须：32 字节 Base64 AES-256-GCM 主密钥（所有 Pod/副本必须一致）
# 生成示例：python3 -c "import os,base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
export NOVA_STUDIO_CREDENTIAL_MASTER_KEY="<32-BYTE-URLSAFE-BASE64-KEY>"

# 推荐：显式启用数据库共享二进制存储（PG 模式下默认自动开启）
export NOVA_STUDIO_BLOB_STORE="db"

# 可选：psycopg_pool 连接池上下限
export NOVA_STUDIO_PG_POOL_MIN="2"
export NOVA_STUDIO_PG_POOL_MAX="15"
```

安装带 PostgreSQL 驱动的运行环境：

```bash
uv pip install '.[postgres]'
```

---

## 2. 首次上线或从 SQLite 零丢数据迁移

### 2.1 空库冷启动初始化 + 校验

```bash
.venv/bin/python scripts/check_deployment.py \
  --database "$NOVA_STUDIO_DATABASE_URL" \
  --bootstrap
```

检查返回码为 `0` 且输出 `"passed": true`。

### 2.2 从存量 SQLite 平滑迁移

建议先停止写入或开启只读窗口，备份原 SQLite 文件后执行 dry-run 预检与正式导入：

```bash
# 1. 备份 SQLite
.venv/bin/python scripts/backup_sqlite.py

# 2. 预检（按外键拓扑排序统计行数，只读不写入）
.venv/bin/python scripts/migrate_sqlite_to_postgres.py \
  --sqlite storage/nova_studio.sqlite3 \
  --postgres "$NOVA_STUDIO_DATABASE_URL" \
  --dry-run

# 3. 执行幂等迁移并自动重置自增序列与配额触发器
.venv/bin/python scripts/migrate_sqlite_to_postgres.py \
  --sqlite storage/nova_studio.sqlite3 \
  --postgres "$NOVA_STUDIO_DATABASE_URL"

# 4. 上线前 fail-closed 自检
.venv/bin/python scripts/check_deployment.py --database "$NOVA_STUDIO_DATABASE_URL"
```

> 默认策略为 `ON CONFLICT DO NOTHING` 幂等跳过已存在主键；如需全量覆盖空白演练库，可显式追加 `--truncate-target`。

---

## 3. Kubernetes 探针推荐配置

- **`/healthz`**：轻量进程存活探针（`livenessProbe`），不访问数据库，避免短暂网络抖动导致容器反复重启。
- **`/readyz`**：流量摘除探针（`readinessProbe`），实时执行 `SELECT 1` 检测数据库连通性、连接池状态、主密钥状态与已注册协议数；数据库不可用时返回 HTTP `503`。

```yaml
livenessProbe:
  httpGet:
    path: /healthz
    port: 8000
  initialDelaySeconds: 10
  periodSeconds: 15

readinessProbe:
  httpGet:
    path: /readyz
    port: 8000
  initialDelaySeconds: 5
  periodSeconds: 10
  failureThreshold: 3
```

---

## 4. 常见排障与回滚

1. **启动后旧服务密钥解密失败**：确认所有新旧节点均设置了完全一致的 `NOVA_STUDIO_CREDENTIAL_MASTER_KEY`；若密钥轮换，将旧密钥加入 `NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS='["<OLD_KEY>"]'`。
2. **`/readyz` 返回 `503`**：查看响应中的 `database.error`（仅输出异常类名如 `OperationalTimeout` / `ConnectionRefusedError`，不含 DSN 密码），核查安全组、连接池上限与 PG `max_connections`。
3. **紧急回滚至单机 SQLite**：将副本数降为 `1`，移除 `NOVA_STUDIO_DATABASE_URL` 并还原迁移前备份的 SQLite 文件重启即可（注意回滚期间 PG 增量写入需通过导出/重跑同步）。

---

## 5. 相关文档

- Linux 生产沙箱强隔离（gVisor / Kata、`--internal` 网络与网关排空升级）：[production-sandbox-isolation-runbook.md](production-sandbox-isolation-runbook.md)
