"""Sticker pack copy bot.

Run:  BOT_TOKEN=123:abc python bot.py
"""
import html
import io
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import zipfile

import requests

TOKEN = os.environ.get("BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}/"

LINK_RE = re.compile(r"(?:t\.me|telegram\.me)/(?:addstickers|addemoji)/([A-Za-z0-9_]+)")

pending = {}   # (chat_id, user_id) -> source pack / sticker waiting for a name
busy = set()   # user_ids whose copy is running
BOT_USERNAME = ""
ANONYMOUS_ADMIN = 1087968824

WELCOME = """<b>STICKER COPY BOT</b>

Hey {name}, welcome.
<blockquote>Copy any sticker pack or premium emoji pack and give it your own name.</blockquote>
<b>In private chat</b>
Send a sticker, premium emoji or pack link, then send the new name.

<b>Make a pack from a ZIP</b>
Send a ZIP of <code>.tgs</code>, <code>.webm</code>, <code>.webp</code> or <code>.png</code> stickers, then send the pack name.
Or put the name in the ZIP's caption.

<b>Make your own sticker</b>
Send a photo, GIF or video (up to 20 MB). Videos are cut to 3 seconds.
Add caption <code>black</code> or <code>white</code> to remove that background.

<b>In groups</b>
Reply to media with <code>/sticker</code>
Reply with <code>/nobg</code> to remove a black or white background
Send a ZIP, then reply to the bot with the pack name
Or use <code>/pack My Pack</code> as its caption or as a reply to it
Reply to a sticker with <code>/clone</code>
or do it in one step: <code>/clone My Pack</code>

<code>/cancel</code> - stop"""


class ApiError(Exception):
    pass


def api(method, files=None, **params):
    for _ in range(5):
        try:
            if files:   # multipart: nested values must be JSON strings
                data = {k: json.dumps(v) if isinstance(v, dict) else v
                        for k, v in params.items()}
                body = {"data": data, "files": files}
            else:
                body = {"json": params}
            res = requests.post(API + method, timeout=70, **body).json()
        except (requests.RequestException, ValueError):
            # Do not include the original error: it contains the bot token.
            raise ApiError("network error") from None
        if res.get("ok"):
            return res["result"]
        wait = res.get("parameters", {}).get("retry_after")
        if not wait:
            raise ApiError(res.get("description", "unknown error"))
        print(f"{method}: rate limited, waiting {wait}s", flush=True)
        time.sleep(wait + 1)
    raise ApiError("Telegram rate limit, please try again later")


def send(chat_id, text, reply_to=None, **extra):
    if reply_to:
        extra["reply_parameters"] = {"message_id": reply_to,
                                     "allow_sending_without_reply": True}
    return api("sendMessage", chat_id=chat_id, text=text, **extra)


def input_sticker(st):
    fmt = "video" if st.get("is_video") else "animated" if st.get("is_animated") else "static"
    item = {
        "sticker": st.get("file_id", ""),   # filled in later for ZIP files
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
    if "upload" in st:   # a file from a ZIP, not on Telegram yet
        up = api("uploadStickerFile", user_id=user_id, sticker_format=item["format"],
                 files={"sticker": st["upload"]})
        item["sticker"] = up["file_id"]
    for attempt in range(2):
        value = {"stickers": [item]} if method == "createNewStickerSet" else {"sticker": item}
        try:
            return api(method, user_id=user_id, **params, **value)
        except ApiError as e:
            if attempt or not ("file" in str(e).lower() or "STICKER" in str(e)):
                raise
            item = reupload(user_id, item)


def set_size(name):
    try:
        return len(api("getStickerSet", name=name)["stickers"])
    except ApiError:
        return 0


def copy_pack(chat_id, user_id, source, title, reply_to=None):
    try:
        stickers = source["stickers"]
        kind = source["sticker_type"]
        name = f"p{secrets.token_hex(5)}_by_{BOT_USERNAME}"
        total = len(stickers)
        status = send(chat_id, f"Copying: 0/{total}", reply_to)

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
            hint = ""
            if "PEER_ID_INVALID" in error or "user not found" in error.lower():
                hint = f"\nOpen @{BOT_USERNAME} in private, press Start, then try again."
            send(chat_id, f"Could not create the pack: {error}{hint}", reply_to)
            return

        done, error = 1, ""
        # Stickers refused before the pack was created get another try too.
        queue = stickers[:start - 1] + stickers[start:]
        for attempt in range(3):
            if attempt and queue:
                time.sleep(15 * attempt)   # give Telegram a break before retrying
            left = []
            for st in queue:
                try:
                    put_sticker("addStickerToSet", user_id, st, name=name)
                    done += 1
                except ApiError as e:
                    error = str(e)
                    print("sticker failed:", error, flush=True)
                    # The reply can get lost after Telegram has added the sticker.
                    if error == "network error" and set_size(name) > done:
                        done += 1
                    else:
                        left.append(st)
                        continue
                if done % 10 == 0:
                    try:
                        api("editMessageText", chat_id=chat_id,
                            message_id=status["message_id"],
                            text=f"Copying: {done}/{total}")
                    except ApiError:
                        pass
            queue = left
        failed = len(queue)

        path = "addemoji" if kind == "custom_emoji" else "addstickers"
        text = f"Done: {done}/{total} copied."
        if failed:
            text += f" {failed} failed: {error}"
        send(chat_id, f"{text}\nhttps://t.me/{path}/{name}", reply_to)
        if kind == "regular":   # tapping this sticker opens the whole pack
            first = api("getStickerSet", name=name)["stickers"][0]
            api("sendSticker", chat_id=chat_id, sticker=first["file_id"])
    except ApiError as e:
        print("copy failed:", e, flush=True)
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


MAX_BYTES = 20 * 1024 * 1024   # Telegram's download limit for bots
converting = threading.Semaphore(1)   # one ffmpeg at a time, spare the server


def find_media(msg):
    """Return (file, is_video) for a photo, GIF or video, else None."""
    st = msg.get("sticker")
    if st and not st.get("is_animated"):   # .tgs stickers can't be converted
        return st, st.get("is_video", False)
    if msg.get("photo"):
        return msg["photo"][-1], False
    for key in ("animation", "video", "video_note"):
        if msg.get(key):
            return msg[key], True
    doc = msg.get("document") or {}
    mime = doc.get("mime_type", "")
    if mime.startswith(("image/", "video/")):
        return doc, mime.startswith("video/") or mime == "image/gif"
    return None


COLORS = {"black": 0, "white": 255}


def ffmpeg(*args):
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                        "-protocol_whitelist", "file", *args],
                       check=True, timeout=120, capture_output=True)
    except FileNotFoundError:
        raise ApiError("ffmpeg is not installed on the server") from None
    except subprocess.SubprocessError:
        raise ApiError("this file could not be converted") from None


