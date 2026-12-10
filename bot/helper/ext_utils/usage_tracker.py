#!/usr/bin/env python3
"""Per-user usage tracking: tasks added and GB downloaded / uploaded each day.

Everything lives in its own MongoDB collections (usage_daily, usage_total), so
existing data is never touched. Every tracking function swallows its own errors:
tracking can never break or slow down a task.
"""
from asyncio import Lock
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


def render_overview(today_day, today_rows, today_names, total_rows, limit=10, cycle=None):
    t_tasks, t_dl, t_ul = _sums(today_rows)
    a_tasks, a_dl, a_ul = _sums(total_rows)
    names = {d["_id"]: d for d in total_rows}
    head = f"🗓 <b>Cycle #{cycle[0]}</b> (current) · since {cycle[1]}\n" if cycle else ""
    return (
        head + f"📅 <b>Today ({today_day})</b> — {len(today_rows)} users · {t_tasks} tasks · "
        f"↓ {_b(t_dl)} · ↑ {_b(t_ul)}\n"
        + _board(today_rows, today_names or names, limit)
        + f"\n🏆 <b>All time</b> — {len(total_rows)} users · {a_tasks} tasks · "
        f"↓ {_b(a_dl)} · ↑ {_b(a_ul)}\n"
        + _board(total_rows, names, limit)
        + "\n<i>/usage &lt;id|reply|@user&gt; [days] · /usage &lt;YYYY-MM-DD|today|yesterday&gt;</i>"
    )


# ---------------------------------------------------------------- cycles: clear + previous stats
# "Clearing" never deletes anything: the live numbers are moved into an archive
# (usage_cycles + usage_daily_archive) and the live collections start again from 0.
_lock = None
_ARCH_INDEXED = False
_COUNTERS = ("tasks", "dl_bytes", "ul_bytes", "clone_bytes")


def _now_text():
    return datetime.now(_tz()).strftime("%Y-%m-%d %H:%M")


async def _next_cycle():
    cur = _col("usage_cycles").find({}, {"rows": 0}).sort("_id", -1).limit(1)
    async for d in cur:
        return int(d["_id"]) + 1
    return 1


async def current_cycle_info(totals):
    """(number of the running cycle, first day it has data or today)."""
    since = min((r.get("first") or today() for r in totals), default=today())
    return await _next_cycle(), since


async def snapshot():
    """What a clear would archive right now (read-only). None when there is nothing."""
    rows = await get_all_totals()
    if not rows:
        return None
    tasks, dl, ul = _sums(rows)
    return {
        "cycle": await _next_cycle(),
        "users": len(rows),
        "tasks": tasks,
        "dl_bytes": dl,
        "ul_bytes": ul,
        "clone_bytes": sum(r.get("clone_bytes", 0) or 0 for r in rows),
        "start": min((r.get("first") or today()) for r in rows),
        "end": max((r.get("last") or today()) for r in rows),
    }


async def _restore(totals, dailies):
    """Put drained documents back, merging with anything written in the meantime."""
    for d in totals:
        try:
            ops = {"$min": {"first": d.get("first") or today()}, "$max": {"last": d.get("last") or today()}}
            inc = {k: d[k] for k in _COUNTERS if d.get(k)}
            if inc:
                ops["$inc"] = inc
            sets = {k: d[k] for k in ("name", "username", "uname") if d.get(k)}
            if sets:
                ops["$set"] = sets
            await _col("usage_total").update_one({"_id": d["_id"]}, ops, upsert=True)
        except Exception as e:
            LOGGER.error(f"Usage clear: could not restore total {d.get('_id')}: {e}")
    for d in dailies:
        try:
            ops = {"$setOnInsert": {"uid": d["uid"], "day": d["day"]}}
            inc = {k: d[k] for k in _COUNTERS if d.get(k)}
            if inc:
                ops["$inc"] = inc
            await _col("usage_daily").update_one({"_id": d["_id"]}, ops, upsert=True)
        except Exception as e:
            LOGGER.error(f"Usage clear: could not restore day {d.get('_id')}: {e}")


