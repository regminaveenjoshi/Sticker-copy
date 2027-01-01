"""Sticker pack copy bot.

Run:  BOT_TOKEN=123:abc python bot.py
"""
import json
import os
import re
import secrets
import threading
import time

import requests

TOKEN = os.environ.get("BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}/"

LINK_RE = re.compile(r"(?:t\.me|telegram\.me)/(?:addstickers|addemoji)/([A-Za-z0-9_]+)")

pending = {}   # user_id -> source pack / sticker waiting for a name
busy = set()   # user_ids whose copy is running
BOT_USERNAME = ""


class ApiError(Exception):
    pass


def api(method, files=None, **params):
    for _ in range(5):
        try:
            body = {"data": params, "files": files} if files else {"json": params}
            res = requests.post(API + method, timeout=70, **body).json()
        except (requests.RequestException, ValueError):
            # Do not include the original error: it contains the bot token.
            raise ApiError("network error") from None
        if res.get("ok"):
            return res["result"]
        wait = res.get("parameters", {}).get("retry_after")
        if not wait:
            raise ApiError(res.get("description", "unknown error"))
        time.sleep(wait + 1)
    raise ApiError("Telegram rate limit, please try again later")


def send(chat_id, text):
    return api("sendMessage", chat_id=chat_id, text=text)


def input_sticker(st):
    fmt = "video" if st.get("is_video") else "animated" if st.get("is_animated") else "static"
    item = {
        "sticker": st["file_id"],
        "format": fmt,
        "emoji_list": [st.get("emoji") or "\u2b50"],
    }
    if st.get("mask_position"):
        item["mask_position"] = st["mask_position"]
    return item


def reupload(user_id, item):
    """Download a sticker and upload it again as a new file."""
    path = api("getFile", file_id=item["sticker"])["file_path"]
    try:
        r = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=70)
        r.raise_for_status()
    except requests.RequestException:
        raise ApiError("file download failed") from None
    up = api("uploadStickerFile", user_id=user_id, sticker_format=item["format"],
             files={"sticker": (path.split("/")[-1], r.content)})
    return dict(item, sticker=up["file_id"])


def put_sticker(method, user_id, st, **params):
    """Create a set or add to it; retry with a fresh upload if the file is refused."""
    item = input_sticker(st)
    for attempt in range(2):
        value = {"stickers": [item]} if method == "createNewStickerSet" else {"sticker": item}
        try:
            return api(method, user_id=user_id, **params, **value)
        except ApiError as e:
            if attempt or not ("file" in str(e).lower() or "STICKER" in str(e)):
                raise
            item = reupload(user_id, item)


def copy_pack(chat_id, user_id, source, title):
    try:
        stickers = source["stickers"]
        kind = source["sticker_type"]
        name = f"p{secrets.token_hex(5)}_by_{BOT_USERNAME}"
        total = len(stickers)
        status = send(chat_id, f"Copying: 0/{total}")

        # Create with the first sticker that Telegram accepts.
        start, error = None, "no stickers found"
        for i, st in enumerate(stickers):
            params = dict(name=name, title=title, sticker_type=kind)
            if source.get("needs_repainting"):
                params["needs_repainting"] = True
            try:
                put_sticker("createNewStickerSet", user_id, st, **params)
                start = i + 1
                break
            except ApiError as e:
                error = str(e)
                # Only a bad file is worth retrying with the next sticker.
                if "file" not in error.lower() and "STICKER" not in error:
                    break
        if start is None:
            send(chat_id, f"Could not create the pack: {error}")
            return

        done, failed = 1, start - 1
        for st in stickers[start:]:
            try:
                put_sticker("addStickerToSet", user_id, st, name=name)
                done += 1
            except ApiError:
                failed += 1
            if (done + failed) % 10 == 0:
                try:
                    api("editMessageText", chat_id=chat_id,
                        message_id=status["message_id"],
                        text=f"Copying: {done + failed}/{total}")
                except ApiError:
                    pass

        path = "addemoji" if kind == "custom_emoji" else "addstickers"
        text = f"Done: {done}/{total} copied."
        if failed:
            text += f" {failed} failed."
        send(chat_id, f"{text}\nhttps://t.me/{path}/{name}")
    except ApiError as e:
        print("copy failed:", e)
    finally:
        busy.discard(user_id)


def load_set(set_name):
    s = api("getStickerSet", name=set_name)
    return {
        "title": s["title"],
        "sticker_type": s.get("sticker_type", "regular"),
        "stickers": s["stickers"],
        "needs_repainting": any(x.get("needs_repainting") for x in s["stickers"]),
    }


def handle(msg):
    if msg["chat"]["type"] != "private":
        return
    chat_id, user_id = msg["chat"]["id"], msg["from"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        send(chat_id, "Send me a sticker, premium emoji or pack link "
                      "and I will copy it.\n/cancel - to stop")
        return
    if text == "/cancel":
        pending.pop(user_id, None)
        send(chat_id, "Cancelled.")
        return
    if user_id in busy:
        send(chat_id, "Your previous pack is still copying, please wait.")
        return

    sticker = msg.get("sticker")
    link = LINK_RE.search(text)
    # Premium custom emoji sent as text
    emoji_ids = [e["custom_emoji_id"] for e in msg.get("entities", [])
                 if e["type"] == "custom_emoji"]
    try:
        mix = []
        if not sticker and emoji_ids:
            found = api("getCustomEmojiStickers",
                        custom_emoji_ids=list(dict.fromkeys(emoji_ids))[:200])
            if len({x.get("set_name") for x in found}) > 1:
                mix = found          # different packs: copy only the sent emojis
            elif found:
                sticker = found[0]   # one pack: copy the whole pack

        if mix:
            source = {"title": None, "sticker_type": "custom_emoji", "stickers": mix,
                      "needs_repainting": all(x.get("needs_repainting") for x in mix)}
        elif sticker and sticker.get("set_name"):
            source = load_set(sticker["set_name"])
        elif sticker:
            source = {"title": None, "sticker_type": sticker.get("type", "regular"),
                      "stickers": [sticker]}
        elif link:
            source = load_set(link.group(1))
        elif user_id in pending and text and not text.startswith("/"):
            if len(text) > 64:
                send(chat_id, "The name must be 64 characters or less.")
                return
            busy.add(user_id)
            threading.Thread(target=copy_pack, daemon=True,
                             args=(chat_id, user_id, pending.pop(user_id), text)).start()
            return
        else:
            send(chat_id, "Send a sticker or a pack link.")
            return
    except ApiError as e:
        send(chat_id, f"Could not load the pack: {e}")
        return

    pending[user_id] = source
    old = f"Pack: {source['title']}\n" if source["title"] else ""
    send(chat_id, f"{old}Stickers: {len(source['stickers'])}\n\n"
                  "What should I name the new pack?")


def main():
    global BOT_USERNAME
    if not TOKEN:
        raise SystemExit("Set BOT_TOKEN")
    BOT_USERNAME = api("getMe")["username"]
    print("Bot running:", BOT_USERNAME)
    offset = 0
    while True:
        try:
            updates = api("getUpdates", offset=offset, timeout=50,
                          allowed_updates=["message"])
        except ApiError as e:
            print("polling:", e)
            time.sleep(3)
            continue
        for up in updates:
            offset = up["update_id"] + 1
            try:
                if "message" in up:
                    handle(up["message"])
            except Exception as e:
                print("error:", type(e).__name__, e)


if __name__ == "__main__":
    main()