def clear_frame(px, w, h, level, tolerance=40):
    """Make black/white transparent, only where it touches the frame edge."""
    near = bytes(abs(v - level) <= tolerance for v in range(256))
    r, g, b = (int.from_bytes(px[c::4].translate(near), "big") for c in range(3))
    todo = bytearray((r & g & b).to_bytes(w * h, "big"))   # 1 = background colour

    stack = [*range(w), *range(w * (h - 1), w * h),
             *range(0, w * h, w), *range(w - 1, w * h, w)]
    while stack:
        i = stack.pop()
        if not todo[i]:
            continue
        # Clear the whole horizontal run, then look above and below it.
        row = i - i % w
        left = todo.rfind(0, row, i) + 1 or row
        right = todo.find(0, i, row + w)
        if right < 0:
            right = row + w
        todo[left:right] = bytes(right - left)
        px[left * 4 + 3:right * 4:4] = bytes(right - left)
        for shift in (-w, w):
            start, end = left + shift, right + shift
            if 0 <= start < w * h:
                j = todo.find(1, start, end)
                while j >= 0:
                    stack.append(j)
                    gap = todo.find(0, j, end)
                    j = todo.find(1, gap, end) if gap >= 0 else -1


def clear_background(path, level=None):
    """Apply clear_frame to every frame in a file of PAM images."""
    with open(path, "rb") as f:
        data = bytearray(f.read())
    if level is None:   # pick black or white from the first frame's corners
        start = data.index(b"ENDHDR\n") + 7
        head = dict(line.split(b" ", 1)
                    for line in bytes(data[:start]).split(b"\n") if b" " in line)
        w, h = int(head[b"WIDTH"]), int(head[b"HEIGHT"])
        corners = [data[start + i * 4:start + i * 4 + 3]
                   for i in (0, w - 1, w * (h - 1), w * h - 1)]
        level = next((v for v in COLORS.values()
                      if sum(all(abs(c - v) <= 40 for c in px) for px in corners) >= 2), None)
        if level is None:
            raise ApiError("the background is not plain black or white")
    pos = 0
    while pos < len(data):
        start = data.index(b"ENDHDR\n", pos) + 7
        head = dict(line.split(b" ", 1)
                    for line in bytes(data[pos:start]).split(b"\n") if b" " in line)
        w, h = int(head[b"WIDTH"]), int(head[b"HEIGHT"])
        pos = start + w * h * 4
        frame = data[start:pos]
        clear_frame(frame, w, h, level)
        data[start:pos] = frame
    with open(path, "wb") as f:
        f.write(data)


