# Sticker Copy Bot

Copies sticker and premium emoji packs under a new name.

## Run

```
pip install -r requirements.txt
BOT_TOKEN=your_token python bot.py
```

Send the bot a sticker, premium emoji or pack link in a private chat, then send the new pack name.

## Pack from a ZIP

Send a ZIP (up to 20 MB) of `.tgs`, `.webm`, `.webp` or `.png` stickers, then send the pack name, or put the name in the caption. In groups, send the ZIP and reply to the bot with the name, or use `/pack New Name` as the ZIP's caption or as a reply to it. For the bot to see ZIP files in a group, turn privacy mode off in @BotFather (`/setprivacy`, Disable) and add the bot again, or make it admin. Up to 120 stickers, added in file name order.

## Groups

Reply to a sticker with `/clone`, or `/clone New Name`.

## Make stickers

Send a photo, GIF or video (up to 20 MB) in private, or reply `/sticker` in a group. Needs ffmpeg: `apt install -y ffmpeg`.

Add caption `black` or `white` to remove that background (`/sticker white` in groups).

Reply `/nobg` to a photo, GIF, video or sticker to remove a plain black or white background.
