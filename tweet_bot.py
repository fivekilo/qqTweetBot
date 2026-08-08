#!/usr/bin/env python3
"""RSSHub -> DeepSeek translated Twitter relay for the official QQ Bot API."""

from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import uuid
import xml.etree.ElementTree as ET

import aiohttp
import websockets


ROOT = Path(os.getenv("TWEET_BOT_HOME", "/home/ubuntu/tweet_bot"))
SUBSCRIPTIONS = Path(os.getenv("SUBSCRIPTIONS_FILE", str(ROOT / "subscriptions.json")))
STATE_DIR = Path(os.getenv("STATE_DIR", str(ROOT / "last_sent")))
MEDIA_DIR = Path(os.getenv("MEDIA_DIR", "/tmp/tweet_bot/img"))
MEDIA_MAX_BYTES = int(os.getenv("MEDIA_MAX_BYTES", str(20 * 1024 * 1024)))
RSSHUB_BASE = os.getenv("RSSHUB_BASE", "http://localhost:1200").rstrip("/")
QQ_API_BASE = os.getenv("QQ_API_BASE", "https://api.sgroup.qq.com").rstrip("/")
QQ_APP_ID = os.getenv("QQ_APP_ID", "")
QQ_CLIENT_SECRET = os.getenv("QQ_CLIENT_SECRET", "")
QQ_GATEWAY = os.getenv("QQ_GATEWAY", "wss://api.sgroup.qq.com/websocket")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL_SECONDS", "300"))
SEND_EXISTING = os.getenv("SEND_EXISTING", "false").lower() == "true"
DEEPSEEK_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_URL = os.getenv("DEEPSEEK_URL", "https://api.deepseek.com/v1/chat/completions")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("tweet-bot")


@dataclass
class Tweet:
    tweet_id: str
    handle: str
    author: str
    title: str
    text: str
    link: str
    pub_date: str
    images: list[str]
    videos: list[str]


def load_subscriptions() -> dict[str, dict[str, Any]]:
    try:
        return json.loads(SUBSCRIPTIONS.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_subscriptions(data: dict[str, dict[str, Any]]) -> None:
    SUBSCRIPTIONS.parent.mkdir(parents=True, exist_ok=True)
    tmp = SUBSCRIPTIONS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SUBSCRIPTIONS)


def parse_handle(value: str) -> str | None:
    value = value.strip()
    if re.fullmatch(r"[A-Za-z0-9_]{1,30}", value):
        return value
    parsed = urlparse(value if "://" in value else "https://" + value)
    parts = [p for p in parsed.path.split("/") if p]
    if parts and parts[0].lower() in {"twitter", "x"} and len(parts) > 1:
        parts = parts[1:]
    return parts[0].lstrip("@").split("?")[0] if parts else None


def extract_html(node: ET.Element | None) -> tuple[str, list[str], list[str]]:
    raw = node.text or "" if node is not None else ""
    raw = html.unescape(raw)
    images = re.findall(r"<img[^>]+src=[\"']([^\"']+)", raw, re.I)
    videos = re.findall(r"<(?:video|source)[^>]+(?:src|href)=[\"']([^\"']+)", raw, re.I)
    raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
    text = re.sub(r"<[^>]+>", "", raw).strip()
    return html.unescape(text), images, videos


def parse_feed(xml: str, handle: str) -> list[Tweet]:
    root = ET.fromstring(xml)
    result: list[Tweet] = []
    for item in root.findall(".//item"):
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        match = re.search(r"/status/(\d+)", link)
        if not match:
            continue
        title = (item.findtext("title") or "").strip()
        if title.upper().startswith("RT"):
            continue
        text, images, videos = extract_html(item.find("description"))
        result.append(Tweet(match.group(1), handle, (item.findtext("author") or handle).strip(), title, text, link, (item.findtext("pubDate") or "").strip(), images, videos))
    return result


async def translate(text: str, session: aiohttp.ClientSession) -> str:
    if not text or not DEEPSEEK_KEY:
        return text
    payload = {"model": "deepseek-chat", "messages": [
        {"role": "system", "content": "你是一个日译中翻译助手。把日语推文翻译成自然中文，保留所有#话题标签、emoji、人名、URL。只输出翻译后的中文。"},
        {"role": "user", "content": text}], "temperature": 0.3}
    try:
        async with session.post(DEEPSEEK_URL, json=payload, headers={"Authorization": f"Bearer {DEEPSEEK_KEY}"}, timeout=60) as response:
            response.raise_for_status()
            data = await response.json()
            return data["choices"][0]["message"]["content"].strip()
    except Exception:
        log.exception("translation failed")
        return text