def convert(data, is_video, remove=None):
    """Convert to a Telegram sticker: .webm (video) or .webp (image)."""
    scale = "scale=512:512:force_original_aspect_ratio=decrease:force_divisible_by=2"
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "input")
        out = os.path.join(tmp, "out.webm" if is_video else "out.webp")
        with open(src, "wb") as f:
            f.write(data)
        source = ["-i", src]
        if remove:
            # Unpack to raw frames, clear the background, then encode those.
            frames = os.path.join(tmp, "frames.pam")
            cut = (["-t", "2.95", "-vf", scale + ",fps=30"] if is_video
                   else ["-frames:v", "1", "-vf", scale])
            ffmpeg(*source, *cut, "-pix_fmt", "rgba", "-c:v", "pam",
                   "-f", "image2pipe", frames)
            clear_background(frames, COLORS.get(remove))
            source = ["-f", "image2pipe", "-framerate", "30", "-c:v", "pam", "-i", frames]
        # Try lower quality until the file fits Telegram's size limit.
        for level in ((600, 400, 250, 150, 90) if is_video else (90, 75, 55, 35)):
            if is_video:
                opts = ["-t", "2.95", "-an", "-vf", scale + ",fps=30", "-c:v", "libvpx-vp9",
                        "-pix_fmt", "yuva420p", "-b:v", f"{level}k",
                        "-deadline", "good", "-cpu-used", "4"]
            else:
                opts = ["-frames:v", "1", "-vf", scale, "-c:v", "libwebp",
                        "-quality", str(level)]
            ffmpeg(*source, *opts, out)
            if os.path.getsize(out) <= (256 if is_video else 512) * 1024:
                with open(out, "rb") as f:
                    return os.path.basename(out), f.read()
    raise ApiError("the result is too big for a sticker")


def make_sticker(chat_id, user_id, media, is_video, reply_to, private, remove=None):
    try:
        with converting:
            path = api("getFile", file_id=media["file_id"])["file_path"]
            try:
                r = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}",
                                 timeout=120)
                r.raise_for_status()
            except requests.RequestException:
                raise ApiError("file download failed") from None
            name, data = convert(r.content, is_video, remove)
        extra = {"reply_parameters": {"message_id": reply_to}} if reply_to else {}
        sent = api("sendSticker", chat_id=chat_id, files={"sticker": (name, data)}, **extra)
        if private and sent.get("sticker"):
            pending[(chat_id, user_id)] = {"title": None, "sticker_type": "regular",
                                           "stickers": [sent["sticker"]]}
            send(chat_id, "Send a name to save it in a new pack, or /cancel.")
    except ApiError as e:
        send(chat_id, f"Could not make the sticker: {e}", reply_to)
    finally:
        busy.discard(user_id)


# extension -> (flags used by input_sticker, Telegram's size limit)
ZIP_TYPES = {
    ".tgs": ({"is_animated": True}, 64 * 1024),
    ".webm": ({"is_video": True}, 256 * 1024),
    ".webp": ({}, 512 * 1024),
    ".png": ({}, 512 * 1024),
}
MAX_PACK = 120   # Telegram's limit for a regular sticker set


def is_zip(msg):
    return (msg.get("document") or {}).get("file_name", "").lower().endswith(".zip")


def natural_key(name):
    """Sort 2.tgs before 10.tgs."""
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", name)]


