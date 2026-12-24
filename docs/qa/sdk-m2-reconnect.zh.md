# M2 官方 SDK 0.4.2 与最小重连修复

基于完整 M1 feae770bddffabd533f550d4b5e5dc89a0b13f59，保留 M1（0.4.1）独立候选及实机成功 1b5a8f1。M2 首先将实际运行依赖换成官方 terncy==0.4.2，其他 SDK、原始 JSON WebSocket、LED MQTT TLS/codec/route、绑定和设备页代码不变。

## 实际 A/B 模拟证据

本地 Core 2025.4.2 / Python 3.13 / websockets 15.0.1。0.4.2 用独立官方 wheel overlay，不修改 M1 环境（wheel SHA256：644ac9c0ff240402f0286a335ec60734b434736da53d20af8055032d897037f1）。直接对比官方 SDK 源文件：0.4.2 增加空 IP 保护、WebSocketException 捕获以及 finally 清理连接和广播 Disconnected，没有替换 JSON 协议。

- 0.4.1：真实回环 WSS 压缩 binary JSON 枚举成功；正常关闭后 SDK 保留旧连接引用、is_connected 仍真且没有 Disconnected（本地复现，非新缺陷）。
- 0.4.2：相同读取成功；正常关闭清空连接并广播 Disconnected。Core 原始 TerncyGateway clean close 和 abnormal close 后，通过原 SDK 恢复设备枚举、按键自动化及原继电器 execute，原实体不重复；模拟 MQTT 503 不影响 JSON。
- 仅升级包后发现剩余集成层问题：在原 reconnect 的 2 秒 sleep 期间调用明确 stop，结束等待仍重新连接。原始代码复现断言失败（queued reconnect survived explicit stop）。
- 最小修复：sleep 返回后重新检查 _stopped，再沿用原 SDK reconnect；不替换 transport、不新增心跳、不变 MQTT/JSON 地址、不重发旧命令。相同 fixture 重跑后，clean/abnormal、旧事件、原普通控制及明确 stop 均 PASS。

CI 会使用官方 0.4.2，运行 M1 全量测试、实际 WSS 回环 A/B（结束后降级官方 0.4.1 重现已知 clean-close 差异）；原始 M1 独立包继续可回退。真正 Armbian/LAN、网关 IP 迁移、长期运行、实际控制和物理 LED 仍需用户现场验收。M3 通用实体反馈未加入。
