# Nova Browser Bridge（Chrome / Edge 扩展）

将本机 Chrome / Edge 浏览器安全连接到 Nova Studio。连接后，AI 智能体会在**专属任务标签页**内执行网页操作（可直接复用你浏览器中已有的登录态和内网访问能力），绝不会擅自接管或改动你日常已打开的标签页。

## 安装与配对（3 步）

1. **解压扩展包**：将从 Nova Studio 设置页下载的 `nova-browser-bridge.zip` 解压到本地固定目录。
2. **加载到浏览器**：
   - Chrome 打开 `chrome://extensions`，Edge 打开 `edge://extensions`；
   - 开启右上角 **开发者模式**；
   - 点击 **加载已解压的扩展程序**，选择解压后的 `nova-browser-bridge` 目录。
3. **粘贴配对包**：
   - 在 Nova Studio「系统配置 → 沙箱环境 → 本机 Chrome 扩展」中点击 **生成配对码** 并复制配对包；
   - 点击浏览器工具栏中的 **Nova Browser Bridge** 图标，粘贴后点击 **配对并连接** 即可。

## 安全说明

- 扩展仅向 Nova Studio 后端建立反向 WebSocket 长连接，配对码 5 分钟有效且仅可使用一次。
- 本地仅保存设备令牌（后端仅存 SHA-256 哈希），随时可在扩展弹窗或 Nova Studio 设置页一键吊销。
- AI 默认仅操作自己新开的专属标签页；禁止访问 `chrome://`、`edge://`、`file://`、`javascript:` 等危险协议。
- 你可以随时在扩展弹窗中 **聚焦窗口**、**暂停/继续** 或 **停止** 当前任务标签页。
