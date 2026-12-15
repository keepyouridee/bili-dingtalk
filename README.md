# B站 UP主 动态/投稿 → 钉钉机器人

监控指定 B 站 UP 主的**投稿视频**和**动态**，提取其中的文字内容，通过钉钉自定义机器人推送到群里或你的钉钉单聊。

- 只依赖 Python 标准库，**不需要 `pip install`**，Python 3.8+ 即可
- 抓取：投稿视频标题 + 简介；动态正文（支持纯文字、图文、视频分享、专栏分享、转发、Opus 等）
- 推送：钉钉机器人 Markdown 消息，支持**加签**和**自定义关键词**
- 自动处理 WBI 签名、自动获取 `buvid3`/`buvid4` 指纹、SQLite 持久化去重
- 每个来源（动态 / 投稿）首次成功抓取只记录基线，不补发历史内容；某个来源失败不会阻塞另一个来源；新增 UP 主也按同样规则处理
- 两种运行方式：**GitHub Actions 定时（免服务器）** 或云服务器 systemd 常驻；也支持 `--once` 单轮运行

> 不含的功能：视频 CC 字幕抓取和语音转文字（ASR）；纯图片且没有任何文字的动态会被跳过；直播推荐/广告类动态会跳过。这些都可以在理解代码后自行扩展。

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `monitor.py` | 主程序：抓取、解析、去重、钉钉推送 |
| `config.example.json` | 配置模板 |
| `config.actions.json` | GitHub Actions 使用的配置（不含密钥，使用 Actions Secrets） |
| `.github/workflows/monitor.yml` | GitHub Actions 定时工作流 |
| `tools/bili_qr_login.py` | 可选：扫码获取/刷新 B 站 Cookie |
| `deploy/bilipush.service` | systemd 服务文件 |
| `tests/test_monitor.py` | 离线单元测试（不访问网络） |

## 1. 准备配置

### 1.1 获取 B 站 Cookie

在电脑上的 Chrome / Edge 中登录 B 站，然后：

1. 打开目标 UP 主的空间动态页，例如 `https://space.bilibili.com/2/dynamic`。
2. 按 `F12` 打开开发者工具，切到 **Network（网络）**，刷新页面。
3. 在请求列表里点一个 `api.bilibili.com` 的请求（例如包含 `feed/space` 或 `nav` 的请求）。
4. 在 **Headers → Request Headers** 里找到 `Cookie`，复制完整的一整行。
5. 确认其中包含 `SESSDATA=...`，把它填到 `config.json` 的 `bilibili.cookie`（或环境变量 `BILI_COOKIE`）。

说明：

- Cookie 有时效，通常几周到几个月会过期。过期后日志里会出现 `-101` 或持续 `-352`，替换成新 Cookie 并重启服务即可。
- Cookie 相当于登录凭据，不要发到公开仓库、群聊或截图里。`config.json` 建议设置成仅当前用户可读（`chmod 600`）。
- 程序会自动请求 B 站 `finger/spi` 接口补上 `buvid3`/`buvid4`；如果接口返回里已有这两个值，会直接使用你的值。
- 也可以不用开发者工具，改用扫码工具（需要 `pip install segno`）：`python tools/bili_qr_login.py login --config config.json`，按提示打开 `.login/qr-login.png` 扫码即可。

### 1.2 创建钉钉机器人

1. 在钉钉里打开一个群（也可以建一个只有自己的群）。
2. **群设置 → 机器人 → 添加机器人 → 自定义**。
3. 安全设置推荐选择 **加签**，把 `SEC` 开头的密钥复制下来，填到 `dingtalk.secret`。
4. 也可以选择 **自定义关键词**，例如填 `B站监控`，再把同样的词填到 `dingtalk.keyword`。程序会自动把关键词加进消息标题和正文。
5. 复制 Webhook 地址，填到 `dingtalk.webhook`。

