#!/usr/bin/env python3
"""Tests for clearing usage stats and reading previous cycles
(/clearusage, /previousstats). Real files are loaded; Telegram and MongoDB are
replaced by small stand-ins.

Run from the project root:
    python3 -m unittest tests.test_usage_archive -v
"""
import asyncio
import copy
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("USAGE_ROOT") or Path(__file__).resolve().parent.parent)
GB = 1024**3


# ----------------------------------------------------------- fake Mongo (motor-like)
def _match(d, f):
    for k, v in f.items():
        if isinstance(v, dict):
            val = d.get(k)
            if "$gte" in v and not (val is not None and val >= v["$gte"]):
                return False
            if "$lt" in v and not (val is not None and val < v["$lt"]):
                return False
            if "$in" in v and val not in v["$in"]:
                return False
        elif d.get(k) != v:
            return False
    return True


class Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction):
        self.docs = sorted(self.docs, key=lambda d: d.get(key), reverse=direction == -1)
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    def __aiter__(self):
        async def gen():
            for d in self.docs:
                yield copy.deepcopy(d)
        return gen()


class Col:
    def __init__(self):
        self.docs = {}
        self.fail_insert_many = False
        self.fail_count = False
        self.before_insert_many = None

    async def update_one(self, flt, upd, upsert=False):
        _id = flt["_id"]
        new = _id not in self.docs
        if new and not upsert:
            return
        doc = self.docs.setdefault(_id, {"_id": _id})
        if new:
            doc.update(upd.get("$setOnInsert", {}))
        for k, v in upd.get("$inc", {}).items():
            doc[k] = doc.get(k, 0) + v
        for k, v in upd.get("$min", {}).items():
            doc[k] = v if k not in doc or not doc[k] else min(doc[k], v)
        for k, v in upd.get("$max", {}).items():
            doc[k] = v if k not in doc or not doc[k] else max(doc[k], v)
        doc.update(upd.get("$set", {}))

    async def find_one(self, flt):
        for d in self.docs.values():
            if _match(d, flt):
                return copy.deepcopy(d)

    async def find_one_and_delete(self, flt):
        for k, d in list(self.docs.items()):
            if _match(d, flt):
                del self.docs[k]
                return d

    def find(self, flt, proj=None):
        out = []
        for d in self.docs.values():
            if _match(d, flt):
                d = copy.deepcopy(d)
                for k, v in (proj or {}).items():
                    if v == 0:
                        d.pop(k, None)
                out.append(d)
        return Cursor(out)

    async def insert_one(self, doc):
        self.docs[doc["_id"]] = copy.deepcopy(doc)

    async def insert_many(self, docs, ordered=True):
        if self.before_insert_many:
            await self.before_insert_many()
        if self.fail_insert_many:
            raise RuntimeError("insert_many failed")
        for d in docs:
            self.docs[d["_id"]] = copy.deepcopy(d)

    async def delete_one(self, flt):
        for k, d in list(self.docs.items()):
            if _match(d, flt):
                del self.docs[k]
                return

    async def delete_many(self, flt):
        for k, d in list(self.docs.items()):
            if _match(d, flt):
                del self.docs[k]

    async def count_documents(self, flt):
        if self.fail_count:
            return -1
        return sum(1 for d in self.docs.values() if _match(d, flt))

    async def create_index(self, *a, **k):
        pass


class Part(dict):
    def __missing__(self, key):
        self[key] = Col()
        return self[key]


class FakeDB:
    def __init__(self):
        self.c = {}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self.c.setdefault(name, Part())


# ----------------------------------------------------------- stand-ins and loading
class _Filter:
    def __init__(self, name):
        self.name = name

    def __and__(self, other):
        return _Filter(f"{self.name}&{other.name}")


def _stub(name, **attrs):
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    return mod


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class _Log:
    def __init__(self):
        self.errors = []

    def error(self, msg, *a, **k):
        self.errors.append(str(msg))

    info = warning = error


def _human(n):
    if not n:
        return "0B"
    i = 0
    while n >= 1024 and i < 4:
        n /= 1024
        i += 1
    return f"{n:.2f}{['B', 'KB', 'MB', 'GB', 'TB'][i]}"


class FakeButtonMaker:
    """Stand-in for ButtonMaker: remembers (text, callback data)."""

    def __init__(self):
        self.items = []

    def data_button(self, text, data, position=None, style=None):
        self.items.append((text, data))

    ibutton = data_button

    def build_menu(self, n):
        return list(self.items)


