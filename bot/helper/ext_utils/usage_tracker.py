#!/usr/bin/env python3
"""Per-user usage tracking: tasks added and GB downloaded / uploaded each day.

Everything lives in its own MongoDB collections (usage_daily, usage_total), so
existing data is never touched. Every tracking function swallows its own errors:
tracking can never break or slow down a task.
"""
from datetime import datetime, timedelta
from html import escape

from pytz import timezone

from bot import LOGGER, DATABASE_URL, bot_id, config_dict
from bot.helper.ext_utils.bot_utils import get_readable_file_size
from bot.helper.ext_utils.db_handler import DbManger

_indexed = False
_mgr = None


def _db():
    global _mgr
    if not DATABASE_URL:
        return None
    if _mgr is None:
        _mgr = DbManger()
    return _mgr.db


def _enabled():
    return bool(DATABASE_URL) and not config_dict.get("DISABLE_USAGE_TRACKING") and _db() is not None


def _tz():
    try:
        return timezone(config_dict.get("TIMEZONE") or "Asia/Kolkata")
    except Exception:
        return timezone("UTC")


def today():
    return datetime.now(_tz()).strftime("%Y-%m-%d")


def day_offset(days_ago):
    return (datetime.now(_tz()) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _col(name):
    return getattr(_db(), name)[bot_id]


async def _ensure_indexes():
    global _indexed
    if _indexed:
        return
    try:
        await _col("usage_daily").create_index([("uid", 1), ("day", -1)])
        await _col("usage_daily").create_index([("day", 1)])
        await _col("usage_total").create_index([("uname", 1)])
        _indexed = True
    except Exception as e:
        LOGGER.error(f"Usage tracking (indexes): {e}")


def _who(listener):
    user = getattr(listener.message, "from_user", None)
    if not user:
        return None, "", ""
    name = " ".join(x for x in (user.first_name, user.last_name) if x)
    return user.id, name, user.username or ""


async def _add(uid, name, username, inc):
    await _ensure_indexes()
    day = today()
    await _col("usage_daily").update_one(
        {"_id": f"{uid}:{day}"},
        {"$inc": inc, "$setOnInsert": {"uid": uid, "day": day}},
        upsert=True,
    )
    sets = {"last": day}
    if name:
        sets["name"] = name
    if username:
        sets["username"] = username
        sets["uname"] = username.lower()
    await _col("usage_total").update_one(
        {"_id": uid},
        {"$inc": inc, "$set": sets, "$setOnInsert": {"first": day}},
        upsert=True,
    )


async def _track(listener, flag, inc):
    if getattr(listener, flag, False) or not _enabled():
        return
    setattr(listener, flag, True)
    try:
        uid, name, username = _who(listener)
        if uid is None:
            return
        await _add(uid, name, username, inc)
    except Exception as e:
        LOGGER.error(f"Usage tracking ({flag}): {e}")


def _bytes(size):
    try:
        return int(size or 0)
    except Exception:
        return 0


async def track_task(listener):
    """A task was added (called once per task)."""
    await _track(listener, "_usage_task", {"tasks": 1})


async def track_download(listener, size):
    """Download finished: count the bytes that came to the server."""
    size = _bytes(size)
    if size > 0:
        await _track(listener, "_usage_dl", {"dl_bytes": size})


async def track_upload(listener, size):
    """Upload finished: count the bytes that left the server.
    Clones are server-side copies, so they are kept in a separate counter."""
    size = _bytes(size)
    if size > 0:
        key = "clone_bytes" if getattr(listener, "isClone", False) else "ul_bytes"
        await _track(listener, "_usage_ul", {key: size})


# ---------------------------------------------------------------- queries
async def get_user_total(uid=None, username=None):
    await _ensure_indexes()
    if uid is not None:
        return await _col("usage_total").find_one({"_id": uid})
    return await _col("usage_total").find_one({"uname": username.lower().lstrip("@")})


async def get_user_days(uid, since_day):
    cur = _col("usage_daily").find({"uid": uid, "day": {"$gte": since_day}})
    return [d async for d in cur.sort("day", -1)]


async def get_day(day):
    await _ensure_indexes()
    return [d async for d in _col("usage_daily").find({"day": day})]


async def get_all_totals():
    return [d async for d in _col("usage_total").find({})]


async def get_names(uids):
    cur = _col("usage_total").find({"_id": {"$in": list(uids)}})
    return {d["_id"]: d async for d in cur}


# ---------------------------------------------------------------- rendering
def _b(n):
    return get_readable_file_size(n or 0)


def _label(info, uid):
    name = (info or {}).get("name") or ""
    uname = (info or {}).get("username") or ""
    text = name or (f"@{uname}" if uname else str(uid))
    return escape(text)


def _total_bytes(d):
    return (d.get("dl_bytes", 0) or 0) + (d.get("ul_bytes", 0) or 0)


def _table(rows, left=1):
    """rows: list of tuples of strings; first row is the header.
    The first `left` columns are left-aligned, the rest right-aligned."""
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = []
    for r in rows:
        cells = [
            c.ljust(w) if i < left else c.rjust(w)
            for i, (c, w) in enumerate(zip(r, widths))
        ]
        lines.append("  ".join(cells))
    return "<pre>" + "\n".join(lines) + "</pre>"


def render_user(info, uid, days_rows, days, today_day):
    head = f"📊 <b>Usage</b> — {_label(info, uid)} (<code>{uid}</code>)"
    if info and info.get("username"):
        head += f" @{escape(info['username'])}"
    out = [head]
    if info:
        out.append(
            f"First seen: {info.get('first', '-')} · Last active: {info.get('last', '-')}"
        )
    t = next((d for d in days_rows if d.get("day") == today_day), {})
    out.append(
        f"\n<b>Today</b> ({today_day}): {t.get('tasks', 0)} tasks · "
        f"↓ {_b(t.get('dl_bytes'))} · ↑ {_b(t.get('ul_bytes'))}"
    )
    if days_rows:
        rows = [("Date", "Tasks", "Down", "Up")]
        for d in days_rows:
            rows.append(
                (
                    d["day"],
                    str(d.get("tasks", 0)),
                    _b(d.get("dl_bytes")),
                    _b(d.get("ul_bytes")),
                )
            )
        out.append(f"\n<b>Last {days} days</b> (days without activity are skipped)")
        out.append(_table(rows))
    else:
        out.append(f"\nNo activity in the last {days} days.")
    if info:
        line = (
            f"\n<b>Overall:</b> {info.get('tasks', 0)} tasks · "
            f"↓ {_b(info.get('dl_bytes'))} · ↑ {_b(info.get('ul_bytes'))}"
        )
        if info.get("clone_bytes"):
            line += f" · cloned {_b(info.get('clone_bytes'))}"
        out.append(line)
    return "\n".join(out)


def _board(rows, names, limit):
    rows = sorted(rows, key=_total_bytes, reverse=True)[:limit]
    table = [("#", "User", "Tasks", "Down", "Up")]
    for i, d in enumerate(rows, 1):
        uid = d.get("uid", d.get("_id"))
        label = _label(names.get(uid), uid)
        table.append(
            (
                str(i),
                label[:16],
                str(d.get("tasks", 0)),
                _b(d.get("dl_bytes")),
                _b(d.get("ul_bytes")),
            )
        )
    return _table(table, left=2) if len(table) > 1 else "<i>No data yet.</i>"


def _sums(rows):
    return (
        sum(d.get("tasks", 0) or 0 for d in rows),
        sum(d.get("dl_bytes", 0) or 0 for d in rows),
        sum(d.get("ul_bytes", 0) or 0 for d in rows),
    )


def render_day(day, rows, names, limit=20):
    tasks, dl, ul = _sums(rows)
    return (
        f"📅 <b>Usage on {day}</b> — {len(rows)} users · {tasks} tasks · "
        f"↓ {_b(dl)} · ↑ {_b(ul)}\n" + _board(rows, names, limit)
    )


def render_overview(today_day, today_rows, today_names, total_rows, limit=10):
    t_tasks, t_dl, t_ul = _sums(today_rows)
    a_tasks, a_dl, a_ul = _sums(total_rows)
    names = {d["_id"]: d for d in total_rows}
    return (
        f"📅 <b>Today ({today_day})</b> — {len(today_rows)} users · {t_tasks} tasks · "
        f"↓ {_b(t_dl)} · ↑ {_b(t_ul)}\n"
        + _board(today_rows, today_names or names, limit)
        + f"\n🏆 <b>All time</b> — {len(total_rows)} users · {a_tasks} tasks · "
        f"↓ {_b(a_dl)} · ↑ {_b(a_ul)}\n"
        + _board(total_rows, names, limit)
        + "\n<i>/usage &lt;id|reply|@user&gt; [days] · /usage &lt;YYYY-MM-DD|today|yesterday&gt;</i>"
    )