> 如果机器人使用 IP 白名单，需要把云服务器的公网 IP 加进去；没有配置白名单时可以忽略。

## 2. 填写 config.json

> 本地验证/云服务器使用 `config.json`；GitHub Actions 使用不含密钥的 `config.actions.json`，Cookie/Webhook 等通过 Actions Secrets 注入。两者字段含义相同。

```bash
cp config.example.json config.json
# Windows 下：copy config.example.json config.json
```

编辑 `config.json`：

```json
{
  "ups": [
    { "mid": 2, "name": "碧诗（示例，可改成你要监控的 UP）" }
  ],
  "bilibili": {
    "cookie": "SESSDATA=...; bili_jct=...; buvid3=...",
    "pull_videos": true,
    "pull_dynamics": true,
    "max_items_per_up": 5,
    "request_interval_seconds": 1.5,
    "timeout_seconds": 15
  },
  "dingtalk": {
    "webhook": "https://oapi.dingtalk.com/robot/send?access_token=...",
    "secret": "SEC...",
    "keyword": ""
  },
  "poll_interval_seconds": 300,
  "push_on_first_run": false,
  "max_text_chars": 400,
  "db_path": "data/seen.sqlite3",
  "log_level": "INFO"
}
```

字段说明：

| 字段 | 说明 |
| --- | --- |
| `ups[].mid` | UP 主数字 UID，就是空间地址 `space.bilibili.com/<mid>` 里的数字。可以配置多个。 |
| `ups[].name` | 可选。留空会自动获取昵称，填了就直接使用。 |
| `bilibili.cookie` | B 站登录 Cookie，至少包含 `SESSDATA`。 |
| `bilibili.pull_videos` | 是否监控投稿视频，默认 `true`。如果投稿接口持续被风控（`-352`/`412`）而动态接口正常，可以设为 `false`，只靠动态源（B 站投稿通常会同步成视频动态）。 |
| `bilibili.pull_dynamics` | 是否监控动态，默认 `true`；两项不能都为 `false`。 |
| `bilibili.max_items_per_up` | 每个 UP 每类来源（动态 / 投稿）每次最多检查多少条最新内容，默认 5。如果 UP 更新很频繁，可以调大。 |
| `bilibili.request_interval_seconds` | 两次 B 站请求之间的最小间隔，默认 1.5 秒。 |
| `dingtalk.secret` | 机器人加签密钥。机器人未启用加签时留空。 |
| `dingtalk.keyword` | 机器人使用自定义关键词时填写；使用加签时留空。 |
| `poll_interval_seconds` | 轮询间隔，默认 300 秒。最小 30 秒，建议 180 秒以上以降低风控风险。 |
| `push_on_first_run` | 默认 `false`：首次运行只记录当前内容为基线，不推送。设为 `true` 会立即推送当前抓到的内容。 |
| `max_text_chars` | 每条内容正文最多推送多少字符，默认 400，超出会截断。`0` 表示不限制。 |
| `db_path` | SQLite 状态文件路径，相对路径相对于 `config.json` 所在目录。 |
| `log_level` | 日志级别：`DEBUG` / `INFO` / `WARNING` / `ERROR`。 |

环境变量可以覆盖配置文件里的敏感项（优先级更高）：

```bash
BILI_COOKIE='SESSDATA=...; bili_jct=...'
DINGTALK_WEBHOOK='https://oapi.dingtalk.com/robot/send?access_token=...'
DINGTALK_SECRET='SEC...'
DINGTALK_KEYWORD=''
BILI_PUSH_DB='/var/lib/bilipush/seen.sqlite3'
BILI_PUSH_CONFIG='/opt/bilipush/config.json'
```

## 3. 先做验证

需要一台能访问 `api.bilibili.com` 和 `oapi.dingtalk.com` 的机器。程序会向 B 站发请求。

