# 美股数据双 Pipeline 设计（us_dividend / us_split）

- 日期：2026-12-30
- 状态：已确认（用户批准）
- 关联：现有 baidupan 消息管道（FileProcessor / BaiduClient / SFTPClient）

## 1. 背景与目标

两个百度网盘分享源（九章量化数据，日常更新），需要两个**相互独立**的 pipeline：

1. **us_dividend**（美股分红）：`https://pan.baidu.com/s/1xmQKoCAye2OAl5vbC0aTWw` 提取码 `ku6b`
2. **us_split**（美股拆合股）：`https://pan.baidu.com/s/1ZDMEE4gwP6-Rdt7lxv819Q` 提取码 `qcc7`

每个 pipeline 完成：共享目录 → 转存个人网盘 → 下载「过去2个月 + 未来2个月」窗口数据 → 上传 SFTP（目录结构与网盘一致）。调度由用户自建定时任务完成，本项目只提供 main.py 参数入口。

## 2. 数据源目录规律（2026-12-30 实测）

```
us_dividend/                                  us_split/
├── year=2000/                                ├── year=1978/
│   └── 2000.parquet        (老年份:年文件)     │   └── 1978.parquet
├── ...                                     ├── ...
├── year=2026/                                ├── year=2026/
│   └── month=12/                             │   └── month=MM/
│       └── day=30/                           │       └── day=DD/
│           └── 20261230.parquet  (近年:日分区) │           └── YYYYMMDD.parquet
└── year=2027/ (目录已建满12个月)               └── year=2027/ (仅建到 month=02)
```

关键规律：

- 近年（2026+）两个源均为 `year=YYYY/month=MM/day=DD/YYYYMMDD.parquet` 日分区
- **未来数据预发布**：当前月一次性预填全部交易日（含明天的文件，有内容）；未来月只有已公告事件日期（越远越稀，+2月仅1天）；split 的未来月目录严格滚动 2 个月
- **±2 月窗口 = 每日增量全集**（已确认策略：窗口全量覆盖，不做增量识别）
- 单文件 0~0.06MB，窗口内约 100+ 文件、共几 MB
- 最新月目录可能混有 `九章量化官方渠道公告.docx`，随月目录一并下载上传

已知限制（实测）：转存副本 mtime 全被重置为转存时刻；分享页直列 API 被风控拦截（-7 + hitrisk）——均不影响本设计（窗口全量覆盖不依赖 mtime/增量识别）。

## 3. 架构

```
python main.py --us-dividend     # pipeline 1
python main.py --us-split        # pipeline 2
        │
        ▼
UsDataProcessor(settings, source='dividend'|'split')   [新，src/processor/us_data_processor.py]
  1. 命令链（单会话，复刻生产 transfer_to_temp_and_get_folders 模式）:
       cd / → rm <temp_dir>(无条件) → mkdir <temp_dir> → cd <temp_dir> → transfer <link> <code>
     转存落点: <temp_dir>/us_dividend/ 或 <temp_dir>/us_split/
     转存结果解析复用现有 _classify_transfer_output + 退避重试
  2. BaiduClient.list_directory(path) [新方法] ls + 解析条目(目录/文件)
     → 识别 year=* 下含 month=* 的月分区结构
  3. 窗口筛选: [今天-PAST月, 今天+FUTURE月] 闭合区间内的 year=YYYY/month=MM
     → 窗口内月目录的整棵子树（day=DD + 全部文件）
     （老年份 year=YYYY/YYYY.parquet 年文件不在窗口，天然跳过）
  4. BaiduClient.download_file 逐个下载到本地 temp
  5. SFTPClient(custom_config) 上传:
     <US_SFTP_REMOTE_PATH>/us_dividend/year=YYYY/month=MM/day=DD/xxx.parquet
     （结构镜像网盘；SFTP 凭据复用现有 SFTP_* 配置）
  6. 清理本地临时目录 → 钉钉报告 → 退出码（0=全部成功 / 1=有失败）
```

### 关键决策记录

