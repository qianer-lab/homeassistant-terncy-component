# 当前小燕 1.0.60 原位升级和回退（使用者手动执行）

此步骤用于已有的同域 `terncy` 配置条目，**不要卸载集成、删除设备、重新配对或编辑 .storage**。兼容性测试无需 HA 升级。管理员需要确认操作窗口、磁盘空间和正确配置路径；没有安装或重启任何真实系统。

### 1. 找对目录，留下两份备份

从 HA「设置 → 系统 → 备份」创建包含 HA 配置的完整备份，下载到安全位置，妥善保存解密材料，确认能找到这份备份。包含网关凭据的内容不要发到 GitHub 或聊天。[HA 备份说明](https://www.home-assistant.io/common-tasks/general/backups/)。

Supervised 的宿主机目录**可能**是 `/usr/share/hassio/homeassistant`，容器里通常是 `/config`；以实际挂载为准。以下在宿主机运行；校验脚本需要 Python 3.9 或以上。不要在同一 HA 安装另一份 `terncy` 域，不要把代码装进 `.storage`。如果安装由 HACS 管理，更新路径和后续覆盖行为也要先确认。

```sh
CFG=/usr/share/hassio/homeassistant          # 按实际挂载调整
test -f "$CFG/configuration.yaml" && test -f "$CFG/custom_components/terncy/manifest.json" || exit 1
SRC=/absolute/path/to/verified-checkout/custom_components/terncy
BUNDLE=/absolute/private/backup/terncy-before-led-UNIQUE  # 仓库和 CFG 之外；必须不存在
TOOL=/absolute/path/to/verified-checkout/tools/terncy_upgrade_guard.py
EXPECTED='替换为发布方给出的64位组件目录SHA256'  # 替换整个占位符（不是 ZIP SHA，也不是 commit SHA）
```

先从信任的精确提交/发布包验证 SHA，而不是把对同一陌生文件计算出来的两个值当成来源认证。工具的 `fingerprint` 对组件全部常规文件的相对路径和 SHA-256 做确定性二次摘要，维护者可在干净的、已核验的发布 checkout 上运行，随对应提交发布。工具拒绝符号链接、特殊文件、打错域/版本、摘要不符和危险重叠路径。原版若有本地修改也应备份实际内容，**不能只重新下载上游 tag 充当备份**。

```sh
python3 "$TOOL" plan --config "$CFG" --source "$SRC" --expect-source "$EXPECTED"
python3 "$TOOL" prepare --config "$CFG" --source "$SRC" --expect-source "$EXPECTED" --bundle "$BUNDLE"
```

第一条只读。第二条只向新建的私有备份目录写入，经逐文件内容摘要核验的 `previous/`、`candidate/` 及 `backup-manifest.json`。两者均不写实际 HA 配置。完整备份负责配置/授权/注册表和系统状态；这份备份只负责实际组件文件，不能代替完整备份。文件内容校验不是用户/组/ACL 的备份，部署时以原组件的权限和属主为准。不要提交备份或把备份放入公开目录。

### 2. 原位切换

先停止 **Core**（不是卸载 Supervisor），确认当前实际运行目录和备份无误。使用有相应权限的维护账号，从 `$BUNDLE/candidate` 复制一份到同一文件系统的临时位置，再对其运行 `fingerprint` 核对 `EXPECTED`。将现有 `custom_components/terncy` 暂存到同文件系统中**组件扫描目录之外**，将验证后的目录改名为 `custom_components/terncy`；如第二次改名失败，启动前把暂存原目录改回。不要覆盖式散拷贝，避免新旧文件混在一起。检查属主/可读权限后再启动 Core。不要改配置条目或注册表，不要把回退副本当成第二个 HA 自定义组件加载。

首次启动先保持扩展默认关闭，确认原设备、实体 ID、已有自动化和设备组/场景选项正常，再启用扩展、选择一个按键验收，详见 [LED 界面与测试](ha-2025.4.2-led.zh.md)。

### 3. 回退只换组件，不碰用户数据

```sh
python3 "$TOOL" rollback-plan --config "$CFG" --bundle "$BUNDLE"
```

它验证备份完整性，并确认当前组件源文件匹配旧版或候选；运行 Core 生成的 `__pycache__/*.pyc` 不影响这项比对，备份本身仍校验所有文件。不匹配则先停止并调查，不要覆盖他人修改。停止 Core，用同样的临时副本和改名流程恢复 `$BUNDLE/previous` 到原位置，验证副本的完整内容摘要等于原备份记录，保留回退前候选副本，启动 Core。

**配置回退边界：** 原 1.0.60 的启动入口处理旧选项，旧 OptionsFlow 只认识设备组和场景；新字段不代表旧版也能编辑它们。退回之后先不要保存旧版选项（旧表单保存可能移除新字段）。单换目录不会抹掉可能留下的新增实体 registry 记录或完全撤回新增选项，个别新增实体可能暂时 unavailable；旧实体和原自动化应正常。若要求逐项恢复到更新前的选项/实体注册状态，使用更新前完整 HA 备份恢复；这会回退其范围内更新后的其他变更。**不要手改 .storage、联网拷贝 token，或重新配对作为常规回滚。**

该工具只执行检查和向指定离线目录备份，不会调用 HA 服务、控制设备、部署或重启。
离线验证记录：4 个临时文件系统演练测试通过，覆盖 plan 不写入、备份保留本地补丁、源目录/备份核验、模拟切换与恢复、.storage 未变化以及拒绝错包/篡改/已用备份/重叠路径。另在 Python 3.13.5 / Home Assistant Core 2025.4.2 加载精确 a22a45d 上游，实际验证旧选项监听不因新增字段触发重载，原导出开关仍有效；旧选项表单保存只返回它认识的键。没有使用任何真实 HA 账户或网关，也没有实机升级/恢复。

## 1.0.60-LED 增强候选（回移植连接修复）
本候选以原 1.0.60-LED 的代码（1617549）为保留基线并回移植官方 1.0.62 的连接修复，集成 manifest 仍为 1.0.60，依赖自动升级 terncy 0.4.2，**不升级 HA Core、不重新配对**。原版和已交付的 1.0.60-LED ZIP 保留。首次启用 LED 前检查网关身份：若原配置地址未设置指纹，保持原地址兼容；动态地址/端口只在实际 TLS 握手通过既有证书信任或显式确认的指纹后迁移，不通过则保留最后认证路线。不要填抄自陌生设备的指纹。回退使用升级时保存的原 1.0.60 目录；完整重启 Core 后由 HA 依赖管理使用原 manifest 的依赖，完整备份仍用于恢复新增选项。实机测试必须确认原自动化动作、断网恢复和 LED 与继电器隔离；不会对现有 HA 直接写入。