```bash
# 1) 只抓取并打印，不发钉钉、不写去重状态
python3 monitor.py --once --dry-run

# 2) 只测试钉钉机器人连通性，不访问 B 站
python3 monitor.py --test-push

# 3) 把“首轮基线”逻辑走一遍但先不推送（推荐首次部署时执行）
python3 monitor.py --once
```

`--once` 执行一轮就退出，适合排查；不带 `--once` 会按 `poll_interval_seconds` 循环运行。

无网络访问时（只验证解析/去重逻辑），运行离线测试：

```bash
python3 -m unittest discover -s tests -v
```

## 4. GitHub Actions 部署（推荐，免服务器）

工作流会在默认分支上大约每 5 分钟检查一次，并把去重状态 `state/seen.sqlite3` 提交回仓库。代码和 `config.actions.json` 在仓库里；Cookie、Webhook 等放在仓库的 Actions Secrets 中，不会出现在代码里。

### 4.1 仓库设置

1. 在 GitHub 新建一个 **Public** 仓库（例如 `bili-dingtalk`），或使用已经配置好的仓库。公开仓库才能免费支持约每 5 分钟一次的调度。
2. 把本项目文件推送到仓库；`config.json`、`data/`、`.login/` 等已被 `.gitignore` 排除，Actions 使用 `config.actions.json`。
3. 进入 **Settings → Actions → General → Workflow permissions**，选择 **Read and write permissions** 并保存（工作流需要提交去重状态）。
4. 进入 **Settings → Secrets and variables → Actions → New repository secret**，依次添加：
   - `BILI_COOKIE`：B 站 Cookie
   - `DINGTALK_WEBHOOK`：钉钉机器人 Webhook
   - `DINGTALK_SECRET`：加签密钥（使用自定义关键词时留空）
   - `DINGTALK_KEYWORD`：自定义关键词（使用加签时留空）
5. 修改 `config.actions.json` 里的 `ups` 来增删监控对象。
6. 打开 **Actions → Bilibili update to DingTalk → Run workflow** 手动触发一次。勾选 `dingtalk_test` 会先发一条钉钉测试消息，适合首次验证推送链路。

第一次运行只会建立基线，不补发历史内容；之后发现新内容才推送。工作流会自动提交 `state/seen.sqlite3`，不要手动删除它，除非想重新建立基线。

### 4.2 注意事项

- GitHub Actions 的 cron 最短是约 5 分钟，实际触发可能延迟几分钟。
- 运行器使用海外共享 IP，比自己的机器更容易触发 B 站风控，填写有效登录 Cookie 尤其重要。
- 公开仓库如果 60 天没有任何活动，GitHub 可能暂停定时工作流；手动触发一次或提交一次即可恢复。
- 公开仓库的去重状态文件会包含所监控内容的标题和链接，但不会包含 Cookie、Webhook 或私信内容。
- 首次启用前可以先在本机用 `--test-push` 验证钉钉机器人。

### 4.3 刷新 B 站 Cookie

Cookie 过期后，用扫码工具重新获取并写入本机 `config.json`：

```bash
pip install segno
python tools/bili_qr_login.py login --config config.json
```

按提示打开生成的 `.login/qr-login.png`，用 B站 App 扫码确认即可。脚本只会把 Cookie 写入文件，不会打印到终端。然后把新的 `bilibili.cookie` 更新到 Actions Secret `BILI_COOKIE`。

## 5. 部署到国内轻量云服务器（可选）

以腾讯云轻量应用服务器 / 阿里云轻量应用服务器（Ubuntu 22.04，1 核 1G 足够）为例。只需要服务器能出站访问 HTTPS，不需要开放额外的入站端口。

### 5.1 上传并放置文件

```bash
# 在你自己的电脑上执行（路径按实际改）
scp -r bili-dingtalk ubuntu@<服务器公网IP>:/tmp/
```

登录服务器后：

