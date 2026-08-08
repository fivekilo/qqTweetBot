# Twitter RSS -> QQ Bot

独立的 NapCat/OneBot 11 QQ 群机器人。群内指令：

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

NapCat 需要开启 OneBot 11 正向 WebSocket（端口 3001），并允许 HTTP API。图片和视频使用 RSS 中的公开 URL 作为 OneBot `image`/`video` 消息段发送；如 NapCat 配置禁止远程媒体，请改为本地下载后使用 `file://` URL。

默认轮询间隔为 5 分钟。首次轮询只记录最新推文，不发送历史内容；设置 `SEND_EXISTING=true` 可改变此行为。服务使用 `/home/ubuntu/tweet_bot/last_sent` 保存每个账号的最新 ID。
