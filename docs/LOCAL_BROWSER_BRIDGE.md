# 本机浏览器扩展指南（Nova Browser Bridge v0.3.0）

`Nova Browser Bridge` 是 Nova Studio 提供的零构建 Chrome / Edge MV3 扩展（源码位于 `extensions/nova-browser-bridge/`）。连接后，智能体可以复用你本机浏览器已有的登录态与内网访问权限，在**专属任务标签页**里执行网页操作，并支持非阻塞的当前页轻协同（`page_action`）。

> 底层多节点反向 WS 转发与安全策略实现细节见 [沙箱能力与扩展约定 §11](SANDBOX_CAPABILITIES_AND_EXTENSION.md#11-本机-chromeedge-扩展双模连接nova-browser-bridge-v030与可靠性加固)。

---

## 1. 什么时候用本机扩展 vs 容器浏览器？

| 维度 | 本机浏览器扩展（`Nova Browser Bridge`） | 容器浏览器（`Dockerfile.browser` + noVNC） |
| --- | --- | --- |
| 适用场景 | 需要复用个人已有 SSO/登录态、企业内网系统，或边看边协同当前页 | 无人值守后台任务、强隔离网页抓取、公网/多人共享部署 |
| 运行位置 | 用户本机 Chrome / Edge 浏览器 | 服务端隔离容器（`Xvfb + x11vnc + noVNC`） |
| 登录态 | 直接复用本机登录态，支持 `browser_fill_secret` 安全填密 | 独立会话容器，支持悬浮小窗观察与大窗人工接管 |
| 轻协同 | 支持 `page_action`（20s 超时不挂起运行） | 挂起式 `browser_request_help` |

两种通道复用同一套 `browser_*` 工具面、网络域名规则与审批策略，可在 **系统配置 → 沙箱环境** 与智能体抽屉内按需切换。

---

## 2. 安装与配对（3 步）

1. **获取扩展包**：打开 Nova Studio **系统配置 → 沙箱环境 → 本机 Chrome 扩展**，下载 `nova-browser-bridge.zip` 并解压到本地固定目录（升级版本时解压覆盖同一目录并在扩展页点击刷新即可）。
2. **加载到浏览器**：
   - Chrome 打开 `chrome://extensions`，Edge 打开 `edge://extensions`；
   - 开启右上角 **开发者模式**；
   - 点击 **加载已解压的扩展程序**，选择解压后的 `nova-browser-bridge` 目录。
3. **完成配对**：
   - 在 **系统配置 → 沙箱环境 → 本机 Chrome 扩展** 点击 **生成配对码** 并复制配对包；
   - 点击浏览器工具栏里的 **Nova Browser Bridge** 图标，粘贴配对包并点击 **配对并连接**。

> 配对码 **5 分钟有效且仅可使用一次**。扩展端仅保存设备令牌，服务端数据库只保存令牌的 SHA-256 哈希。

---

## 3. 日常使用与双模交互

- **AI 专属任务标签页**：智能体默认只会新开专属标签页执行 `browser_open` / `browser_snapshot` / `browser_click` / `browser_type` / `browser_hover` / `browser_select` / `browser_navigate` / `browser_tabs` 等操作（支持开放 Shadow DOM 与同源 `iframe`），不会擅自改动你日常打开的页面。
- **非破坏性借用标签页（`browser_tab_borrow`）**：确实需要操作你已打开的页面时，服务端会先核实真实 URL/标题并发起统一 HITL 确认卡片；归还或结束任务时**绝不会调用 `chrome.tabs.remove` 关闭借用标签页**。
- **敏感凭据安全填写（`browser_fill_secret`）**：通过 `secure_form` 加密收集并直接填入页面密码框/输入框，明文凭据绝不进入模型上下文或聊天记录。
- **非阻塞轻协同（`page_action`）**：对「读取当前页 / 填充当前页 / 选择元素」等轻量动作直接询问本机扩展，**20 秒超时、不挂起主运行**，适合快速把当前页面信息交给助手参考。
- **暂停/恢复持久化**：在扩展弹窗中点击 **聚焦窗口**、**暂停/继续** 或 **停止** 当前任务标签页。暂停态会持久化，不会因为短时断网或重启丢失。

---

## 4. 断线重连与多节点部署

- 扩展通过反向 WebSocket（`WS /api/agent/local-browser/ws`，`Sec-WebSocket-Protocol` 携带设备令牌）主动连回服务端，无需用户端暴露公网端口。
- 服务端优雅重启时会下发 WS 关闭码 `1012`（`server restart`），扩展端收到后会在 **500ms** 内快速重连；后端对近期（120 秒内）活跃设备保留最长 **4 秒**重连宽限窗口，避免滚动重启误报离线。
- 多实例部署下，设备在线租约保存在共享数据库（SQLite / PostgreSQL）；未直连扩展的业务实例会通过内部转发接口 `POST /api/agent/local-browser/_internal/forward` 将指令路由到持有该 WebSocket 的节点执行。

---

## 5. 安全边界与快速排查

### 安全边界
- 禁止访问 `chrome://`、`edge://`、`file://`、`javascript:` 等危险协议；
- 所有站点访问仍受 **系统配置 → 网络访问** 的域名策略约束；
- 随时可在扩展弹窗或 **系统配置 → 沙箱环境 → 本机 Chrome 扩展** 一键吊销已配对设备。

### 常见问题

| 现象 | 排查方式 |
| --- | --- |
| 扩展显示未连接 / 离线 | 确认服务地址可达、配对未过期或未被吊销；重启浏览器后扩展会经 `alarms` 自动重连 |
| 提示版本过低 | 在设置页下载最新 `nova-browser-bridge.zip`（当前推荐 `0.3.0`）覆盖解压后在扩展页刷新 |
| 工具提示页面受限 | `chrome://` / `edge://` / 扩展商店页面受浏览器安全策略禁止注入调试器，请切换普通 HTTP/HTTPS 页面 |
| 操作无响应 | 查看扩展弹窗是否处于 **已暂停** 状态；若已暂停，点击 **继续** 即可恢复 |