class _Cfg(dict):
    """config_dict for the older repos, Config object for wzv3: both work."""

    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k)

    def __setattr__(self, k, v):
        self[k] = v


WZ = (ROOT / "bot/core/config_manager.py").exists()   # True for the wzv3 layout


def _pkg(name):
    mod = types.ModuleType(name)
    mod.__path__ = []
    sys.modules[name] = mod
    return mod


class Env:
    def __init__(self):
        self.db = FakeDB()
        self.log = _Log()
        self.cfg = _Cfg(TIMEZONE="Asia/Kolkata", DISABLE_USAGE_TRACKING=False)
        self.sent, self.handlers = [], []
        env = self

        self.buttons = []

        async def send(message, text, buttons=None, *a, **k):
            env.sent.append(text)
            env.buttons.append(buttons)

        _stub("pytz", timezone=ZoneInfo)
        _stub("bot.helper.telegram_helper.button_build", ButtonMaker=FakeButtonMaker) if False else None
        if WZ:
            self.database = types.SimpleNamespace(_return=False, db=self.db)
            bot_pkg = _pkg("bot"); bot_pkg.LOGGER = self.log
            _pkg("bot.core"); _stub("bot.core.config_manager", Config=self.cfg)
            _pkg("bot.helper"); _pkg("bot.helper.ext_utils"); _pkg("bot.helper.telegram_helper"); _pkg("bot.modules")
            _stub("bot.helper.ext_utils.db_handler", database=self.database, _part=lambda: "42")
            _stub("bot.helper.ext_utils.status_utils", get_readable_file_size=_human)
            _stub("bot.helper.ext_utils.bot_utils", new_task=lambda f: f)
            _stub("bot.helper.telegram_helper.message_utils", send_message=send)
        else:
            class DbManger:
                @property
                def db(self_inner):
                    return env.db

            bot_pkg = _stub("bot", LOGGER=self.log, DATABASE_URL="mongodb://stub", bot_id="42",
                            config_dict=self.cfg, bot=types.SimpleNamespace(add_handler=self.handlers.append))
            bot_pkg.__path__ = []
            _stub("bot.helper"); _stub("bot.helper.ext_utils"); _stub("bot.helper.telegram_helper")
            _stub("bot.helper.ext_utils.bot_utils", get_readable_file_size=_human, new_task=lambda f: f)
            _stub("bot.helper.ext_utils.db_handler", DbManger=DbManger)
            _stub("bot.helper.telegram_helper.message_utils", sendMessage=send)
            _stub("bot.helper.telegram_helper.bot_commands", BotCommands=types.SimpleNamespace(
                UsageCommand=["usage", "usg"], ClearUsageCommand=["clearusage", "cusg"], PreviousStatsCommand=["previousstats", "pstats"]))
            _stub("bot.helper.telegram_helper.filters", CustomFilters=types.SimpleNamespace(sudo=_Filter("sudo")))
            _stub("pyrogram")
            _stub("pyrogram.handlers", MessageHandler=lambda cb, filters=None: (cb, filters))
            _stub("pyrogram.filters", command=lambda c: _Filter(f"command:{c}"))
        _stub("bot.helper.telegram_helper.button_build", ButtonMaker=FakeButtonMaker)
        if WZ:
            _stub("pyrogram"); _stub("pyrogram.enums", ButtonStyle=types.SimpleNamespace(DANGER="danger"))
        self.ut = _load("bot.helper.ext_utils.usage_tracker", "bot/helper/ext_utils/usage_tracker.py")
        sys.modules["bot.helper.ext_utils"].usage_tracker = self.ut
        self.usage = _load("bot.modules.usage", "bot/modules/usage.py")

    def no_db(self):
        if WZ:
            self.database._return = True
        else:
            self.usage.DATABASE_URL = ""


def _user(uid, first, un=None):
    return types.SimpleNamespace(id=uid, first_name=first, last_name=None, username=un)


def _listener(uid, first, un=None, clone=False):
    return types.SimpleNamespace(
        message=types.SimpleNamespace(from_user=_user(uid, first, un)),
        isClone=clone, is_clone=clone, is_tg_clone=False, user_id=uid, size=0,
    )


def _dl(ut, listener, size):
    """track_download: wzv3 reads listener.size, the older repos take the size."""
    if WZ:
        listener.size = size
        return ut.track_download(listener)
    return ut.track_download(listener, size)


def _ul(ut, listener, size):
    if WZ:
        listener.size = size
        return ut.track_upload(listener)
    return ut.track_upload(listener, size)