class QQToken:
    def __init__(self) -> None:
        self.value = ""
        self.expires_at = 0.0

    async def get(self, session: aiohttp.ClientSession) -> str:
        if self.value and time.time() < self.expires_at - 60:
            return self.value
        async with session.post("https://bots.qq.com/app/getAppAccessToken", json={"appId": QQ_APP_ID, "clientSecret": QQ_CLIENT_SECRET}, timeout=30) as response:
            response.raise_for_status()
            data = await response.json()
        self.value = data["access_token"]
        self.expires_at = time.time() + int(data.get("expires_in", 7200))
        return self.value


TOKEN = QQToken()


def _next_msg_seq() -> int:
    return (int(time.time()) % 100000000 ^ int(uuid.uuid4().hex[:4], 16)) % 65536


async def send_message(group_id: str, text: str, session: aiohttp.ClientSession, msg_id: str | None = None, msg_type: int = 0, file_info: str | None = None) -> None:
    token = await TOKEN.get(session)
    msg_seq = _next_msg_seq()
    if msg_type:
        payload: dict[str, Any] = {"msg_type": msg_type, "media": {"file_info": file_info}, "msg_seq": msg_seq}
    else:
        payload = {"content": text, "msg_type": 0, "msg_seq": msg_seq}
    if msg_id:
        payload["msg_id"] = msg_id
    async with session.post(f"{QQ_API_BASE}/v2/groups/{group_id}/messages", json=payload, headers={"Authorization": f"QQBot {token}", "X-Union-Appid": QQ_APP_ID}, timeout=30) as response:
        response.raise_for_status()


async def download_media(url: str, handle: str, tweet_id: str, index: int, session: aiohttp.ClientSession) -> Path:
    suffix = Path(urlparse(url).path).suffix or ".bin"
    path = MEDIA_DIR / handle / tweet_id / f"{index}{suffix}"
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    async with session.get(url, timeout=60) as response:
        response.raise_for_status()
        content_length = int(response.headers.get("Content-Length", "0") or 0)
        if content_length and content_length > MEDIA_MAX_BYTES:
            raise ValueError(f"media too large: {content_length} bytes")
        data = await response.read()
    if len(data) > MEDIA_MAX_BYTES:
        raise ValueError(f"media too large: {len(data)} bytes")
    path.write_bytes(data)
    return path


async def upload_media(group_id: str, path: Path, file_type: int, session: aiohttp.ClientSession) -> str:
    token = await TOKEN.get(session)
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    payload = {"file_type": file_type, "file_data": encoded, "srv_send_msg": False}
    async with session.post(f"{QQ_API_BASE}/v2/groups/{group_id}/files", json=payload, headers={"Authorization": f"QQBot {token}", "X-Union-Appid": QQ_APP_ID}, timeout=90) as response:
        response.raise_for_status()
        data = await response.json()
    return data["file_info"]


async def poll_once(session: aiohttp.ClientSession) -> None:
    subscriptions = load_subscriptions()
    for handle, config in subscriptions.items():
        try:
            async with session.get(config.get("url") or f"{RSSHUB_BASE}/twitter/user/{handle}", timeout=45) as response:
                response.raise_for_status()
                tweets = parse_feed(await response.text(), handle)
            if not tweets:
                continue
            tweets.reverse()
            state_file = STATE_DIR / f"{handle}.txt"
            last_id = state_file.read_text(encoding="utf-8").strip() if state_file.exists() else ""
            new = [t for t in tweets if not last_id or int(t.tweet_id) > int(last_id)]
            if not last_id and not SEND_EXISTING:
                new = []
                state_file.parent.mkdir(parents=True, exist_ok=True)
                state_file.write_text(tweets[-1].tweet_id, encoding="utf-8")
            for tweet in new:
                translated = await translate(tweet.text, session)
                message = f"📌 {tweet.author} 新推文\n\n【原文】\n{tweet.text}\n\n【中文翻译】\n{translated}\n\n{tweet.link}"
                for group_id in config.get("groups", []):
                    await send_message(str(group_id), message, session)
                    media_index = 0
                    for url in tweet.images:
                        media_index += 1
                        path = await download_media(url, handle, tweet.tweet_id, media_index, session)
                        file_info = await upload_media(str(group_id), path, 1, session)
                        await send_message(str(group_id), "", session, msg_type=7, file_info=file_info)
                    for url in tweet.videos:
                        media_index += 1
                        path = await download_media(url, handle, tweet.tweet_id, media_index, session)
                        file_info = await upload_media(str(group_id), path, 2, session)
                        await send_message(str(group_id), "", session, msg_type=7, file_info=file_info)
                state_file.parent.mkdir(parents=True, exist_ok=True)
                state_file.write_text(tweet.tweet_id, encoding="utf-8")
        except Exception:
            log.exception("poll failed for %s", handle)


