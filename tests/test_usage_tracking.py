#!/usr/bin/env python3
"""Unit tests for usage tracking (bot/helper/ext_utils/usage_tracker.py and
bot/modules/usage.py). The real files are loaded; Telegram, MongoDB and the rest
of the bot are replaced by small stand-ins.

Run from the project root:
    python3 -m unittest tests.test_usage_tracking -v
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


def _match(d, f):
    for k, v in f.items():
        if isinstance(v, dict):
            if "$gte" in v and not d.get(k) >= v["$gte"]:
                return False
            if "$in" in v and d.get(k) not in v["$in"]:
                return False
        elif d.get(k) != v:
            return False
    return True


class Col:
    def __init__(self):
        self.docs, self.fail = {}, False

    async def update_one(self, flt, upd, upsert=False):
        if self.fail:
            raise RuntimeError("mongo down")
        _id = flt["_id"]
        new = _id not in self.docs
        doc = self.docs.setdefault(_id, {"_id": _id}) if upsert else self.docs[_id]
        if new:
            doc.update(upd.get("$setOnInsert", {}))
        for k, v in upd.get("$inc", {}).items():
            doc[k] = doc.get(k, 0) + v
        doc.update(upd.get("$set", {}))

    async def find_one(self, flt):
        for d in self.docs.values():
            if _match(d, flt):
                return copy.deepcopy(d)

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


class _Filter:
    """Stand-in for a pyrogram filter: supports & like the real ones."""

    def __init__(self, name):
        self.name = name

    def __and__(self, other):
        return _Filter(f"{self.name}&{other.name}")


class _ButtonMaker:
    def __init__(self):
        self.items = []

    def ibutton(self, text, data):
        self.items.append((text, data))

    def build_menu(self, n):
        return list(self.items)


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


class Env:
    """Fresh stand-ins + freshly loaded real modules for every test."""

    def __init__(self):
        self.db = FakeDB()
        self.log = _Log()
        self.cfg = {"TIMEZONE": "Asia/Kolkata", "DISABLE_USAGE_TRACKING": False}
        self.sent = []
        self.handlers = []
        env = self

        class DbManger:
            @property
            def db(self_inner):
                return env.db if env.db_ok else None

        self.db_ok = True
        bot_pkg = _stub(
            "bot", LOGGER=self.log, DATABASE_URL="mongodb://stub", bot_id="42",
            config_dict=self.cfg, bot=types.SimpleNamespace(add_handler=self.handlers.append),
        )
        bot_pkg.__path__ = []
        _stub("bot.helper"); _stub("bot.helper.ext_utils"); _stub("bot.helper.telegram_helper")
        _stub("bot.helper.ext_utils.bot_utils", get_readable_file_size=_human, new_task=lambda f: f)
        _stub("bot.helper.ext_utils.db_handler", DbManger=DbManger)
        _stub("pytz", timezone=ZoneInfo)

        async def sendMessage(message, text, *a, **k):
            env.sent.append(text)

        _stub("bot.helper.telegram_helper.message_utils", sendMessage=sendMessage)
        _stub("bot.helper.telegram_helper.button_build", ButtonMaker=_ButtonMaker)
        _stub("bot.helper.telegram_helper.bot_commands", BotCommands=types.SimpleNamespace(UsageCommand=["usage", "usg"], ClearUsageCommand=["clearusage", "cusg"], PreviousStatsCommand=["previousstats", "pstats"]))
        _stub("bot.helper.telegram_helper.filters", CustomFilters=types.SimpleNamespace(sudo=_Filter("sudo")))
        _stub("pyrogram")
        _stub("pyrogram.handlers", MessageHandler=lambda cb, filters=None: ("handler", cb, filters))
        _stub("pyrogram.filters", command=lambda c: _Filter(f"command:{c}"))
        self.ut = _load("bot.helper.ext_utils.usage_tracker", "bot/helper/ext_utils/usage_tracker.py")
        sys.modules["bot.helper.ext_utils"].usage_tracker = self.ut
        self.usage = _load("bot.modules.usage", "bot/modules/usage.py")


def _user(uid, first, un=None, last=None):
    return types.SimpleNamespace(id=uid, first_name=first, last_name=last, username=un)


def _listener(uid, first, un=None, clone=False):
    return types.SimpleNamespace(message=types.SimpleNamespace(from_user=_user(uid, first, un)), isClone=clone)


class _Msg:
    def __init__(self, text, reply_uid=None):
        self.from_user = _user(1, "Owner")
        self.command = text.split()
        self.reply_to_message = types.SimpleNamespace(from_user=_user(reply_uid, "x")) if reply_uid else None


run = asyncio.run


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.ut = self.e.ut
        self.day = self.ut.today()

    def _task(self, uid, name, size, un=None, clone=False):
        l = _listener(uid, name, un, clone)
        run(self.ut.track_task(l))
        if not clone:
            run(self.ut.track_download(l, size))
        run(self.ut.track_upload(l, size))
        return l

    def daily(self, uid):
        return self.e.db.usage_daily["42"].docs.get(f"{uid}:{self.day}")

    def total(self, uid):
        return self.e.db.usage_total["42"].docs.get(uid)

    def test_one_task_is_counted(self):
        self._task(111, "Alice", 10 * GB, "alice_x")
        d, t = self.daily(111), self.total(111)
        self.assertEqual((d["tasks"], d["dl_bytes"], d["ul_bytes"]), (1, 10 * GB, 10 * GB))
        self.assertEqual((t["name"], t["username"], t["uname"], t["first"]), ("Alice", "alice_x", "alice_x", self.day))

    def test_same_task_not_double_counted(self):
        l = self._task(111, "Alice", 10 * GB)
        run(self.ut.track_task(l)); run(self.ut.track_download(l, 10 * GB)); run(self.ut.track_upload(l, 10 * GB))
        self.assertEqual(self.daily(111)["tasks"], 1)
        self.assertEqual(self.total(111)["dl_bytes"], 10 * GB)

    def test_two_tasks_accumulate(self):
        self._task(111, "Alice", 10 * GB)
        self._task(111, "Alice", 5 * GB)
        d = self.daily(111)
        self.assertEqual((d["tasks"], d["dl_bytes"], d["ul_bytes"]), (2, 15 * GB, 15 * GB))

    def test_clone_has_its_own_counter(self):
        self._task(222, "Bob", 7 * GB, clone=True)
        t = self.total(222)
        self.assertEqual(t["clone_bytes"], 7 * GB)
        self.assertNotIn("ul_bytes", t)

    def test_zero_or_bad_size_is_ignored(self):
        l = _listener(5, "Z")
        run(self.ut.track_download(l, 0)); run(self.ut.track_upload(l, None)); run(self.ut.track_upload(l, "abc"))
        self.assertIsNone(self.total(5))

    def test_anonymous_sender_skipped(self):
        l = types.SimpleNamespace(message=types.SimpleNamespace(from_user=None), isClone=False)
        run(self.ut.track_task(l))
        self.assertEqual(self.e.db.usage_total["42"].docs, {})

    def test_disabled_switch(self):
        self.e.cfg["DISABLE_USAGE_TRACKING"] = True
        self._task(333, "Zed", GB)
        self.assertIsNone(self.total(333))

    def test_no_database(self):
        self.e.db_ok = False
        self._task(334, "Y", GB)
        self.assertEqual(self.e.db.usage_total["42"].docs, {})

    def test_database_error_never_raises(self):
        self.e.db.usage_daily["42"].fail = True
        self._task(335, "X", GB)
        self.assertTrue(any("mongo down" in m for m in self.e.log.errors))

    def test_reports(self):
        self._task(111, "Alice", 10 * GB, "alice_x")
        self._task(222, "Bob", 4 * GB, "bobby")
        past = {"_id": "111:2026-11-30", "uid": 111, "day": "2026-11-30", "tasks": 4, "dl_bytes": 20 * GB, "ul_bytes": 18 * GB}
        self.e.db.usage_daily["42"].docs[past["_id"]] = past
        info = run(self.ut.get_user_total(111))
        rows = run(self.ut.get_user_days(111, "2026-11-29"))
        text = self.ut.render_user(info, 111, rows, 7, self.day)
        table = text[text.index("<pre>"):]
        self.assertLess(table.index(self.day), table.index("2026-11-30"))
        self.assertEqual(run(self.ut.get_user_total(None, "@Alice_X"))["_id"], 111)
        self.assertIsNone(run(self.ut.get_user_total(999)))
        overview = self.ut.render_overview(self.day, run(self.ut.get_day(self.day)), {}, run(self.ut.get_all_totals()))
        self.assertIn("Alice", overview); self.assertIn("Bob", overview)
        self.assertIn("No data yet", self.ut.render_day("2000-01-01", [], {}))

    def test_names_are_escaped(self):
        self._task(444, "<b>Evil</b> & Co", GB)
        out = self.ut.render_overview(self.day, run(self.ut.get_day(self.day)), {}, run(self.ut.get_all_totals()))
        self.assertIn("&lt;b&gt;Evil", out); self.assertNotIn("<b>Evil", out)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.ut = self.e.ut
        for uid, name, un, sz in ((111, "Alice", "alice_x", 10), (222, "Bob", "bobby", 4)):
            l = _listener(uid, name, un)
            run(self.ut.track_task(l)); run(self.ut.track_download(l, sz * GB)); run(self.ut.track_upload(l, sz * GB))

    def go(self, text, reply_uid=None):
        self.e.sent.clear()
        run(self.e.usage.usage_stats(None, _Msg(text, reply_uid)))
        return "\n".join(self.e.sent)

    def test_handler_registered_for_sudo_only(self):
        kind, cb, flt = self.e.handlers[0]
        self.assertEqual(cb, self.e.usage.usage_stats)
        self.assertEqual(flt.name, "command:['usage', 'usg']&sudo")
        self.assertEqual(len(self.e.handlers), 3)

    def test_parse(self):
        P = self.e.usage._parse
        self.assertEqual(P(_Msg("/usage")), (None, None, None, 7))
        self.assertEqual(P(_Msg("/usage 111222333 14")), (111222333, None, None, 14))
        self.assertEqual(P(_Msg("/usage @Alice_X")), (None, "@Alice_X", None, 7))
        self.assertEqual(P(_Msg("/usage 2026-12-01")), (None, None, "2026-12-01", 7))
        self.assertEqual(P(_Msg("/usage today"))[2], self.ut.today())
        self.assertEqual(P(_Msg("/usage", 555))[0], 555)
        self.assertEqual(P(_Msg("/usage 99"))[3], 7)

    def test_flows(self):
        self.assertIn("All time", self.go("/usage"))
        self.assertIn("Usage</b> — Alice", self.go("/usage @alice_x"))
        self.assertIn("Usage</b> — Bob", self.go("/usage", reply_uid=222))
        r = self.go("/usage today"); self.assertTrue("Alice" in r and "Bob" in r)
        self.assertIn("No usage recorded", self.go("/usage @nobody"))
        self.assertIn("Usage tracking", self.go("/usage help"))

    def test_disabled_and_no_database(self):
        self.e.cfg["DISABLE_USAGE_TRACKING"] = True
        self.assertIn("disabled", self.go("/usage"))
        self.e.cfg["DISABLE_USAGE_TRACKING"] = False
        self.e.usage.DATABASE_URL = ""
        self.assertIn("DATABASE_URL", self.go("/usage"))


if __name__ == "__main__":
    unittest.main()
