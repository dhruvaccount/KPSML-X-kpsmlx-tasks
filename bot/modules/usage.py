#!/usr/bin/env python3
from re import fullmatch
from time import time

from pyrogram.handlers import MessageHandler
from pyrogram.filters import command

from bot import bot, LOGGER, DATABASE_URL, config_dict
from bot.helper.ext_utils import usage_tracker as ut
from bot.helper.ext_utils.bot_utils import new_task
from bot.helper.telegram_helper.bot_commands import BotCommands
from bot.helper.telegram_helper.filters import CustomFilters
from bot.helper.telegram_helper.button_build import ButtonMaker
from bot.helper.telegram_helper.message_utils import sendMessage

HELP = (
    "<b>Usage tracking</b> (owner/sudo)\n"
    "<code>/usage</code> - today and all-time top users\n"
    "<code>/usage 123456789 [days]</code> - one user, last N days (default 7)\n"
    "<code>/usage @username</code> or reply to a user's message\n"
    "<code>/usage today</code>, <code>yesterday</code> or <code>2026-12-01</code> - every user on that day\n\n"
    "<b>Cycles</b>\n"
    "<code>/clearusage</code> - archive the current numbers and start from 0 (asks to confirm)\n"
    "<code>/previousstats</code> - list of cleared cycles; <code>/previousstats 2</code> for details"
)


def _close_markup(message):
    """The same Close button /stats uses (handled by the shared callback)."""
    sender = getattr(message, "from_user", None)
    user_id = sender.id if sender else 0
    buttons = ButtonMaker()
    buttons.ibutton("Close", f"kpsmlx {user_id} close")
    return buttons.build_menu(1)


async def _reply(message, text):
    return await sendMessage(message, text, _close_markup(message))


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
        await _reply(message, "<i>Usage tracking is disabled.</i>")
        return
    if not DATABASE_URL:
        await _reply(
            message, "<i>Usage tracking needs DATABASE_URL to be configured.</i>"
        )
        return
    if len(message.command) > 1 and message.command[1].lower() in ("help", "-h"):
        await _reply(message, HELP)
        return
    try:
        uid, username, day, days = _parse(message)
        today_day = ut.today()
        if uid is not None or username:
            info = await ut.get_user_total(uid, username)
            if info is None:
                await _reply(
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
            cycle = await ut.current_cycle_info(totals)
            text = ut.render_overview(today_day, rows, {}, totals, cycle=cycle)
        await _reply(message, text)
    except Exception as e:
        LOGGER.error(f"/usage failed: {e}", exc_info=True)
        await _reply(message, f"<i>Could not read usage data: {e}</i>")


_PENDING = {}  # user id -> time of their last clear request
CONFIRM_SECONDS = 120


def _problem():
    if config_dict.get("DISABLE_USAGE_TRACKING"):
        return "<i>Usage tracking is disabled.</i>"
    if not DATABASE_URL:
        return "<i>Usage tracking needs DATABASE_URL to be configured.</i>"
    return None


@new_task
async def clear_usage_cmd(_, message):
    problem = _problem()
    if problem:
        await _reply(message, problem)
        return
    user_id = message.from_user.id if message.from_user else None
    if user_id is None:
        return
    cmd = message.command[0]
    args = message.command[1:]
    try:
        if args and args[0].lower() == "confirm":
            asked = _PENDING.pop(user_id, 0)
            if not asked or time() - asked > CONFIRM_SECONDS:
                await _reply(
                    message, f"<i>Nothing to confirm (or it took too long). Send /{cmd} first.</i>"
                )
                return
            cycle = await ut.clear_usage(user_id, " ".join(args[1:]))
            if cycle is None:
                await _reply(message, "<i>There were no stats to clear.</i>")
                return
            await _reply(
                message,
                f"✅ <b>Cycle {ut._cycle_title(cycle)}</b> archived "
                f"({cycle['start']} → {cycle['end']}): {cycle['users']} users · {cycle['tasks']} tasks · "
                f"↓ {ut._b(cycle['dl_bytes'])} · ↑ {ut._b(cycle['ul_bytes'])}\n"
                f"Stats now start from 0. Old numbers: /previousstats {cycle['_id']}",
            )
            return
        snap = await ut.snapshot()
        if not snap:
            await _reply(message, "<i>There are no stats to clear yet.</i>")
            return
        _PENDING[user_id] = time()
        await _reply(
            message,
            "⚠️ <b>Clear usage stats?</b>\n"
            f"This archives the current numbers as <b>cycle #{snap['cycle']}</b> "
            f"({snap['start']} → {snap['end']}): {snap['users']} users · {snap['tasks']} tasks · "
            f"↓ {ut._b(snap['dl_bytes'])} · ↑ {ut._b(snap['ul_bytes'])}, and starts again from 0.\n"
            "Nothing is deleted. You can read it later with /previousstats.\n\n"
            f"To confirm within {CONFIRM_SECONDS // 60} minutes send:\n"
            f"<code>/{cmd} confirm</code>  or with a name:  <code>/{cmd} confirm December cycle</code>",
        )
    except Exception as e:
        LOGGER.error(f"/clearusage failed: {e}", exc_info=True)
        await _reply(message, f"<i>Could not clear the stats, your numbers are unchanged: {e}</i>")


@new_task
async def previous_stats(_, message):
    problem = _problem()
    if problem:
        await _reply(message, problem)
        return
    args = message.command[1:]
    try:
        if not args:
            text = ut.render_cycles(await ut.list_cycles(10), await ut.count_cycles())
        elif not args[0].isdigit():
            await _reply(
                message,
                "<code>/previousstats</code> - list of cleared cycles\n"
                "<code>/previousstats 2</code> - top users of cycle 2\n"
                "<code>/previousstats 2 123456789</code> or <code>@user</code> - one user in cycle 2",
            )
            return
        else:
            n = int(args[0])
            cycle = await ut.get_cycle(n)
            if cycle is None:
                await _reply(message, f"<i>There is no cycle #{n}. Send /previousstats for the list.</i>")
                return
            who = args[1] if len(args) > 1 else None
            reply = message.reply_to_message
            uid = reply.from_user.id if (who is None and reply and reply.from_user) else None
            if who is None and uid is None:
                text = ut.render_cycle(cycle)
            else:
                rows = cycle.get("rows", [])
                if who and who.startswith("@"):
                    row = next((r for r in rows if (r.get("username") or "").lower() == who[1:].lower()), None)
                else:
                    if who and who.lstrip("-").isdigit():
                        uid = int(who)
                    row = next((r for r in rows if r.get("uid") == uid), None)
                if row is None:
                    await _reply(message, f"<i>That user has no usage in cycle #{n}.</i>")
                    return
                text = ut.render_cycle_user(cycle, row, await ut.get_cycle_days(n, row["uid"]))
        await _reply(message, text)
    except Exception as e:
        LOGGER.error(f"/previousstats failed: {e}", exc_info=True)
        await _reply(message, f"<i>Could not read the old stats: {e}</i>")


bot.add_handler(
    MessageHandler(
        usage_stats, filters=command(BotCommands.UsageCommand) & CustomFilters.sudo
    )
)

bot.add_handler(
    MessageHandler(
        clear_usage_cmd, filters=command(BotCommands.ClearUsageCommand) & CustomFilters.sudo
    )
)
bot.add_handler(
    MessageHandler(
        previous_stats, filters=command(BotCommands.PreviousStatsCommand) & CustomFilters.sudo
    )
)