async def command_reply(group_id: str, text: str, session: aiohttp.ClientSession, msg_id: str | None = None) -> None:
    parts = text.strip().split(maxsplit=1)
    command = parts[0] if parts else ""
    subscriptions = load_subscriptions()
    if command in {"/help", "/帮助", "/指令"}:
        reply = "可用指令：\n/订阅 <用户名或Twitter/X URL>\n/取消订阅 <用户名或Twitter/X URL>\n/订阅列表\n/help"
    elif command in {"/订阅", "/subscribe"} and len(parts) == 2:
        handle = parse_handle(parts[1])
        if not handle:
            reply = "格式：/订阅 <Twitter用户名或URL>"
        else:
            entry = subscriptions.setdefault(handle, {"url": f"{RSSHUB_BASE}/twitter/user/{handle}", "groups": []})
            if group_id not in entry["groups"]:
                entry["groups"].append(group_id)
            save_subscriptions(subscriptions)
            reply = f"已订阅 @{handle}"
    elif command in {"/取消订阅", "/unsubscribe"} and len(parts) == 2:
        handle = parse_handle(parts[1]) or parts[1].lstrip("@")
        if handle in subscriptions and group_id in subscriptions[handle].get("groups", []):
            subscriptions[handle]["groups"].remove(group_id)
            if not subscriptions[handle]["groups"]:
                del subscriptions[handle]
            save_subscriptions(subscriptions)
            reply = f"已取消 @{handle}"
        else:
            reply = "本群没有这个订阅"
    elif command in {"/订阅列表", "/subscriptions"}:
        rows = [f"@{h}" for h, c in subscriptions.items() if group_id in c.get("groups", [])]
        reply = "本群订阅：\n" + ("\n".join(rows) if rows else "暂无")
    else:
        return
    await send_message(group_id, reply, session, msg_id)


async def websocket_loop(session: aiohttp.ClientSession) -> None:
    while True:
        heartbeat_task: asyncio.Task[None] | None = None
        try:
            token = await TOKEN.get(session)
            async with websockets.connect(QQ_GATEWAY, ping_interval=None) as ws:
                async for event in ws:
                    if isinstance(event, bytes):
                        event = event.decode()
                    data = json.loads(event)
                    op = data.get("op")
                    if op == 10:
                        await ws.send(json.dumps({"op": 2, "d": {"token": f"QQBot {token}", "intents": 1 << 25, "shard": [0, 1], "properties": {"$os": "linux", "$browser": "qq-tweet-bot", "$device": "qq-tweet-bot"}}}))
                        heartbeat = data["d"].get("heartbeat_interval", 45000) / 1000
                        async def beat() -> None:
                            while True:
                                await asyncio.sleep(heartbeat)
                                await ws.send(json.dumps({"op": 1, "d": None}))
                        heartbeat_task = asyncio.create_task(beat())
                    elif op == 0 and data.get("t") == "GROUP_AT_MESSAGE_CREATE":
                        payload = data.get("d", {})
                        text = re.sub(r"^<@!?\d+>\s*", "", (payload.get("content") or "").strip())
                        await command_reply(str(payload["group_openid"]), text, session, payload.get("id"))
                    elif op == 7:
                        break
        except Exception:
            log.exception("NapCat WebSocket disconnected; retrying")
            await asyncio.sleep(5)
        finally:
            if heartbeat_task:
                heartbeat_task.cancel()


async def main() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        ws_task = asyncio.create_task(websocket_loop(session))
        try:
            while True:
                await poll_once(session)
                await asyncio.sleep(POLL_INTERVAL)
        finally:
            ws_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