def read_zip(data):
    """Return (stickers, skipped) for the sticker files inside a ZIP."""
    stickers, skipped = [], 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in sorted(z.infolist(), key=lambda i: natural_key(i.filename)):
                base = info.filename.rsplit("/", 1)[-1]
                ext = os.path.splitext(base)[1].lower()
                if base.startswith(".") or ext not in ZIP_TYPES:
                    continue
                flags, limit = ZIP_TYPES[ext]
                if info.file_size > limit or len(stickers) >= MAX_PACK:
                    skipped += 1
                    continue
                stickers.append(dict(flags, upload=(base, z.read(info))))
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError):
        raise ApiError("this ZIP could not be opened") from None
    if not stickers:
        raise ApiError("no usable .tgs, .webm, .webp or .png files in this ZIP")
    return stickers, skipped


def load_zip(chat_id, user_id, file, title, reply_to, private, quiet=False):
    copying = False
    try:
        path = api("getFile", file_id=file["file_id"])["file_path"]
        try:
            r = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}",
                             timeout=120)
            r.raise_for_status()
        except requests.RequestException:
            raise ApiError("file download failed") from None
        stickers, skipped = read_zip(r.content)
        if skipped:
            send(chat_id, f"Skipped {skipped}: too big, or over the {MAX_PACK} limit.",
                 reply_to)
        source = {"title": None, "sticker_type": "regular", "stickers": stickers}
        if title and len(title) <= 64:
            copying = True
            start_copy(chat_id, user_id, source, title, reply_to)
        else:
            ask_name(chat_id, user_id, source, reply_to, private)
    except ApiError as e:
        if not quiet:
            send(chat_id, f"Could not load the ZIP: {e}", reply_to)
    finally:
        if not copying:   # copy_pack releases the user when it finishes
            busy.discard(user_id)


def ask_name(chat_id, user_id, source, reply_to, private):
    pending[(chat_id, user_id)] = source
    old = f"Pack: {source['title']}\n" if source["title"] else ""
    extra = {} if private else {"reply_markup": {"force_reply": True, "selective": True}}
    ask = "What should I name the new pack?"
    if not private:
        ask += " Reply to this message."
    send(chat_id, f"{old}Stickers: {len(source['stickers'])}\n\n{ask}", reply_to, **extra)


def find_source(msg):
    """Return the pack / stickers found in a message, or None."""
    sticker = msg.get("sticker")
    text = msg.get("text") or msg.get("caption") or ""
    link = LINK_RE.search(text)
    entities = msg.get("entities") or msg.get("caption_entities") or []
    emoji_ids = [e["custom_emoji_id"] for e in entities if e["type"] == "custom_emoji"]

    if not sticker and emoji_ids:
        found = api("getCustomEmojiStickers",
                    custom_emoji_ids=list(dict.fromkeys(emoji_ids))[:200])
        if len({x.get("set_name") for x in found}) > 1:
            # Different packs: copy only the emojis that were sent.
            return {"title": None, "sticker_type": "custom_emoji", "stickers": found,
                    "needs_repainting": all(x.get("needs_repainting") for x in found)}
        if found:
            sticker = found[0]

    if sticker and sticker.get("set_name"):
        return load_set(sticker["set_name"])
    if sticker:
        return {"title": None, "sticker_type": sticker.get("type", "regular"),
                "stickers": [sticker]}
    if link:
        return load_set(link.group(1))
    return None


def start_copy(chat_id, user_id, source, title, reply_to):
    if len(title) > 64:
        send(chat_id, "The name must be 64 characters or less.", reply_to)
        return
    pending.pop((chat_id, user_id), None)
    busy.add(user_id)
    threading.Thread(target=copy_pack, daemon=True,
                     args=(chat_id, user_id, source, title, reply_to)).start()