| 决策点 | 选择 | 理由 |
|---|---|---|
| 列目录方式 | BaiduPCS-Go ls | 生产验证稳定；今日 ls -7 报错定性为调试高频触发的临时风控（实测可恢复） |
| 网页 API 列目录 | 不采用 | 仅用于本次分析，不进入 pipeline |
| 转存策略 | 先删后整目录转存 | 数据源即全量历史（几十MB），重转=拿最新全量副本；生产已验证的无条件 rm 命令链 |
| 临时目录 | 每管道独立 `/temp_us_dividend`、`/temp_us_split` | 避免与现有 baidupan 管道正在用的 `/temp_report` 撞车互删 |
| 重跑策略 | 窗口全量覆盖上传 | 数据量小；数据商修订历史可自愈；无需状态表 |
| SFTP | 复用现有 SFTP_* 凭据 + 新目录键 /us_equity | 同一台服务器（用户确认），YAGNI 不加独立凭据键 |
| 数据库状态表 | 无 | 窗口小，全量覆盖自愈 |

## 4. 配置（全部有默认值；缺配置不报错；同步 .env.example）

| 配置键 | 默认值（写死在 settings.py 作 fallback） | 说明 |
|---|---|---|
| `US_DIVIDEND_SHARE_LINK` | `https://pan.baidu.com/s/1xmQKoCAye2OAl5vbC0aTWw` | 分红源分享链接 |
| `US_DIVIDEND_SHARE_CODE` | `ku6b` | 分红源提取码 |
| `US_SPLIT_SHARE_LINK` | `https://pan.baidu.com/s/1ZDMEE4gwP6-Rdt7lxv819Q` | 拆合股源分享链接 |
| `US_SPLIT_SHARE_CODE` | `qcc7` | 拆合股源提取码 |
| `US_DIVIDEND_TEMP_DIR` | `/temp_us_dividend` | 个人盘临时转存目录 |
| `US_SPLIT_TEMP_DIR` | `/temp_us_split` | 个人盘临时转存目录 |
| `US_SFTP_REMOTE_PATH` | `/us_equity` | SFTP 目标根目录 |
| `US_WINDOW_PAST_MONTHS` | `2` | 窗口回看月数 |
| `US_WINDOW_FUTURE_MONTHS` | `2` | 窗口前瞻月数 |

SFTP 连接凭据（host/port/username/password）直接复用现有 `SFTP_HOST`、`SFTP_PORT`、`SFTP_USERNAME`、`SFTP_PASSWORD`（已存在并校验）。目标路径例：`/us_equity/us_dividend/year=2026/month=12/day=30/20261230.parquet`。

## 5. 错误处理

- **转存失败**：复用现有失败检测（BaiduPCS-Go 退出码恒 0，必须解析输出文本）+ 退避重试；确定性失败（提取码错/分享失效）不重试直接告警
- **列目录失败**：快速失败退出码 1（整个管道无意义继续）
- **cookies 失效**：BaiduPCS-Go 命令报错时日志明确提示「请更新百度 cookies」
- **单文件下载/上传失败**：不中断整批，计入统计；最终有失败 → 退出码 1
- **下载落盘路径**：BaiduPCS-Go 下载到 `<savedir>/<uid>_<用户名>/` 子目录，复用现有 `_find_downloaded_file` 递归查找逻辑
- **窗口内文件数为 0**：视为异常（正常窗口应有文件），告警并退出码 1

## 6. 通知

复用 DingtalkNotifier，每次运行发送报告：源名称、转存结果、窗口范围（如 2026-10 ~ 2027-02）、文件总数、成功/失败数、耗时。

## 7. 测试

- **单元测试**（不碰网络）：窗口月份筛选（含跨年边界，如 11月→ 窗口 09~次年03）、分区识别（月分区 vs 年文件目录）、SFTP 路径映射、ls 输出解析
- **联调**：真实跑一次 `--us-dividend` 与 `--us-split` 全流程，核对 SFTP 目录结构与文件

## 8. 明确不做（YAGNI）

- 数据库状态表 / 增量识别（md5 diff）
- 交易日历判断
- 并发下载（文件太小）
- 独立 SFTP 凭据键（与主 SFTP 同台，复用即可）

## 9. 风险与已知问题

- 百度风控波动可能间歇影响转存/下载（现有退避重试兜底；定时任务一天一次低频，风险远低于调试强度）
- cookies 过期需人工更新（与现有运维一致，失败有钉钉告警）
- 数据商更换分享链接 → 改 `.env` 即可（无需改码）
- 数据商调整分区结构（如月分区消失）→ 窗口筛选按 `month=` 子目录识别，年文件目录自动跳过；结构性变化需重新评估
