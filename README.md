# 领星 SP、SB、SD 广告活动最近 7 天数据

脚本按美西时间计算最近 7 天（包含美西当天）的 SP/SB/SD 广告活动数据。活动即使已停用，只要七天窗口内仍有至少一天日报，就会继续写入其七天汇总；窗口末尾连续查不到日报的第 1–6 天，飞书机器人每天播报“已停用 n 天”；第 7 天停止写入且不再播报。

## 运行

先在 `.env` 中填写：

```dotenv
LINGXING_APP_ID=你的AppId
LINGXING_APP_SECRET=你的AppSecret
```

使用飞书同步功能时，还需在 `.env` 中设置两组表格链接：`FEISHU_SPREADSHEET_URL_FOUR_STORES` 和 `FEISHU_SPREADSHEET_URL_TWO_STORES`。格式见 `.env.example`。

然后运行：

```bash
/usr/bin/python3 get_sp_campaigns_7d.py
```

默认生成 `campaigns_last_7_days.csv`，可直接用 Excel 打开。只查询特定店铺时，可重复提供店铺 `sid`：

```bash
/usr/bin/python3 get_sp_campaigns_7d.py --sid 123 --sid 456
```

如需查询所有国家的全部广告店铺：

```bash
/usr/bin/python3 get_sp_campaigns_7d.py --country-code ALL
```

## 截图中的预设店铺组

图1的三个店铺（Medineed-US、MOQOZO-US、SUZAMED-US）：

```bash
/usr/bin/python3 get_sp_campaigns_7d.py --store-group four-stores --output campaigns_four_stores_7d.csv
```

图2的两个店铺（MOVOLIVI-US、SUZAMED-US）：

```bash
/usr/bin/python3 get_sp_campaigns_7d.py --store-group two-stores --output campaigns_two_stores_7d.csv
```

## 字段说明

- `ACoS`：最近 7 天总花费 ÷ 总广告销售额。
- `广告订单`：接口字段 `orders` 的 7 天合计。
- `点击`：接口字段 `clicks` 的 7 天合计。
- `超预算时间`：读取 SP/SB/SD 活动接口的 `lastOverBudgetAt`，仅在日期等于本次表格数据日期，且时间处于 **07:00（含）至 24:00（不含）** 时保留，显示为 `HH:MM`。不沿用凌晨 00:00–07:00 或其他日期的时间。
- `当天花费`：只累加数据日期当天日报的 `cost`，与七天汇总花费分开；当天没有日报记录时为 0。

每日飞书同步在每个活动块内，按 B 列的 **“预算烧完时间”** 标签定位目标行，更新该行日期区块的最左侧单元格。隐藏行仍占物理行号，不能固定使用“指标行 + 3”；例如 `YETIstraw-ZD-3` 的指标在第 171 行，目标在第 177 行，第 174 行实际是关联商品竞价。标签缺失或重复时停止该页签写入。当日 07:00–24:00 有超预算时写入该时段最近一次时间，**07:00–15:00（不含 15:00）标红**，15:00 及之后为普通白底；没有超预算，或仅在 00:00–07:00（不含 07:00）超预算时，写入全天花费（数值、两位小数、普通白底），不是只取 07:00 后的花费。复制来的旧红底会重置。回读校验使用同一标签行，不再校验固定偏移位置。

例如，当天只有 06:30 超预算则填当天花费；07:00 超预算则填 `07:00`；06:30 与 13:44 都超预算则填 `13:44`。接口返回最近一次时间，同一天两个时段都有记录时，07:00 后的那次更晚，因此会保留。实时取数与 `--report-file` 快照写入均执行同一时段规则，不自动补写已完成的历史区块。

定时任务自动保存 `state/daily-report-店铺组_日期.json`，包含活动 ID、店铺 ID、当天花费和 `lastOverBudgetAt` 原始值，供核查日期与时间来源。修复后的断点签名包含预算标签行号，旧版本的完成记录不能跳过新的定位与校验。预检跳过或回读失败时任务返回失败状态，不能把部分完成报告为全部成功。

旧版本已经完成的区块可用 `repair_budget_row_positions.py --date YYYY-MM-DD --sheet-id 页签ID --output state/修复清单.json` 只读预检。脚本核对历史断点、区块日期和活动标签，只把旧固定位置中的时间或单日花费搬到正确预算行；只有凌晨时间、缺少当天花费的旧记录会拒绝修复，避免把未知花费写成零。确认清单后使用新输出文件名并增加 `--apply`，先备份再写入并逐格回读；不重算七天指标、不发送消息、不推测恢复被旧版本覆盖的竞价或策略原值。

