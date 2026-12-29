"""Capture sanitized Nova Studio screenshots against an isolated temporary instance.

Never reads or writes the user's real config.json or storage/nova_studio.sqlite3.
Usage:
    python3 scripts/capture_all_screenshots.py
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = REPO_ROOT / "docs" / "images"
CHROME_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
VENV_PYTHON = REPO_ROOT / ".venv" / "bin" / "python"

DEMO_OPENAPI_SPEC = {
    "openapi": "3.0.3",
    "info": {
        "title": "订单中心 API",
        "version": "1.2.0",
        "description": "用于演示 Nova Studio 多协议调试、文档中心与批量调用能力的示例 OpenAPI 服务。",
    },
    "servers": [{"url": "https://orders.example.com"}],
    "paths": {
        "/v1/orders": {
            "get": {
                "operationId": "listOrders",
                "summary": "查询订单列表",
                "tags": ["订单查询"],
                "parameters": [
                    {
                        "name": "status",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "enum": ["pending", "paid", "closed"], "default": "paid"},
                        "description": "订单状态筛选",
                    },
                    {
                        "name": "limit",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "integer", "default": 20},
                        "description": "返回条数上限",
                    },
                ],
                "responses": {"200": {"description": "订单列表响应"}},
            },
            "post": {
                "operationId": "createOrder",
                "summary": "创建订单",
                "tags": ["订单管理"],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["sku_id", "quantity"],
                                "properties": {
                                    "sku_id": {"type": "string", "example": "SKU-2026-001", "description": "商品 SKU"},
                                    "quantity": {"type": "integer", "example": 2, "description": "购买数量"},
                                    "remark": {"type": "string", "example": "加急发货", "description": "备注"},
                                },
                            }
                        }
                    },
                },
                "responses": {"201": {"description": "创建成功"}},
            },
        },
        "/v1/orders/{order_id}": {
            "delete": {
                "operationId": "deleteOrder",
                "summary": "删除订单",
                "tags": ["订单管理"],
                "parameters": [
                    {
                        "name": "order_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                        "description": "订单 ID",
                    }
                ],
                "responses": {"200": {"description": "删除成功"}},
            }
        },
    },
}


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def http_json(method: str, url: str, payload: dict | None = None, timeout: int = 15, headers: dict | None = None) -> dict:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} failed ({exc.code}): {detail}") from exc


def wait_for_health(base_url: str, timeout_sec: float = 30.0) -> None:
    deadline = time.time() + timeout_sec
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:
            last_err = exc
            time.sleep(0.3)
    raise RuntimeError(f"Temporary server did not become healthy within {timeout_sec}s: {last_err}")


def wait_for_batch_done(base_url: str, task_id: str, timeout_sec: float = 15.0) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        data = http_json("GET", f"{base_url}/api/batch/{task_id}").get("data", {})
        if data.get("status") in {"COMPLETED", "FAILED", "CANCELLED"}:
            return
        time.sleep(0.25)


def seed_demo_data(base_url: str) -> None:
    # 1. Seed sanitized IM environments
    http_json(
        "POST",
        f"{base_url}/api/config/services/im/environments",
        {
            "env_id": "im_dev",
            "name": "开发环境",
            "tag": "DEV",
            "remark": "本地开发联调（占位脱敏凭据）",
            "endpoint": "console.tim.qq.com",
            "auth_scheme": "tc_im_usersig",
            "auth_config": {"sdkappid": "1400000001", "admin_user": "administrator"},
            "auth_secrets": {"secret_key": "demo-placeholder-secret-key"},
            "extra": {"delay_sec": 0.05},
            "activate": True,
        },
    )
    http_json(
        "POST",
        f"{base_url}/api/config/services/im/environments",
        {
            "env_id": "im_prod",
            "name": "生产环境",
            "tag": "PROD",
            "remark": "线上正式环境（占位脱敏凭据）",
            "endpoint": "console.tim.qq.com",
            "auth_scheme": "tc_im_usersig",
            "auth_config": {"sdkappid": "1400000002", "admin_user": "administrator"},
            "auth_secrets": {"secret_key": "demo-placeholder-prod-key"},
            "extra": {"delay_sec": 0.05},
            "activate": False,
        },
    )

    # 2. Seed a demo OpenAPI service with TEST & PROD environments
    http_json(
        "POST",
        f"{base_url}/api/openapi/services",
        {
            "service_id": "order_api",
            "name": "订单中心",
            "short_name": "Orders",
            "description": "多协议示例 OpenAPI 3.0 业务服务",
            "base_url": "https://orders.example.com",
            "spec_content": json.dumps(DEMO_OPENAPI_SPEC, ensure_ascii=False),
            "auth_type": "bearer",
            "auth_secrets": {"token": "demo-bearer-token-placeholder"},
        },
    )
    http_json(
        "POST",
        f"{base_url}/api/config/services/order_api/environments",
        {
            "env_id": "test",
            "name": "测试环境",
            "tag": "TEST",
            "remark": "集成测试环境",
            "endpoint": "https://orders-test.example.com",
            "auth_scheme": "bearer",
            "auth_secrets": {"token": "demo-test-token-placeholder"},
            "activate": False,
        },
    )

    # 3. Seed 2 completed dry-run batch tasks so history.png shows realistic rows
    r1 = http_json(
        "POST",
        f"{base_url}/api/batch/create",
        {
            "service_id": "order_api",
            "api_id": "order_api_listOrders",
            "environment_id": "default",
            "items": [
                {"status": "paid", "limit": 20},
                {"status": "pending", "limit": 10},
                {"status": "closed", "limit": 5},
            ],
            "dry_run": True,
            "delay_sec": 0.05,
            "concurrency": 2,
        },
        headers={"Idempotency-Key": "screenshot-demo-batch-1"},
    )
    if r1.get("task_id"):
        wait_for_batch_done(base_url, r1["task_id"])

    r2 = http_json(
        "POST",
        f"{base_url}/api/batch/create",
        {
            "service_id": "im",
            "api_id": "c2c_send_msg",
            "environment_id": "im_dev",
            "items": [
                {"From_Account": "bot_ops", "To_Account": "user_001", "MsgRandom": 1001, "MsgBody": [{"MsgType": "TIMTextElem", "MsgContent": {"Text": "巡检通知"}}]},
                {"From_Account": "bot_ops", "To_Account": "user_002", "MsgRandom": 1002, "MsgBody": [{"MsgType": "TIMTextElem", "MsgContent": {"Text": "巡检通知"}}]},
            ],
            "dry_run": True,
            "delay_sec": 0.05,
        },
        headers={"Idempotency-Key": "screenshot-demo-batch-2"},
    )
    if r2.get("task_id"):
        wait_for_batch_done(base_url, r2["task_id"])

    # 4. Seed a sanitized demo Shared Knowledge Base + 2 manual docs
    kb_resp = http_json(
        "POST",
        f"{base_url}/api/agent/knowledge-bases",
        {
            "name": "平台运维手册",
            "description": "面向智能助手与值班同学的共享排障与规范知识库（示例脱敏数据）",
            "tags": ["运维", "SRE", "示例"],
            "kb_type": "document",
        },
    )
    kb_id = (kb_resp.get("knowledge_base") or {}).get("kb_id") or ""
    if kb_id:
        http_json(
            "POST",
            f"{base_url}/api/agent/knowledge-bases/{kb_id}/docs/manual",
            {
                "title": "接口限流与重试规范",
                "content": (
                    "# 接口限流与重试规范\n\n"
                    "1. 遇到 HTTP 429 或上游限流错误时，优先读取 `Retry-After` 响应头并执行指数退避。\n"
                    "2. 涉及写入/删除的接口必须携带 `Idempotency-Key`，避免重试产生重复副作用。\n"
                    "3. 批量调用建议并发度控制在 1–5，并提前进行前 200 行预检。\n"
                ),
                "tags": ["限流", "规范"],
            },
        )
        http_json(
            "POST",
            f"{base_url}/api/agent/knowledge-bases/{kb_id}/docs/manual",
            {
                "title": "沙箱镜像构建与健康检查",
                "content": (
                    "# 沙箱镜像构建与健康检查\n\n"
                    "- 数据分析沙箱：`docker build -f Dockerfile.sandbox -t nova-studio-sandbox:latest .`\n"
                    "- 代码开发沙箱：`docker build -f Dockerfile.sandbox.coding -t nova-studio-sandbox-coding:latest .`\n"
                    "- 浏览器镜像：`docker build -f Dockerfile.browser -t nova-studio-browser:latest .`\n"
                    "- 探活接口：`GET /healthz`，正常返回 HTTP 200。\n"
                ),
                "tags": ["沙箱", "部署"],
            },
        )

    # 5. Seed a sanitized published MCP endpoint so settings_mcp_gateway.png shows /mcp/{slug}
    http_json(
        "POST",
        f"{base_url}/api/mcp-server/endpoints",
        {
            "slug": "ops-readonly",
            "name": "运维只读网关",
            "description": "面向值班团队的只读云接口多端点示例（脱敏演示配置）",
            "enabled": True,
            "policy": {
                "enabled": True,
                "mode": "readonly",
                "allowed_services": ["im", "live"],
            },
            "require_api_key": False,
        },
    )


def optimize_images(python_bin: str, specs: list[tuple[str, int, int]]) -> None:
    code = (
        "import json, os, sys\n"
        "from PIL import Image\n"
        "specs = json.loads(sys.argv[1])\n"
        "for path, w, h in specs:\n"
        "    im = Image.open(path)\n"
        "    if im.size != (w, h):\n"
        "        im = im.resize((w, h), Image.Resampling.LANCZOS)\n"
        "    im = im.convert('RGB')\n"
        "    im.save(path, 'PNG', optimize=True)\n"
        "    print(f'Saved {os.path.basename(path)} ({w}x{h}, {os.path.getsize(path)//1024} KB)')\n"
    )
    subprocess.run([python_bin, "-c", code, json.dumps(specs)], check=True)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    python_bin = str(VENV_PYTHON if VENV_PYTHON.exists() else sys.executable)

    with tempfile.TemporaryDirectory(prefix="nova-screenshots-") as tmp:
        tmp_path = Path(tmp)
        env = os.environ.copy()
        env.update(
            {
                "NOVA_STUDIO_APP_ENV": "development",
                "NOVA_STUDIO_AUTH_ENABLED": "false",
                "NOVA_STUDIO_SQLITE_PATH": str(tmp_path / "nova_studio.sqlite3"),
                "NOVA_STUDIO_DATA_DIR": str(tmp_path / "data"),
                "NOVA_STUDIO_STORAGE_DIR": str(tmp_path / "storage"),
                "NOVA_STUDIO_CONFIG_PATH": str(tmp_path / "config.json"),
                "NOVA_STUDIO_CREDENTIAL_MASTER_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
            }
        )
        # Copy pre-synced doc cache read-only if present so Docs Center renders rich content
        real_docs = REPO_ROOT / "storage" / "docs"
        if real_docs.exists():
            dst_docs = tmp_path / "storage" / "docs"
            dst_docs.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(real_docs, dst_docs, ignore=shutil.ignore_patterns("*.lock"))

        proc = subprocess.Popen(
            [
                python_bin,
                "-m",
                "uvicorn",
                "app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(REPO_ROOT),
            env=env,
        )
        try:
            wait_for_health(base_url)
            seed_demo_data(base_url)

            launch_kwargs: dict = {"headless": True}
            if Path(CHROME_PATH).exists():
                launch_kwargs["executable_path"] = CHROME_PATH

            captured: list[tuple[str, int, int]] = []
            with sync_playwright() as p:
                browser = p.chromium.launch(**launch_kwargs)

                # --- Desktop (1440x900 @2x) ---
                desktop = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
                desktop.goto(base_url, wait_until="networkidle")
                desktop.wait_for_timeout(1200)

                def snap(filename: str, w: int = 1440, h: int = 900, page=desktop) -> None:
                    out = OUT_DIR / filename
                    page.screenshot(path=str(out))
                    captured.append((str(out), w, h))
                    print(f"Captured {filename}")

                # 1. workbench.png
                desktop.click('header nav button:has-text("接口调试")')
                desktop.wait_for_timeout(1200)
                snap("workbench.png")

                # 2. docs_center.png
                desktop.click('header nav button:has-text("文档中心")')
                desktop.wait_for_timeout(1500)
                snap("docs_center.png")

                # 3. batch_runner.png
                desktop.click('header nav button:has-text("批量调用")')
                desktop.wait_for_timeout(1200)
                snap("batch_runner.png")

                # 4. history.png
                desktop.click('button:has-text("执行历史")')
                desktop.wait_for_timeout(1200)
                snap("history.png")

                # 5. environments.png (System Settings -> 服务配置)
                desktop.click('header nav button:has-text("系统配置")')
                desktop.wait_for_timeout(1500)
                snap("environments.png")

                # 6. settings_models.png (System Settings -> 模型配置)
                models_nav = desktop.locator('nav[aria-label="系统配置导航"] button:has-text("模型配置")').first
                models_nav.wait_for(state="visible", timeout=5000)
                models_nav.click()
                desktop.wait_for_timeout(1200)
                snap("settings_models.png")

                # 7. settings_security.png (System Settings -> 安全策略)
                sec_nav = desktop.locator('nav[aria-label="系统配置导航"] button:has-text("安全策略")').first
                sec_nav.wait_for(state="visible", timeout=5000)
                sec_nav.click()
                desktop.wait_for_timeout(1500)
                snap("settings_security.png")

                # 8. settings_mcp_gateway.png (System Settings -> MCP 对外网关)
                mcp_nav = desktop.locator('nav[aria-label="系统配置导航"] button:has-text("MCP 对外网关")').first
                mcp_nav.wait_for(state="visible", timeout=5000)
                mcp_nav.click()
                desktop.wait_for_timeout(1500)
                snap("settings_mcp_gateway.png")

                # 9. knowledge_base.png (共享知识库)
                desktop.click('header nav button:has-text("知识库")')
                desktop.wait_for_timeout(1500)
                snap("knowledge_base.png")

                # 10. agent_workbench.png
                desktop.click('header nav button:has-text("智能助手")')
                desktop.wait_for_timeout(1800)
                snap("agent_workbench.png")

                # 11. agent_topology.png
                more_btn = desktop.locator('button[aria-label="更多操作"]').first
                more_btn.wait_for(state="visible", timeout=5000)
                more_btn.click()
                desktop.wait_for_timeout(300)
                topo_btn = desktop.locator('button:has-text("协同拓扑")').first
                topo_btn.wait_for(state="visible", timeout=5000)
                topo_btn.click()
                desktop.wait_for_timeout(1200)
                snap("agent_topology.png")
                desktop.keyboard.press("Escape")
                desktop.wait_for_timeout(300)
                desktop.close()

                # 12. mobile.png (390x844 @2x)
                mobile = browser.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
                mobile.goto(base_url, wait_until="networkidle")
                mobile.wait_for_timeout(1200)
                snap("mobile.png", 390, 844, page=mobile)
                mobile.close()

                browser.close()

            optimize_images(python_bin, captured)
            print(f"All {len(captured)} Nova Studio screenshots updated successfully.")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    main()
