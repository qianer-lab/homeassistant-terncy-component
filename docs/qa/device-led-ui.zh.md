# 真实按键设备页的原生 LED UI

以实机已确认的 1b5a8f169a5a5a4c60f2ad9d8b89c1faef07d0fd 为父提交；保持 stock terncy==0.4.1、原始 WebSocket/设备/事件与 MQTT transport/TLS/protobuf 框架不变。仅在已通过实际 Attr41 布尔读回资格的现有实体端点 EID 下增加原生实体，而非虚拟设备。

| HA 设备页区域 | 新增项 | 行为 |
| --- | --- | --- |
| 控制 | 原独立 LED Switch（既有 unique ID） | 仅独立模式允许开关；原继电器不变 |
| 传感器 | binary_sensor 指示灯状态，unique ID `<EID>_button_led_status` | 真实 Attr41 0/1，缺值/断连未确认时不可用，不把未知写成关；模式切换 ID 不变 |
| 诊断 | sensor 指示灯管理模式与指示灯绑定目标 | 当前同一 entry 的授权模式、通过 UUID 校验后的真实友好名称；目标删除/重命名正确处理，同名新实体不能接管；长名称完整列表在详细属性 |
| 配置 | button 取消本地指示灯绑定 | 已授权本地映射才创建；直接删除本键在同一个 OptionsFlow 配置字典中的条目，立即撤销本地控制，不执行任何 Attr41 写入或原厂 App 绑定修改 |

Factory/follow 的状态实体按 HA 原生读取节奏做额外只读校对，复用既有串行锁，不增加任何控制权限；独立模式沿用 30 秒回读。没有可靠报告时仍不保证实时，用户需要等有效读回。

## 原生编辑入口的实际限制

Home Assistant Frontend 20250411.0 的 [device page](https://github.com/home-assistant/frontend/blob/20250411.0/src/panels/config/devices/ha-config-device-page.ts#L334-L355) 已在真实设备信息区提供所属集成入口（config_entry 链接）；[分类逻辑](https://github.com/home-assistant/frontend/blob/20250411.0/src/panels/config/devices/ha-config-device-page.ts#L200-L229) 将 entity_category/native domain 渲染为设备页区域。点击该集成链接，再点配置 → 按键绑定，选当前 EID。原生设备页的 entity service rows 不支持把任意 OptionsFlow 多实体选择器嵌进去，也没有验证过按 EID 自动预选的 URL，本版本不伪造此功能。因此多目标新增/修改仍使用唯一既有 OptionsFlow 入口，不删除已可用设置，不做第二套数据。设备页取消使用相同配置映射；只读 mode/targets 为诊断展示，无独立写接口。

证书指纹输入简化单独研究：仅对身份已验证的网关无凭据获取公开叶证书，并基于独立可信证据确认这台网关的身份与指纹，经用户明确确认后安全持久化；后续实际握手必须比对，证书改变/不符停止鉴权，不能自动信任 LAN 上任意证书。此候选不改 TLS。

本地核心验证：HA Core 2025.4.2、terncy 0.4.1，原生实体平台、registry、button.press、状态订阅和 TLS 模拟 MQTT 回读；真实 iOS 设备页视觉及网关/物理 LED 效果待现场。原厂 LED 绑定查询能力仍未确认。
