# Twitter RSS -> QQ Bot

独立的 QQ 官方 Bot API 群机器人。群内需要 @机器人 后发送指令：

- `/help`：查看所有可用指令（也支持 `/帮助`、`/指令`）
- `/订阅 <用户名或 Twitter/X URL>`：将该账号绑定到当前群
- `/取消订阅 <用户名或 URL>`：解除当前群绑定
- `/订阅列表`：查看当前群订阅

## 部署

```bash
mkdir -p /home/ubuntu/tweet_bot
cp tweet_bot.py requirements.txt subscriptions.example.json /home/ubuntu/tweet_bot/
mv /home/ubuntu/tweet_bot/subscriptions.example.json /home/ubuntu/tweet_bot/subscriptions.json
python3 -m venv /home/ubuntu/tweet_bot/.venv
/home/ubuntu/tweet_bot/.venv/bin/pip install -r /home/ubuntu/tweet_bot/requirements.txt
cp .env.example /home/ubuntu/tweet_bot/.env
# 编辑 .env，填入 DEEPSEEK_API_KEY
cp tweet-bot.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now tweet-bot
```

需要在 `.env` 中配置 QQ 官方 Bot 的 `QQ_APP_ID` 和 `QQ_CLIENT_SECRET`。程序通过 `https://bots.qq.com/app/getAppAccessToken` 获取令牌，连接 `wss://api.sgroup.qq.com/websocket`，并使用官方群消息接口发送文本。

媒体采用本地中转：从 RSS 中取得 URL 后下载到 `MEDIA_DIR`，调用 `/v2/groups/{group_openid}/files` 上传（`file_type=1` 图片、`file_type=2` 视频），再用返回的 `file_info` 调用发消息接口。默认单个媒体限制 20 MiB，可通过 `MEDIA_MAX_BYTES` 调整。缓存目录按账号和推文 ID 分层保存。

默认轮询间隔为 5 分钟。首次轮询只记录最新推文，不发送历史内容；设置 `SEND_EXISTING=true` 可改变此行为。服务使用 `/home/ubuntu/tweet_bot/last_sent` 保存每个账号的最新 ID。