class _Msg:
    def __init__(self, text, uid=1, reply_uid=None):
        self.command = text.split()
        self.from_user = _user(uid, "Owner")
        self.reply_to_message = types.SimpleNamespace(from_user=_user(reply_uid, "x")) if reply_uid else None


run = asyncio.run


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.ut = self.e.ut
        self.day = self.ut.today()

    def col(self, name):
        return self.e.db.__getattr__(name)["42"].docs

    def task(self, uid, name, size, un=None, clone=False):
        l = _listener(uid, name, un, clone)
        run(self.ut.track_task(l))
        if not clone:
            run(_dl(self.ut, l, size))
        run(_ul(self.ut, l, size))

    def old_day(self, uid, day, tasks, dl, ul):
        self.col("usage_daily")[f"{uid}:{day}"] = {"_id": f"{uid}:{day}", "uid": uid, "day": day, "tasks": tasks, "dl_bytes": dl * GB, "ul_bytes": ul * GB}

    def seed(self):
        self.task(111, "Alice", 10 * GB, "alice_x")
        self.task(222, "Bob", 4 * GB, "bobby")
        self.old_day(111, "2026-11-30", 4, 20, 18)
        self.old_day(222, "2026-11-30", 2, 3, 3)
        t = self.col("usage_total")
        t[111].update(tasks=5, dl_bytes=30 * GB, ul_bytes=28 * GB, first="2026-11-30")
        t[222].update(tasks=3, dl_bytes=7 * GB, ul_bytes=7 * GB, first="2026-11-30")

    # ---- clearing
    def test_snapshot(self):
        self.assertIsNone(run(self.ut.snapshot()))
        self.seed()
        s = run(self.ut.snapshot())
        self.assertEqual((s["cycle"], s["users"], s["tasks"]), (1, 2, 8))
        self.assertEqual((s["dl_bytes"], s["start"]), (37 * GB, "2026-11-30"))

    def test_clear_archives_everything_and_starts_from_zero(self):
        self.seed()
        c = run(self.ut.clear_usage(1, "  December cycle  "))
        self.assertEqual((c["_id"], c["label"], c["users"], c["tasks"]), (1, "December cycle", 2, 8))
        self.assertEqual(self.col("usage_total"), {})
        self.assertEqual(self.col("usage_daily"), {})
        arch = self.col("usage_daily_archive")
        self.assertEqual(len(arch), 4)
        self.assertTrue(all(k.startswith("1:") and v["cycle"] == 1 for k, v in arch.items()))
        stored = self.col("usage_cycles")[1]
        self.assertEqual([r["uid"] for r in stored["rows"]], [111, 222])          # biggest first
        self.assertEqual((stored["start"], stored["end"]), ("2026-11-30", self.day))
        self.assertEqual(stored["cleared_by"], 1)

    def test_nothing_to_clear(self):
        self.assertIsNone(run(self.ut.clear_usage(1)))
        self.assertEqual(self.col("usage_cycles"), {})

    def test_new_numbers_start_fresh_and_cycles_count_up(self):
        self.seed(); run(self.ut.clear_usage(1))
        self.task(333, "Cara", 2 * GB)
        self.assertEqual(self.col("usage_total")[333]["tasks"], 1)
        self.assertNotIn(111, self.col("usage_total"))
        info = run(self.ut.current_cycle_info(run(self.ut.get_all_totals())))
        self.assertEqual(info, (2, self.day))
        c2 = run(self.ut.clear_usage(1))
        self.assertEqual(c2["_id"], 2)
        self.assertEqual([c["_id"] for c in run(self.ut.list_cycles(10))], [2, 1])
        self.assertEqual(run(self.ut.count_cycles()), 2)

    def test_old_cycle_is_readable(self):
        self.seed(); run(self.ut.clear_usage(1, "Dec"))
        c = run(self.ut.get_cycle(1))
        days = run(self.ut.get_cycle_days(1, 111))
        self.assertEqual([d["day"] for d in days], ["2026-11-30", self.day])
        text = self.ut.render_cycle_user(c, c["rows"][0], days)
        self.assertIn("Alice", text); self.assertIn("2026-11-30", text)
        self.assertIn("Alice", self.ut.render_cycle(c))
        listing = self.ut.render_cycles(run(self.ut.list_cycles(10)), 1)
        self.assertIn("#1 Dec", listing); self.assertIn("2026-11-30", listing)
        self.assertIn("No previous stats", self.ut.render_cycles([], 0))
        self.assertIn("&lt;", self.ut._cycle_title({"_id": 3, "label": "<b>x</b>"}))

    def test_many_days_are_archived_in_chunks(self):
        self.seed()
        for i in range(2500):
            self.old_day(5000 + i, "2026-11-20", 1, 1, 1)
        c = run(self.ut.clear_usage(1))
        self.assertEqual(c["days"], 2504)
        self.assertEqual(len(self.col("usage_daily_archive")), 2504)
        self.assertEqual(self.col("usage_daily"), {})

    # ---- failures never lose data
    def test_archive_failure_restores_live_stats(self):
        self.seed()
        before_t = copy.deepcopy(self.col("usage_total")); before_d = copy.deepcopy(self.col("usage_daily"))
        self.e.db.usage_daily_archive["42"].fail_insert_many = True
        with self.assertRaises(RuntimeError):
            run(self.ut.clear_usage(1))
        self.assertEqual(self.col("usage_total"), before_t)
        self.assertEqual(self.col("usage_daily"), before_d)
        self.assertEqual(self.col("usage_cycles"), {})                 # no ghost cycle
        self.assertEqual(self.col("usage_daily_archive"), {})

    def test_count_mismatch_is_treated_as_failure(self):
        self.seed()
        before_t = copy.deepcopy(self.col("usage_total"))
        self.e.db.usage_daily_archive["42"].fail_count = True
        with self.assertRaises(RuntimeError):
            run(self.ut.clear_usage(1))
        self.assertEqual(self.col("usage_total"), before_t)
        self.assertEqual(self.col("usage_cycles"), {})

    def test_write_during_failed_clear_is_merged_not_lost(self):
        self.seed()
        col = self.e.db.usage_daily_archive["42"]
        async def late_task():
            l = _listener(111, "Alice", "alice_x", 6 * GB)
            await self.ut.track_task(l); await _dl(self.ut, l, 6 * GB); await _ul(self.ut, l, 6 * GB)
            raise RuntimeError("archive down")
        col.before_insert_many = late_task
        with self.assertRaises(RuntimeError):
            run(self.ut.clear_usage(1))
        t = self.col("usage_total")[111]
        self.assertEqual(t["tasks"], 6)                       # 5 before + 1 written during the clear
        self.assertEqual(t["dl_bytes"], 36 * GB)
        self.assertEqual(t["first"], "2026-11-30")
        d = self.col("usage_daily")[f"111:{self.day}"]
        self.assertEqual(d["tasks"], 2)                       # today's task + the late one


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.ut = self.e.ut
        for uid, name, un, sz in ((111, "Alice", "alice_x", 10), (222, "Bob", "bobby", 4)):
            l = _listener(uid, name, un)
            run(self.ut.track_task(l)); run(_dl(self.ut, l, sz * GB)); run(_ul(self.ut, l, sz * GB))

    def go(self, text, uid=1, reply_uid=None, cmd="clear"):
        self.e.sent.clear()
        fn = self.e.usage.clear_usage_cmd if cmd == "clear" else self.e.usage.previous_stats if cmd == "prev" else self.e.usage.usage_stats
        run(fn(None, _Msg(text, uid, reply_uid)))
        return "\n".join(self.e.sent)

    def test_handlers_registered_for_sudo(self):
        if WZ:
            self.skipTest("wzv3 registers handlers in bot/core/handlers.py")
        names = [(cb.__name__, f.name) for cb, f in self.e.handlers]
        self.assertIn(("clear_usage_cmd", "command:['clearusage', 'cusg']&sudo"), names)
        self.assertIn(("previous_stats", "command:['previousstats', 'pstats']&sudo"), names)
        self.assertIn(("usage_stats", "command:['usage', 'usg']&sudo"), names)

    def test_clear_needs_confirmation_first(self):
        r = self.go("/clearusage1")
        self.assertIn("Clear usage stats?", r); self.assertIn("cycle #1", r); self.assertIn("/clearusage1 confirm", r)
        self.assertEqual(len(self.e.db.usage_total["42"].docs), 2)       # nothing cleared yet

    def test_confirm_without_request_does_nothing(self):
        self.assertIn("Nothing to confirm", self.go("/clearusage confirm"))
        self.assertEqual(len(self.e.db.usage_total["42"].docs), 2)

    def test_full_flow_with_label(self):
        self.go("/clearusage"); r = self.go("/clearusage confirm December cycle")
        self.assertIn("archived", r); self.assertIn("December cycle", r); self.assertIn("/previousstats 1", r)
        self.assertEqual(self.e.db.usage_total["42"].docs, {})
        self.assertIn("No data yet", self.go("/usage", cmd="usage"))
        self.assertIn("Cycle #2", self.go("/usage", cmd="usage"))
        self.assertIn("There are no stats to clear", self.go("/clearusage"))

    def test_confirmation_expires_and_is_per_user(self):
        self.go("/clearusage", uid=1)
        self.assertIn("Nothing to confirm", self.go("/clearusage confirm", uid=2))      # other sudo cannot confirm
        real = self.e.usage.time
        self.e.usage.time = lambda: real() + 500
        try:
            self.assertIn("took too long", self.go("/clearusage confirm", uid=1))
        finally:
            self.e.usage.time = real
        self.assertEqual(len(self.e.db.usage_total["42"].docs), 2)

    def test_confirmation_is_single_use(self):
        self.go("/clearusage"); self.go("/clearusage confirm")
        self.go("/clearusage"); self.assertIn("no stats to clear", self.go("/clearusage"))

    def test_clear_failure_reports_and_keeps_numbers(self):
        self.go("/clearusage")
        self.e.db.usage_daily_archive["42"].fail_insert_many = True
        r = self.go("/clearusage confirm")
        self.assertIn("unchanged", r)
        self.assertEqual(len(self.e.db.usage_total["42"].docs), 2)

    def test_previousstats_views(self):
        self.assertIn("No previous stats", self.go("/previousstats", cmd="prev"))
        self.go("/clearusage"); self.go("/clearusage confirm Dec")
        self.assertIn("#1 Dec", self.go("/previousstats", cmd="prev"))
        self.assertIn("Alice", self.go("/previousstats 1", cmd="prev"))
        self.assertIn("Cycle #1 Dec</b> — Alice", self.go("/previousstats 1 111", cmd="prev"))
        self.assertIn("Cycle #1 Dec</b> — Bob", self.go("/previousstats 1 @Bobby", cmd="prev"))
        self.assertIn("— Bob", self.go("/previousstats 1", reply_uid=222, cmd="prev"))
        self.assertIn("no usage in cycle #1", self.go("/previousstats 1 999", cmd="prev"))
        self.assertIn("There is no cycle #9", self.go("/previousstats 9", cmd="prev"))
        self.assertIn("list of cleared cycles", self.go("/previousstats abc", cmd="prev"))

    def test_disabled_and_no_database(self):
        self.e.cfg["DISABLE_USAGE_TRACKING"] = True
        self.assertIn("disabled", self.go("/clearusage")); self.assertIn("disabled", self.go("/previousstats", cmd="prev"))
        self.e.cfg["DISABLE_USAGE_TRACKING"] = False
        self.e.no_db()
        self.assertIn("DATABASE_URL", self.go("/clearusage")); self.assertIn("DATABASE_URL", self.go("/previousstats", cmd="prev"))

    def test_every_reply_has_the_close_button(self):
        import re as _re
        flows = [
            ("/usage", "usage"), ("/usage help", "usage"), ("/usage 111", "usage"), ("/usage @alice_x", "usage"),
            ("/usage today", "usage"), ("/usage @nobody", "usage"),
            ("/clearusage", "clear"), ("/clearusage confirm", "clear"), ("/clearusage confirm x", "clear"), ("/clearusage", "clear"),
            ("/previousstats", "prev"), ("/previousstats 1", "prev"), ("/previousstats 1 111", "prev"), ("/previousstats 9", "prev"),
            ("/previousstats abc", "prev"),
        ]
        for text, kind in flows:
            self.e.buttons.clear()
            self.go(text, cmd=kind)
            self.assertTrue(self.e.buttons, f"no reply for {text}")
            for markup in self.e.buttons:
                self.assertEqual(len(markup), 1, text)
                label, data = markup[0]
                self.assertEqual(label, "Close", text)
                self.assertRegex(data, r"^(stats|wzmlx|kpsmlx) 1 close$", text)
        # the problem messages carry it too
        self.e.cfg["DISABLE_USAGE_TRACKING"] = True
        self.e.buttons.clear(); self.go("/usage", cmd="usage")
        self.assertEqual(self.e.buttons[0][0][0], "Close")

    def test_usage_help_mentions_new_commands(self):
        r = self.go("/usage help", cmd="usage")
        self.assertIn("/clearusage", r); self.assertIn("/previousstats", r)


if __name__ == "__main__":
    unittest.main()