飞书 Sheets 样式接口只接受其列出的数字格式：时间文本使用 `@`，当天花费使用 `#,##0.00`（带千分位、两位小数）。裸 `0.00` 不在支持列表中，会返回 `90204 invalid formatter`，不能靠重试解决。格式列表见[飞书官方文档](https://open.feishu.cn/document/ukTMukTMukTM/uMjM2UjLzIjN14yMyYTN)。修复后按原数据日期重跑，尚未完成回读校验的区块会重新写入。

全页签同步前，需将各页签最右侧完整五列复制到右侧相邻五列，并保留复制来的旧日期；脚本会将副本改成目标数据日期。未复制的页签会跳过并在日志中显示区块位置，避免覆盖历史数据。

仅同步飞书中未隐藏的候选页签。四店铺候选清单已加入新增的 `YETI`（`dHZJu5`），与原有 `MQ-YETI` 分别同步。每次运行会读取 V3 单页元数据中的 `hidden` 状态；V2 工作簿清单没有该字段，不能直接用于判断可见性。隐藏页签不会参与活动匹配、预检或写入。

这里的“当天”指表格数据日期；每日 14:55 任务仍使用东八区执行日的上一自然日。时间按接口返回的钟表时间比较，不额外转换时区。[领星文档](https://apidoc.lingxing.com/new/api-docs/newAd/baseData/spCampaigns/)只提供最近一次 `lastOverBudgetAt`，不提供按日期查询的超预算历史；历史补跑时如最近一次时间不属于目标日期，将填写目标日期的当天花费。需要保存完整历史时，应保留当日 `--save-report` 快照。旧快照缺少单日字段时会拒绝写入并提示重新取数。

## 14:55 后“已复制”自动补写

`feishu_copy_command_bot.py` 让两位指定用户在飞书私聊机器人发送精确指令 `已复制` 后，自动补写其绑定店铺组的数据：A 用户对应 `four-stores`，B 用户对应 `two-stores`。它只接受 `.env` 中白名单的 `open_id`，只在东八区当天 14:55 后处理，并以“执行日期 + 店铺组”记录状态，重复消息不会重复写入。

在 `.env` 补充 `FEISHU_EVENT_VERIFICATION_TOKEN` 和 `FEISHU_COPY_COMMAND_USERS`（格式见 `.env.example`）。然后在飞书开放平台的自建应用中：启用机器人能力，订阅事件 `im.message.receive_v1`，并把事件订阅的请求地址指向该服务的公网 HTTPS 地址。例如本机监听：

```bash
/usr/bin/python3 feishu_copy_command_bot.py --host 127.0.0.1 --port 8088
```

飞书需要能访问这个地址，因此在部署主机上还需用现有的 HTTPS 反向代理或隧道将公网 `/` 转发到 `127.0.0.1:8088`。首次配置可先校验环境变量：

```bash
/usr/bin/python3 feishu_copy_command_bot.py --check-config
```

如果 A、B 正是当前两个同步结果接收人，可用下面的命令生成 `FEISHU_COPY_COMMAND_USERS` 的配置行，再复制到 `.env`：

```bash
/usr/bin/python3 feishu_copy_command_bot.py --resolve-receiver-open-ids
```

生产环境可使用随项目提供的 `com.mailing.lingxing-copy-command-bot.plist` 作为第二个 launchd 服务。它和每日 14:55 定时任务并行运行；复制脚本更新到 `/Users/mailing/Library/Application Support/LingxingSync/` 后，再将 plist 安装到 `~/Library/LaunchAgents/` 并由 launchd 加载。

机器人启动补写后会即时确认，并在任务完成或失败后私聊触发用户；具体过程记录在 `logs/copy_command_fill.log`，状态记录在 `state/copy-command_日期_店铺组.json`。

使用的公开接口：

- `POST /basicOpen/baseData/account/list`
- `POST /pb/openapi/newad/portfolios`
- `POST /pb/openapi/newad/spCampaigns`
- `POST /pb/openapi/newad/spCampaignReports`
- `POST /pb/openapi/newad/hsaCampaigns`
- `POST /pb/openapi/newad/hsaCampaignReports`
- `POST /pb/openapi/newad/sdCampaigns`
- `POST /pb/openapi/newad/sdCampaignReports`
