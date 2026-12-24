# MQTT 证书信任引导（M1）

- 原始 1.0.60 + SDK 0.4.1、JSON WebSocket、MQTT transport、绑定与原厂确认机制不变。只调整 OptionsFlow 的 MQTT 证书入口，普通网关设置不再要求 SHA，也不会因保存界面清除旧 pin。已正确配置的用户不需要重新设置。
- 原生 HA Core 2025.4.2 的 OptionsFlow HTTP 创建/更新接口要求管理员：[options flow API](https://github.com/home-assistant/core/blob/2025.4.2/homeassistant/components/config/config_entries.py#L258-L300)。进入“MQTT 证书信任设置”后选择“引导核验证书”，再明确勾选“现在读取公开证书”。仅使用已有配置的网关 ID 和数值 IP/端口，以当前 MQTT 使用的网关名称作为 SNI。
- 读取阶段是专门的有界无认证 TLS 握手，未发送 HTTP/MQTT、用户名、令牌、客户端证书或执行设备命令。读取到的公开叶证书仅用于展示，不代表信任。显示完整 SHA-256、之前保存的指纹、路由、证书主题/签发者、DNS 声明与有效期。
- 用户必须通过独立可信历史记录比对完整指纹，或在排除其他设备/中间人的受控网络中直接核实物理网关身份，再选择核验依据并明确确认。如果无法独立确认，取消；单纯相同 IP、MAC、mDNS 或设备自述不能证明身份。此界面不声称自动验证自签身份。确认时重新读取且检查保存的路由、此前 pin 与本次确切指纹一致，否则放弃，不改变原信任。证书失效或读失败不保存。
- 保存的值仍是原有 mqtt_led_cert_sha256。实际独立 MQTT 握手继续使用原 aiohttp.Fingerprint（或无 pin 时的系统 CA 与主机名验证），不做自动刷新/不安全回退。证书改变后只能重新独立核验。高级手动信任入口保留；改用 CA 需要单独确认，无法通过 CA 时 LED 不可用，普通控制不受影响。
- 用户无可信历史记录且无法排除中间人时，本流程不能自动建立可信自签身份。仍需要独立验证，而不是手填或盲点确认；这是安全边界。没有额外账号，不改变生产 HA 配对或原厂绑定。
- 测试使用真正 Core OptionsFlowManager 与 localhost TLS fixture，模拟正常、取消、未确认、不同证书、路由改变、手填错误、CA 切换、原有绑定保留，验证每次 TLS inspection 的应用层收包为空。不连接用户真网关。
