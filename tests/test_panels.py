"""Wall panels without Home Assistant: python3 -m unittest discover tests"""
import asyncio
import importlib.util
import sys
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "quint"
pkg = types.ModuleType("q"); pkg.__path__ = [str(ROOT)]; sys.modules["q"] = pkg
for n in ("const", "panels"):
    spec = importlib.util.spec_from_file_location(f"q.{n}", ROOT / f"{n}.py"); m = importlib.util.module_from_spec(spec); sys.modules[f"q.{n}"] = m; spec.loader.exec_module(m)
P = sys.modules["q.panels"]
TAB = "Mozilla/5.0 (Linux; Android 14; SM-X210 Build/UP1A; wv) Chrome/130 Safari/537.36 Home Assistant/2026.12.3"
USER = types.SimpleNamespace(id="u1", name="Panel")


class Mon(P.PanelMonitor):
    """The monitor with the parts that need Home Assistant replaced; `sent` has every command that went out."""

    def __init__(self, matches=()):
        hass = types.SimpleNamespace(states=types.SimpleNamespace(get=lambda e: None), async_create_task=lambda c: c.close())
        super().__init__(hass); self.sent, self.gone, self.m = [], [], list(matches); self._boot = time.time() - 999
    def app_matches(self, x, pid=""): return self.m if x.get("app") == "companion" else []
    async def notify(self, t, msg, data): self.sent.append((t, msg)); return ""
    def _signal(self, p): pass
    async def report(self, force=False): pass
    def _remove_entities(self, uid): self.gone.append(uid)
    def _rename_device(self, uid, name): pass


