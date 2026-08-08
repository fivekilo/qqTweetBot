#!/usr/bin/env python3
"""RSSHub -> DeepSeek translated Twitter relay for NapCat/OneBot 11."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import aiohttp
import websockets


ROOT = Path(os.getenv("TWEET_BOT_HOME", "/home/ubuntu/tweet_bot"))
SUBSCRIPTIONS = Path(os.getenv("SUBSCRIPTIONS_FILE", str(ROOT / "subscriptions.json")))
STATE_DIR = Path(os.getenv("STATE_DIR", str(ROOT / "last_sent")))
RSSHUB_BASE = os.getenv("RSSHUB_BASE", "http://localhost:1200").rstrip("/")
NAPCAT_HTTP = os.getenv("NAPCAT_HTTP", "http://localhost:3001").rstrip("/")
NAPCAT_WS = os.getenv("NAPCAT_WS", "ws://localhost:3001")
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


async def send_message(group_id: int, message: list[dict[str, Any]], session: aiohttp.ClientSession) -> None:
    async with session.post(f"{NAPCAT_HTTP}/send_group_msg", json={"group_id": group_id, "message": message}, timeout=30) as response:
        response.raise_for_status()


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
                message: list[dict[str, Any]] = [{"type": "text", "data": {"text": f"📌 {tweet.author} 新推文\n\n【原文】\n{tweet.text}\n\n【中文翻译】\n{translated}\n\n{tweet.link}"}}]
                for url in tweet.images:
                    message.append({"type": "image", "data": {"file": url}})
                for url in tweet.videos:
                    message.append({"type": "video", "data": {"file": url}})
                for group_id in config.get("groups", []):
                    await send_message(int(group_id), message, session)
                state_file.parent.mkdir(parents=True, exist_ok=True)
                state_file.write_text(tweet.tweet_id, encoding="utf-8")
        except Exception:
            log.exception("poll failed for %s", handle)


async def command_reply(group_id: int, text: str, session: aiohttp.ClientSession) -> None:
    parts = text.strip().split(maxsplit=1)
    command = parts[0] if parts else ""
    subscriptions = load_subscriptions()
    if command in {"/订阅", "/subscribe"} and len(parts) == 2:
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
    await send_message(group_id, [{"type": "text", "data": {"text": reply}}], session)


async def websocket_loop(session: aiohttp.ClientSession) -> None:
    while True:
        try:
            async with websockets.connect(NAPCAT_WS, ping_interval=20, ping_timeout=20) as ws:
                async for event in ws:
                    if isinstance(event, bytes):
                        event = event.decode()
                    data = json.loads(event)
                    if data.get("post_type") == "message" and data.get("message_type") == "group":
                        text = data.get("raw_message") or data.get("message", "")
                        await command_reply(int(data["group_id"]), text, session)
        except Exception:
            log.exception("NapCat WebSocket disconnected; retrying")
            await asyncio.sleep(5)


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
