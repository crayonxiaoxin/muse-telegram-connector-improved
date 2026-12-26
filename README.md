# muse-telegram-connector-improved

让 [Muse](https://muse.ai) 以一个 Telegram bot 的身份收发消息的自定义连接器：常驻监听长轮询落队列，5 秒 hook 唤醒 agent 回复，1 分钟定时任务兜底。bot token 只存放在 Muse 的保险库里，代码和日志里不出现明文。

## 快速开始

1. 在 Telegram 里找 @BotFather 用 `/newbot` 建一个 bot，保存 token；再用 `/setprivacy` 把隐私模式设为 Disable（群里才能看到全部消息）。
2. 把本仓库链接发给你的 Muse，让它按 `connector/CONNECTOR.md` 登记 token（provider `telegram-bot`，placement `url_path_segment:/bot{}`，host `api.telegram.org`），token 只填进保险库的安全页面。
3. 克隆本仓库到固定位置，在根目录运行 `bash deploy.sh`：连接器与 relay 脚本以符号链接部署进工作区，生成 `local.json` 模板，并安装 systemd 托管的监听服务。
4. 在 `~/workspace/telegram-relay/local.json` 填 bot 身份与访问控制（`bot_username` / `bot_id` / `owner_ids` / `group_ids`，只放本机、不进仓库）。
5. 验证：`python3 ~/workspace/custom-connectors/custom.telegram-bot/bin/tg.py get-me` 返回 `ok: true` 即成功。

## 主要改良

- 发送：文件、语音（自动转 Opus）、音频、GIF、贴纸、相册、位置、投票；编辑/删除/转发/复制/置顶；长文自动分段，格式出错降级纯文本，429 按 `retry_after` 退避。
- 按钮：inline 按钮即时应答，点选后原消息变「⏳ 已选…正在处理」并锁定防重复点，处理完编辑为「✅ 已选」清按钮；命令菜单 `/ping`、`/status`、`/help` 由监听零 LLM 直答。
- 入站不丢信息：纯媒体、编辑消息、按钮回调、表情回应、相册分组、引用与转发来源都进队列；相册合并处理，语音先转写。
- 防重复：队列原子认领（claim 租约）防重复回复，outbox + dedupe key 防重复发送。
- 健康与维护：心跳 + 最近成功拉取双判假活，群白名单，每周归档旧记录；`tests/` 有离线单元测试。

更完整的改良清单见 [IMPROVEMENTS.md](IMPROVEMENTS.md)，值守规则见 [relay/RULES.md](relay/RULES.md)。

## 鸣谢

本项目源自 [twiceyuan/muse-telegram-connector](https://github.com/twiceyuan/muse-telegram-connector)（基于其 commit `51734a8`），感谢原作者打下的连接器、relay 与 systemd 托管基础。后续改良在实际使用中逐步补齐，见 IMPROVEMENTS.md。

## License

MIT，见 [LICENSE](LICENSE)（原作者 twiceyuan）。
