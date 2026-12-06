#!/usr/bin/env python3
from re import fullmatch

from pyrogram.handlers import MessageHandler
from pyrogram.filters import command

from bot import bot, LOGGER, DATABASE_URL, config_dict
from bot.helper.ext_utils import usage_tracker as ut
from bot.helper.ext_utils.bot_utils import new_task
from bot.helper.telegram_helper.bot_commands import BotCommands
from bot.helper.telegram_helper.filters import CustomFilters
from bot.helper.telegram_helper.message_utils import sendMessage

HELP = (
    "<b>Usage tracking</b> (owner/sudo)\n"
    "<code>/usage</code> - today and all-time top users\n"
    "<code>/usage 123456789 [days]</code> - one user, last N days (default 7)\n"
    "<code>/usage @username</code> or reply to a user's message\n"
    "<code>/usage today</code>, <code>yesterday</code> or <code>2026-12-01</code> - every user on that day"
)


def _parse(message):
    """Returns (uid, username, day, days)."""
    uid = username = day = None
    days = 7
    reply = message.reply_to_message
    if reply and reply.from_user:
        uid = reply.from_user.id
    for arg in message.command[1:]:
        a = arg.strip()
        low = a.lower()
        if fullmatch(r"\d{4}-\d{2}-\d{2}", a):
            day = a
        elif low == "today":
            day = ut.today()
        elif low == "yesterday":
            day = ut.day_offset(1)
        elif a.lstrip("-").isdigit():
            n = int(a)
            if len(a.lstrip("-")) >= 6:
                uid = n
            elif 1 <= n <= 31:
                days = n
        elif a.startswith("@") and len(a) > 1:
            username = a
    return uid, username, day, days


@new_task
async def usage_stats(_, message):
    if config_dict.get("DISABLE_USAGE_TRACKING"):
        await sendMessage(message, "<i>Usage tracking is disabled.</i>")
        return
    if not DATABASE_URL:
        await sendMessage(
            message, "<i>Usage tracking needs DATABASE_URL to be configured.</i>"
        )
        return
    if len(message.command) > 1 and message.command[1].lower() in ("help", "-h"):
        await sendMessage(message, HELP)
        return
    try:
        uid, username, day, days = _parse(message)
        today_day = ut.today()
        if uid is not None or username:
            info = await ut.get_user_total(uid, username)
            if info is None:
                await sendMessage(
                    message, "<i>No usage recorded for that user yet.</i>"
                )
                return
            uid = info["_id"]
            since = ut.day_offset(days - 1)
            rows = await ut.get_user_days(uid, since)
            text = ut.render_user(info, uid, rows, days, today_day)
        elif day:
            rows = await ut.get_day(day)
            names = await ut.get_names({d["uid"] for d in rows}) if rows else {}
            text = ut.render_day(day, rows, names)
        else:
            rows = await ut.get_day(today_day)
            totals = await ut.get_all_totals()
            text = ut.render_overview(today_day, rows, {}, totals)
        await sendMessage(message, text)
    except Exception as e:
        LOGGER.error(f"/usage failed: {e}", exc_info=True)
        await sendMessage(message, f"<i>Could not read usage data: {e}</i>")


bot.add_handler(
    MessageHandler(
        usage_stats, filters=command(BotCommands.UsageCommand) & CustomFilters.sudo
    )
)