```bash
sudo mkdir -p /opt/bilipush
sudo cp -r /tmp/bili-dingtalk/. /opt/bilipush/
sudo chown -R "$USER":"$USER" /opt/bilipush
cd /opt/bilipush
mkdir -p data
cp config.example.json config.json
chmod 600 config.json
nano config.json
```

如果系统没有 Python 3，先安装：

```bash
sudo apt-get update
sudo apt-get install -y python3 ca-certificates
```

### 5.2 验证

```bash
cd /opt/bilipush
python3 monitor.py --once --dry-run
python3 monitor.py --test-push
```

确认钉钉能收到测试消息、B 站接口没有报错后，再安装服务。

> 建议一定填写登录 Cookie。未登录时 B 站动态接口可能偶尔返回空列表，投稿接口也可能直接返回 `-412`；登录态下这类问题会少很多。

### 5.3 安装 systemd 服务

```bash
cd /opt/bilipush
sudo cp deploy/bilipush.service /etc/systemd/system/bilipush.service
sudo systemctl daemon-reload
sudo systemctl enable --now bilipush
sudo systemctl status bilipush --no-pager
```

查看实时日志：

```bash
sudo journalctl -u bilipush -f
```

启动后每个来源的首次成功抓取会记录基线，不补发历史；之后按配置的轮询间隔检查，发现新内容就推送。

### 5.4 可选的凭据文件

不想把 Cookie / Webhook 写进 `config.json` 时，可以改用环境变量文件：

```bash
sudo nano /etc/bilipush.env
# 内容示例（用双引号包住带分号的 Cookie）：
# BILI_COOKIE="SESSDATA=...; bili_jct=...; buvid3=..."
# DINGTALK_WEBHOOK="https://oapi.dingtalk.com/robot/send?access_token=..."
# DINGTALK_SECRET="SEC..."
sudo chmod 600 /etc/bilipush.env
sudo systemctl restart bilipush
```

`deploy/bilipush.service` 已经引用了 `-` 开头的 `EnvironmentFile=-/etc/bilipush.env`，文件不存在也能正常启动。

## 6. 日常运维

GitHub Actions 的日志、手动触发和重新运行都在仓库的 **Actions** 页面；Cookie / Webhook 在 **Settings → Secrets and variables → Actions** 中更新。以下命令适用于云服务器常驻运行。

```bash
sudo systemctl restart bilipush     # 修改配置 / 更新 Cookie 后重启
sudo systemctl stop bilipush        # 停止
sudo systemctl start bilipush       # 启动
sudo journalctl -u bilipush -n 100  # 查看最近 100 行日志
```

- **更新 Cookie**：编辑 `/opt/bilipush/config.json` 的 `bilibili.cookie`（或 `/etc/bilipush.env`），然后 `sudo systemctl restart bilipush`。
- **重置去重状态**：停止服务后删除 `data/seen.sqlite3*`，再启动。下次启动会重新建立首轮基线；如果同时把 `push_on_first_run` 设为 `true`，会把当前抓到的最新内容全部推送一次。
- **新增 UP 主**：在 `ups` 里加一项后重启。新 UP 会单独建立基线，不会补发其历史内容。
- **重新打开某个来源**：某个来源被关闭一段时间后再打开，会按“该来源首次成功抓取”建立基线，不补发关闭期间的内容。
- **关闭投稿或动态**：修改 `bilibili.pull_videos` / `bilibili.pull_dynamics` 后重启。
- **调整轮询频率**：修改 `poll_interval_seconds`。不要设得太低，B 站对高频访问比较敏感。
- **修改推送条数/内容长度**：`max_items_per_up` 和 `max_text_chars`。

### 用 cron 代替常驻服务（可选）

如果不想用 systemd 常驻进程，也可以：

```bash
sudo systemctl disable --now bilipush
crontab -e
# 加入一行（每 5 分钟检查一次）：
# */5 * * * * /usr/bin/python3 /opt/bilipush/monitor.py --once --config /opt/bilipush/config.json >> /var/log/bilipush.log 2>&1
```