def handle(msg):
    chat, user = msg["chat"], msg.get("from")
    if not user or chat["type"] == "channel":
        return
    private = chat["type"] == "private"
    chat_id, user_id, key = chat["id"], user["id"], (chat["id"], user["id"])
    reply_to = None if private else msg["message_id"]
    text = (msg.get("text") or "").strip()

    command, args = "", ""
    if text.startswith("/"):
        head, *rest = text.split(maxsplit=1)
        command, _, target = head.lower().partition("@")
        if target and target != BOT_USERNAME.lower():
            return   # meant for another bot
        args = rest[0].strip() if rest else ""

    if command in ("/start", "/help"):
        button = {"inline_keyboard": [[{
            "text": "Add me to your group",
            "url": f"https://t.me/{BOT_USERNAME}?startgroup=true"}]]}
        send(chat_id, WELCOME.format(name=html.escape(user.get("first_name", "there"))),
             reply_to, parse_mode="HTML", reply_markup=button)
        return
    if command == "/cancel":
        if pending.pop(key, None):
            send(chat_id, "Cancelled.", reply_to)
        elif private:
            send(chat_id, "Nothing to cancel.")
        return

    # In groups, stay quiet unless asked: /clone, or a reply to the bot.
    replied = msg.get("reply_to_message") or {}
    answering_me = (replied.get("from") or {}).get("username") == BOT_USERNAME
    naming = key in pending and text and not command and (private or answering_me)
    # "black" or "white" in the caption or command removes that background
    words = (args if command else msg.get("caption") or "").lower().split()
    remove = next((c for c in COLORS if c in words), None)
    if command == "/nobg" or (not command and "nobg" in words):
        remove = remove or "auto"
    caption = (msg.get("caption") or "").strip()
    if is_zip(msg) and caption.startswith("/"):   # /pack typed as the ZIP's caption
        head, *rest = caption.split(maxsplit=1)
        name, _, target = head.lower().partition("@")
        if target and target != BOT_USERNAME.lower():
            return   # meant for another bot
        if name == "/pack":
            command, args = name, rest[0].strip() if rest else ""
    archive, title, quiet = None, "", False
    if command == "/pack" and is_zip(msg):
        archive, title = msg["document"], args
    elif command == "/pack":
        if not is_zip(replied):
            send(chat_id, "Reply to a ZIP file with /pack My Pack", reply_to)
            return
        archive, title = replied["document"], args
    elif not command and is_zip(msg):
        archive = msg["document"]
        title = caption if private else ""
        # Nobody asked the bot in a group: speak only if the ZIP has stickers.
        quiet = not private
    media = None
    if command in ("/sticker", "/nobg"):
        media = find_media(replied)
        if not media:
            send(chat_id, f"Reply to a photo, GIF, video or sticker with {command}", reply_to)
            return
    elif private and not command and not archive:
        media = find_media(msg)
    if command and command not in ("/clone", "/sticker", "/nobg", "/pack"):
        return
    if not private and command not in ("/clone", "/sticker", "/nobg", "/pack") and not naming and not archive:
        return

    if quiet and (user_id == ANONYMOUS_ADMIN or user.get("is_bot") or user_id in busy
                  or archive.get("file_size", 0) > MAX_BYTES):
        return
    if user_id == ANONYMOUS_ADMIN or user.get("is_bot"):
        send(chat_id, "Turn off anonymous mode to copy a pack.", reply_to)
        return
    if user_id in busy:
        send(chat_id, "Your previous request is still running, please wait.", reply_to)
        return

    if archive:
        if archive.get("file_size", 0) > MAX_BYTES:
            send(chat_id, "The file must be 20 MB or smaller.", reply_to)
            return
        if not quiet:
            pending.pop(key, None)
        busy.add(user_id)
        threading.Thread(target=load_zip, daemon=True,
                         args=(chat_id, user_id, archive, title, reply_to, private, quiet)).start()
        return

    if media:
        file, is_video = media
        if file.get("file_size", 0) > MAX_BYTES:
            send(chat_id, "The file must be 20 MB or smaller.", reply_to)
            return
        pending.pop(key, None)
        busy.add(user_id)
        threading.Thread(target=make_sticker, daemon=True,
                         args=(chat_id, user_id, file, is_video, reply_to, private, remove)).start()
        return

    try:
        if command == "/clone":
            source = find_source(replied) if replied else None
            if not source:
                # Link or premium emoji typed in the command itself
                source = find_source(msg)
                args = "" if source else args
            if not source:
                send(chat_id, "Reply to a sticker or premium emoji with /clone",
                     reply_to)
                return
            if args:
                start_copy(chat_id, user_id, source, args, reply_to)
                return
        else:
            source = None if naming and not LINK_RE.search(text) else find_source(msg)
            if not source:
                if naming:
                    start_copy(chat_id, user_id, pending[key], text, reply_to)
                else:
                    send(chat_id, "Send a sticker or a pack link.")
                return
    except ApiError as e:
        send(chat_id, f"Could not load the pack: {e}", reply_to)
        return

    ask_name(chat_id, user_id, source, reply_to, private)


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