async def clear_usage(by_uid, label=""):
    """Archive the running cycle and start again from 0. Returns the cycle summary
    (without per-user rows), or None when there was nothing to archive.
    Raises if the archive could not be written; in that case nothing is lost."""
    global _lock
    if _lock is None:
        _lock = Lock()
    async with _lock:
        n = await _next_cycle()
        day_now = today()
        # 1) days before today never change again: read them in bulk
        old_days = [d async for d in _col("usage_daily").find({"day": {"$lt": day_now}})]
        # 2) totals and today's days are still being written: take them out one by one (atomic)
        totals, today_days = [], []
        while True:
            d = await _col("usage_total").find_one_and_delete({})
            if d is None:
                break
            totals.append(d)
        while True:
            d = await _col("usage_daily").find_one_and_delete({"day": day_now})
            if d is None:
                break
            today_days.append(d)
        dailies = old_days + today_days
        if not totals and not dailies:
            return None
        try:
            rows = sorted(
                (
                    {
                        "uid": t["_id"],
                        "name": t.get("name", ""),
                        "username": t.get("username", ""),
                        "first": t.get("first", ""),
                        "last": t.get("last", ""),
                        **{k: t.get(k, 0) or 0 for k in _COUNTERS},
                    }
                    for t in totals
                ),
                key=_total_bytes,
                reverse=True,
            )
            tasks, dl, ul = _sums(rows)
            starts = [r["first"] for r in rows if r["first"]] + [d["day"] for d in dailies]
            ends = [r["last"] for r in rows if r["last"]] + [d["day"] for d in dailies]
            cycle = {
                "_id": n,
                "label": (label or "").strip()[:60],
                "start": min(starts) if starts else day_now,
                "end": max(ends) if ends else day_now,
                "cleared_at": _now_text(),
                "cleared_by": by_uid,
                "users": len(rows),
                "tasks": tasks,
                "dl_bytes": dl,
                "ul_bytes": ul,
                "clone_bytes": sum(r["clone_bytes"] for r in rows),
                "days": len(dailies),
            }
            await _col("usage_cycles").insert_one({**cycle, "rows": rows})
            for i in range(0, len(dailies), 1000):
                chunk = []
                for d in dailies[i : i + 1000]:
                    a = dict(d)
                    a["_id"] = f"{n}:{d['_id']}"
                    a["cycle"] = n
                    chunk.append(a)
                await _col("usage_daily_archive").insert_many(chunk, ordered=False)
            if await _col("usage_daily_archive").count_documents({"cycle": n}) != len(dailies):
                raise RuntimeError("archive check failed: stored day count does not match")
        except Exception as e:
            LOGGER.error(f"Usage clear failed, restoring live stats: {e}")
            try:
                await _col("usage_cycles").delete_one({"_id": n})
                await _col("usage_daily_archive").delete_many({"cycle": n})
            except Exception as e2:
                LOGGER.error(f"Usage clear: could not remove partial archive: {e2}")
            await _restore(totals, today_days)  # the older days were never deleted
            raise
        # archive verified: now the older days can leave the live collection
        ids = [d["_id"] for d in old_days]
        for i in range(0, len(ids), 1000):
            await _col("usage_daily").delete_many({"_id": {"$in": ids[i : i + 1000]}})
        return cycle


async def _ensure_archive_index():
    global _ARCH_INDEXED
    if _ARCH_INDEXED:
        return
    try:
        await _col("usage_daily_archive").create_index([("cycle", 1), ("uid", 1)])
        _ARCH_INDEXED = True
    except Exception as e:
        LOGGER.error(f"Usage tracking (archive index): {e}")


async def list_cycles(limit=10):
    cur = _col("usage_cycles").find({}, {"rows": 0}).sort("_id", -1).limit(limit)
    return [d async for d in cur]


async def count_cycles():
    return await _col("usage_cycles").count_documents({})


async def get_cycle(n):
    return await _col("usage_cycles").find_one({"_id": n})


async def get_cycle_days(n, uid):
    await _ensure_archive_index()
    cur = _col("usage_daily_archive").find({"cycle": n, "uid": uid})
    return [d async for d in cur.sort("day", 1)]


def _cycle_title(c):
    label = (c.get("label") or "").strip()
    return f"#{c['_id']}" + (f" {escape(label)}" if label else "")


def render_cycles(cycles, total):
    if not cycles:
        return "<i>No previous stats yet. When you clear the stats, the old numbers are kept here.</i>"
    out = [f"🗂 <b>Previous stats</b> — {total} cycle(s), newest first"]
    for c in cycles:
        out.append(
            f"\n<b>{_cycle_title(c)}</b> · {c.get('start', '?')} → {c.get('end', '?')}\n"
            f"{c.get('users', 0)} users · {c.get('tasks', 0)} tasks · "
            f"↓ {_b(c.get('dl_bytes'))} · ↑ {_b(c.get('ul_bytes'))}"
        )
    if total > len(cycles):
        out.append(f"\n<i>Showing the latest {len(cycles)}.</i>")
    out.append("\n<i>/previousstats &lt;number&gt; for details · /previousstats &lt;number&gt; &lt;id|@user&gt; for one user</i>")
    return "\n".join(out)


def render_cycle(c, limit=15):
    rows = c.get("rows", [])
    names = {r["uid"]: r for r in rows}
    head = (
        f"🗂 <b>Cycle {_cycle_title(c)}</b> · {c.get('start', '?')} → {c.get('end', '?')}\n"
        f"Cleared {c.get('cleared_at', '?')}\n"
        f"{c.get('users', 0)} users · {c.get('tasks', 0)} tasks · "
        f"↓ {_b(c.get('dl_bytes'))} · ↑ {_b(c.get('ul_bytes'))}"
    )
    if c.get("clone_bytes"):
        head += f" · cloned {_b(c.get('clone_bytes'))}"
    return head + "\n" + _board(rows, names, limit) + (
        f"\n<i>Top {min(limit, len(rows))} of {len(rows)}. /previousstats {c['_id']} &lt;id|@user&gt; for one user.</i>"
        if len(rows) > limit
        else f"\n<i>/previousstats {c['_id']} &lt;id|@user&gt; for one user.</i>"
    )


def render_cycle_user(c, row, day_rows, limit=45):
    head = f"📊 <b>Cycle {_cycle_title(c)}</b> — {_label(row, row.get('uid'))} (<code>{row.get('uid')}</code>)"
    out = [
        head,
        f"{row.get('tasks', 0)} tasks · ↓ {_b(row.get('dl_bytes'))} · ↑ {_b(row.get('ul_bytes'))}"
        + (f" · cloned {_b(row.get('clone_bytes'))}" if row.get("clone_bytes") else ""),
    ]
    if day_rows:
        shown = day_rows[-limit:]
        table = [("Date", "Tasks", "Down", "Up")] + [
            (d["day"], str(d.get("tasks", 0)), _b(d.get("dl_bytes")), _b(d.get("ul_bytes"))) for d in shown
        ]
        out.append(_table(table))
        if len(day_rows) > limit:
            out.append(f"<i>Showing the last {limit} of {len(day_rows)} active days.</i>")
    else:
        out.append("<i>No daily rows stored for this user.</i>")
    return "\n".join(out)