不过 systemd 常驻方式更便于看日志和自动重启，推荐前者。

## 7. 行为与排错

### 推送格式

每个 UP 主每轮检查最多发一条 Markdown 消息，内容形如：

```text
标题：xxx 更新了 2 条内容

### xxx 更新了 2 条内容

**视频｜视频标题**
发布时间：2026-01-01 12:00
简介：视频简介文字……
[查看原文](https://www.bilibili.com/video/BV...)

**动态**
发布时间：2026-01-01 12:05
动态正文文字……
[查看原文](https://t.bilibili.com/...)

**动态**
发布时间：2026-01-01 12:10
转发自 @原作者：原动态标题
转发理由 / 原动态正文……
原文链接：...
[查看原文](https://t.bilibili.com/...)
```

- 同一个视频在“投稿接口”和“动态接口”里都会出现，程序用 `video:<mid>:<bvid>` 作为去重键，不会重复推送。
- 动态和投稿两类来源各自最多取 `max_items_per_up` 条最新内容，所以一个 UP 单轮最多可能产生约两倍数量的新内容（重叠的视频会去重）。
- 钉钉机器人限流约 20 条/分钟，程序发送时自带约 3.2 秒的最小间隔；如果监控大量 UP 主，建议合并或分批安排。

### 常见错误

| 现象 | 原因与处理 |
| --- | --- |
| `code=-101` / “账号未登录” | Cookie 中的 `SESSDATA` 已失效，重新复制 Cookie 并重启。 |
| `code=-352`、`HTTP 412` 或“B站风控” | 风控校验失败。先确认 Cookie 有效，再调大 `poll_interval_seconds`（建议 ≥ 300 秒）、减少监控数量或缩短单次抓取量；等待一段时间再试。 |
| 钉钉返回 `errcode=310000` | 加签密钥不对，或机器人启用了关键词但消息没有包含关键词。检查 `secret` / `keyword`；使用加签时 `secret` 必须完整包含 `SEC` 前缀。 |
| 钉钉提示 IP 不在白名单 | 机器人安全设置里配置了 IP 白名单，把服务器公网 IP 加进去，或改用加签/关键词。 |
| 首次启动没有消息 | 默认 `push_on_first_run=false`，首轮只记录基线。等 UP 主发布新内容，或按第 6 节重置状态后把 `push_on_first_run` 设为 `true` 做一次验证。 |
| 动态接口偶尔返回空列表 | B 站对未登录请求可能返回空列表（`code=0` 但 `data.items=[]`）。请确认已填写有效登录 Cookie；持续为空时先按风控处理。 |
| 发出去的内容比预期少 | 超过 `max_text_chars` 的部分会被截断；无文字图片动态、直播推荐/广告动态会被跳过。 |
| 投稿接口持续 `-352`/`412`，动态正常 | 动态接口和投稿接口各自独立建立基线，所以动态仍会正常推送。如果投稿接口一直无法访问，可把 `bilibili.pull_videos` 设为 `false`；已配置的登录 Cookie 在多数情况下能让投稿接口通过。 |

### 安全提醒

- `config.json` / `/etc/bilipush.env` 含 B 站 Cookie 和钉钉 Webhook，权限设为 `600`，不要提交到公开仓库。
- 如果怀疑泄露，立即在钉钉群重新生成机器人 Webhook，并在 B 站退出登录使旧 Cookie 失效。
- 本程序不会上传或存储 Cookie/Webhook 以外的内容；抓取结果只写入你指定的钉钉机器人和本地 SQLite。

## 参考

- B 站 API 文档：<https://github.com/SocialSisterYi/bilibili-API-collect>
- 钉钉自定义机器人开发文档：<https://open.dingtalk.com/document/robots/custom-robot-access>