class Panels(unittest.IsolatedAsyncioTestCase):
    async def hi(self, m, pid, ua=TAB, **k): return await m.heartbeat(USER, {"pid": pid, "ua": ua, "sw": 800, **k})
    async def act(self, m, **k): return await m.action(k)

    async def test_new_screen_is_not_a_panel(self):
        m = Mon(); r = await self.hi(m, "a", name="Kitchen")
        self.assertFalse(r["panel"]); self.assertEqual(m.listing(), []); self.assertEqual(m.new_screens()[0]["sug"], "Kitchen")

    async def test_add_rename_remove_stays_removed(self):
        m = Mon(); await self.hi(m, "a", name="Kitchen"); self.assertTrue((await self.act(m, action="add", id="a", name="Hall"))["ok"])
        self.assertEqual((await self.hi(m, "a", name="Kitchen"))["name"], "Hall"); self.assertEqual(m.new_screens(), [])
        await self.act(m, action="rename", id="a", name="Landing"); self.assertEqual((await self.hi(m, "a", name="Kitchen"))["name"], "Landing")
        await self.act(m, action="forget", id="a"); self.assertEqual(m.gone, ["a"])
        self.assertFalse((await self.hi(m, "a", name="Landing"))["panel"]); self.assertEqual(m.listing(), [])

    async def test_names(self):
        m = Mon(); await self.hi(m, "a"); await self.hi(m, "b"); await self.act(m, action="add", id="a", name="Hall")
        for n in ("hall", "", "  "): self.assertFalse((await self.act(m, action="add", id="b", name=n))["ok"])

    async def test_replace_keeps_identity(self):
        m = Mon(); await self.hi(m, "a"); await self.act(m, action="add", id="a", name="Hall"); m._data["panels"]["a"]["heals_total"] = 7
        await self.hi(m, "b"); await self.act(m, action="replace", id="a", **{"with": "b"}); p = m.listing()
        self.assertEqual([(x["id"], x["uid"], x["name"], x["heals_total"]) for x in p], [("b", "a", "Hall", 7)]); self.assertFalse((await self.hi(m, "a"))["panel"])

    async def test_link_only_when_certain(self):
        one = {"notify": "mobile_app_t", "name": "T", "model": "SM-X210"}
        for matches, linked in (([one], "mobile_app_t"), ([one, {**one, "notify": "mobile_app_u"}], ""), ([{**one, "model": "Pixel"}], ""), ([], "")):
            m = Mon(matches); await self.hi(m, "a"); await self.act(m, action="add", id="a", name="Hall")
            self.assertEqual(m.listing()[0]["notify"], linked); self.assertEqual(bool(m.sent), bool(linked))
        m = Mon([one]); await self.hi(m, "a"); await self.act(m, action="add", id="a", name="Hall")
        self.assertFalse((await self.act(m, action="link", id="a", notify="mobile_app_somebody"))["ok"])

    async def test_number_goes_to_one_screen(self):
        m, a, b = Mon(), [], []; await self.hi(m, "a"); await self.hi(m, "b"); off = m.listen("a", a.append); m.listen("b", b.append)
        n = (await self.act(m, action="number", id="a"))["num"]; self.assertEqual((a[0]["n"], b), (n, [])); self.assertEqual({x["id"]: x["num"] for x in m.new_screens()}, {"a": n, "b": None})
        off(); self.assertFalse((await self.act(m, action="number", id="a"))["ok"]); self.assertFalse((await self.act(m, action="number", id="zz"))["ok"])

    async def test_limits_and_day(self):
        m = Mon()
        for i in range(40): await self.hi(m, f"d{i}")
        self.assertEqual(len(m._new), P.MAX_NEW); m._new["d39"]["at"] -= 90000; self.assertNotIn("d39", [x["id"] for x in m.new_screens()])
        m = Mon()
        for i in range(21): await self.hi(m, f"d{i}"); r = await self.act(m, action="add", id=f"d{i}", name=f"N{i}")
        self.assertFalse(r["ok"]); self.assertEqual(len(m.listing()), 20)

    async def test_kinds(self):
        K = P.detect_kind; self.assertEqual([K(TAB, 800), K(TAB, 360), K("iPhone", 390), K("Windows", 1080), K("x Android 14; K) Mobile", None)], ["tablet", "phone", "phone", "computer", "phone"])
        self.assertEqual([P.detect_model(TAB), P.detect_model("(Linux; Android 10; K) x")], ["SM-X210", ""])

    async def test_settings(self):
        one = {"notify": "mobile_app_t", "name": "T", "model": "SM-X210"}; m = Mon([one]); m.hm = "12:00"; m._hm = lambda: m.hm
        await self.hi(m, "a"); await self.act(m, action="add", id="a", name="Hall"); p = m._data["panels"]["a"]
        self.assertEqual([x[1] for x in m.sent], ["command_persistent_connection", "command_screen_on", "command_screen_off_timeout", "command_webview", "command_screen_on", "command_webview"])
        m.sent.clear(); await m._tick(); self.assertEqual(m.sent, [], "nothing is changed until it is switched on")
        got = []; m.listen("a", got.append); await self.act(m, action="set", id="a", set={"side": True, "auto": True, "day": 70, "night": 0, "from": "23:00", "to": "25:00"})
        self.assertEqual(p["set"], {"side": True, "auto": True, "day": 70, "night": 1, "from": "23:00", "to": "07:00"}); self.assertEqual(got[-1], {"do": "side", "on": True})
        B = lambda: [x[1] for x in m.sent].count("command_screen_brightness_level")
        self.assertEqual(B(), 1); await m._tick(); self.assertEqual(B(), 1, "once"); m.hm = "23:30"; await m._tick(); self.assertEqual(B(), 2); m.hm = "07:00"; await m._tick(); self.assertEqual(B(), 3)
        self.assertTrue((await self.hi(m, "a"))["side"]); p["outage"] = True; await self.hi(m, "a"); await m._tick(); self.assertEqual(B(), 4, "again after the tablet was away")
        async def no(t, msg, data): m.sent.append((t, msg)); return "no permission"
        m.notify = no; m.hm = "23:30"; m.sent.clear(); await m._tick(); await m._tick(); self.assertEqual(len(m.sent), 1, "a refusal is not repeated every minute"); self.assertEqual(m.listing()[0]["seterr"], "no permission")
        p["tried"] -= 400; await m._tick(); self.assertEqual(len(m.sent), 2)
        await self.hi(m, "b"); await self.act(m, action="add", id="b", name="Two"); await self.act(m, action="set", id="a", set=p["set"], all=True); self.assertTrue(m._data["panels"]["b"]["set"]["side"])

    def test_level(self):
        s = P.clean_settings({"day": 80, "night": 10, "from": "22:00", "to": "07:00"})
        self.assertEqual([P.level_at(s, t) for t in ("21:59", "22:00", "03:00", "06:59", "07:00")], [80, 10, 10, 10, 80])
        s.update({"from": "01:00", "to": "05:00"}); self.assertEqual([P.level_at(s, t) for t in ("00:59", "01:00", "05:00")], [80, 10, 80])
        s["to"] = "01:00"; self.assertEqual(P.level_at(s, "01:00"), 80)

    async def test_only_panels_are_watched(self):
        m = Mon([{"notify": "mobile_app_t", "name": "T", "model": "SM-X210"}]); await self.hi(m, "a"); m._new["a"]["at"] -= 4000; await m._tick(); self.assertEqual(m.sent, [])
        await self.hi(m, "a"); await self.act(m, action="add", id="a", name="Hall"); m.sent.clear(); m._data["panels"]["a"]["pg"] -= 400; m._data["panels"]["a"]["healed"] = 0
        await m._tick(); self.assertEqual([x[1] for x in m.sent], ["command_screen_on", "command_webview"]); self.assertEqual(m.listing()[0]["status"], "offline")


if __name__ == "__main__":
    unittest.main()
