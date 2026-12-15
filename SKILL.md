---
name: roombook-booking
description: 在 Ubuntu 云服务器上部署并配置“每天 09:00 自动抢会议室（飞书日历）”的服务。当用户要求安装、部署、配置自动抢会议室、会议室预约脚本或定时抢会议室任务时使用。
---

# 自动抢会议室部署 Skill

本目录包含在 Ubuntu 云服务器上部署“每天 09:00:00 自动用飞书账号预约 7 天后会议室”所需的全部文件：

- `book.py`：主程序
- `config.json`：配置文件（`rooms` 默认为空，必须填写）
- `requirements.txt`：Python 依赖
- `.gitignore`：忽略运行产物

## 开始前向用户确认的前置信息

1. 一台 Ubuntu 云服务器（20.04 / 22.04 / 24.04 均可），以及 SSH 登录方式（用户 `ubuntu` 或其他有 sudo 权限的账号）。
2. 用户自己的飞书企业自建应用的 **App ID** 和 **App Secret**（需要已开通以下权限并发布版本）：
   `calendar:calendar.event:create`、`calendar:calendar.event:read`、`calendar:calendar.event:update`、`calendar:calendar.event:delete`、`calendar:calendar.event:reply`、`calendar:calendar.free_busy:read`、`offline_access`
3. 要预约的会议室：名称、`omm_` 开头的会议室 ID、优先级（priority 越小越优先）。可同时确认要抢的时段（默认 10-11、11-12、14-15、15-16、16-17、17-18）。
4. 是否需要抢完通知（默认关闭；开启需要飞书机器人应用和用户 `ou_` 开头的 user_id）。

## 部署步骤

### 1. 部署文件

把本目录中的 `book.py`、`config.json`、`requirements.txt` 上传或复制到服务器的 `~/roombook` 目录：

```bash
mkdir -p ~/roombook
cd ~/roombook
```

### 2. 服务器时区与时间同步

```bash
sudo timedatectl set-timezone Asia/Shanghai
sudo timedatectl set-ntp true
timedatectl status
```

需要看到 `System clock synchronized: yes`。

### 3. 安装依赖

```bash
sudo apt update
sudo apt install -y python3 python3-pip nodejs npm
python3 --version
node --version
pip3 install -r requirements.txt
sudo npm install -g @larksuite/cli
lark-cli --version
```

要求 Python 3.10+、Node.js ≥ 16。若 Node 低于 16，先升级 NodeSource 或 nvm。

### 4. 配置飞书应用并授权

App Secret 只通过 stdin 传给 lark-cli，**不要写入任何文件、不要提交到仓库、不要在回复中回显**：

```bash
read -rsp "App Secret: " APP_SECRET; echo
printf '%s' "$APP_SECRET" | lark-cli config init --app-id "<AppID>" --app-secret-stdin --brand feishu
unset APP_SECRET
```

然后执行登录授权（需要用户在浏览器或手机飞书完成确认；把验证链接或二维码交给用户）：

```bash
lark-cli auth login --scope "calendar:calendar.event:create,calendar:calendar.event:read,calendar:calendar.event:update,calendar:calendar.event:delete,calendar:calendar.event:reply,calendar:calendar.free_busy:read,offline_access"
```

检查授权状态：

```bash
lark-cli auth status --json
```

确认 user 身份 available。

### 5. 编辑 config.json

- 在 `rooms` 中填入用户提供的会议室，例如：
  ```json
  "rooms": [
    {"name": "会议室A", "id": "omm_xxxxxxxxxxxxxxxx", "priority": 1, "enabled": true}
  ]
  ```
- `send_time` 保持 `"09:00:00"`。
- `slots` 按用户需求调整，默认 6 个时段。
- `notify` 默认关闭；仅在用户明确要求且有机器人配置时开启。

### 6. 测试（不写日历）

```bash
cd ~/roombook
python3 book.py --dry-run --ignore-workday --date 2026-12-22
```

正常应输出“会议室数量 × 6”条 `lark-cli calendar +create ...` 命令后退出。若提示 `rooms 为空`，说明还没填会议室。

**未经用户明确确认，不要运行 `python3 book.py --now`**（会真实创建日历日程）。

### 7. 配置每天 08:58 自动运行（systemd timer）

```bash
mkdir -p ~/roombook/logs

sudo tee /etc/systemd/system/roombook.service > /dev/null <<EOF
[Unit]
Description=Room booking
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$USER
WorkingDirectory=$HOME/roombook
Environment=PATH=/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 $HOME/roombook/book.py
StandardOutput=append:$HOME/roombook/logs/systemd.log
StandardError=append:$HOME/roombook/logs/systemd.log

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/roombook.timer > /dev/null <<'EOF'
[Unit]
Description=Trigger room booking at 08:58 daily

[Timer]
OnCalendar=*-*-* 08:58:00 Asia/Shanghai
AccuracySec=1s
Persistent=false
Unit=roombook.service

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now roombook.timer
systemctl list-timers roombook.timer --no-pager
```

### 8. 完成后向用户汇报

- 下一次触发时间（`systemctl list-timers roombook.timer` 的 NEXT）
- 日志位置：`~/roombook/logs/YYYY-MM-DD.log` 与 `~/roombook/logs/systemd.log`
- 授权过期时重新执行第 4 步的 `lark-cli auth login --scope "..."`

## 常见问题

- 提示 `rooms 为空`：编辑 `~/roombook/config.json` 填写 `rooms`。
- `ZoneInfoNotFoundError`：执行 `pip3 install -r requirements.txt`。
- `lark-cli` 找不到：把 `which lark-cli` 的完整路径填到 `config.json` 的 `lark_cli`。
- 早上没自动运行：检查 `systemctl status roombook.timer`、`journalctl -u roombook.service -n 50` 和 `~/roombook/logs/`。
- 时间不准或没抢到：执行 `timedatectl status` 确认 `System clock synchronized: yes`。
- 日志出现 `rate_limit`：飞书接口限流，程序会自动重试。

## 安全与约束

- 不要在仓库、配置文件或日志中写入 App Secret、`~/.lark-cli` 内容或任何个人凭证。
- 不要把 `~/.lark-cli`、`logs/`、`state.json`、`__pycache__/` 提交到 git。
- 修改配置前先读当前 `config.json`，保留未涉及的字段。
