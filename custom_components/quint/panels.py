"""Wall panels: every wall screen reports to Home Assistant, Home Assistant brings a quiet one back, and the status of
all panels goes to the Quinteca portal, so Quinteca knows a screen is offline before the client does.

One monitor for every panel. Only the part that sends commands differs, and there are two senders:

* QuintecaSender: the Quinteca Android app. Commands wait in a queue and the app takes them with its next
  heartbeat (and over its own connection), then confirms them. Only a fixed list of commands exists.
* CompanionSender: the Home Assistant Companion app. Commands go out as notification commands (high priority, ttl 0).

Every device that has Intellect open says hello and is kept in a short list of new screens. It becomes a wall panel only
when an admin adds it (Settings, Wall panels). A new screen is nothing else: no alerts, no self-heal, no entities, and it is
never sent to the portal. The name of a panel lives here, never on the device, so a device cannot name or add itself.
Panel control is for Home Assistant admins only and is NOT offered to the AI (MCP) tools.
"""
from __future__ import annotations

import logging
import random
import re
import time
import uuid

from .const import PANEL_PATH, VERSION

_LOGGER = logging.getLogger(__name__)

ONLINE_S = 150        # a panel is online if it reported within the last 2.5 minutes
GRACE_S = 180         # after Home Assistant starts nothing is judged, healed or reported for 3 minutes
HEAL_AFTER_S = 180    # quiet this long (or behind another app): wake it and bring Intellect to the front
HEAL_EVERY_S = 300    # at most one self-heal per panel every 5 minutes
REPORT_EVERY_S = 300  # to the portal every 5 minutes, and straight away when a status changes
CMD_WAIT_S = 60       # after this long a command counts as "no answer"
CMD_TTL_S = 300       # a command the app never took is dropped after 5 minutes
MAX_PANELS = 20
MAX_NEW = 30          # new screens kept at most
NEW_KEEP_S = 86400    # a new screen not heard from for a day is dropped
RETRY_S = 300         # settings a tablet did not take are sent again after 5 minutes
IDENT_S = 90          # how long a screen shows its number
DEFAULT_PORTAL = "https://portal.quinteca.com"

APPS = ("quinteca", "companion")
# The only commands a panel can be sent. Never a free-text command.
COMMANDS = ("wake", "show", "reload", "restart", "brightness", "apply")
LABELS = {"wake": "Wake", "show": "Show Intellect", "reload": "Reload", "restart": "Restart app", "brightness": "Brightness", "apply": "Apply wall settings"}

# Notification commands of the Companion app (priority high and ttl 0 make them arrive at once, not when Android's battery saver allows it).
URGENT = {"priority": "high", "ttl": 0}
WALL_SETTINGS = [
    ("command_persistent_connection", {"persistent": "always"}),
    ("command_screen_on", {"command": "keep_screen_on"}),
    ("command_screen_off_timeout", {"command": 1800000}),
    ("command_webview", {"command": "/" + PANEL_PATH}),
]

SIGNAL_UPDATE = "quint_panel_update_{}"
SIGNAL_NEW = "quint_panel_new"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")[:40] or "panel"


def _clean_name(value) -> str:
    return re.sub(r"[\x00-\x1f\x7f<>\"']", "", str(value or "")).strip()[:40]


def _num(value, lo, hi):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v:  # NaN
        return None
    return max(lo, min(hi, v))


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def detect_platform(ua: str, given: str = "") -> str:
    if given in ("android", "ios"):
        return given
    ua = str(ua or "")
    if re.search(r"iPad|iPhone|Macintosh.*Mobile|Home Assistant/.*iOS", ua):
        return "ios"
    return "android"


def detect_app(ua: str, given: str = "") -> str:
    if given in APPS:
        return given
    ua = str(ua or "")
    if "QuintecaHome" in ua:
        return "quinteca"
    if "Home Assistant/" in ua or "HomeAssistant" in ua:
        return "companion"
    return ""


def detect_model(ua: str) -> str:
    """The model in an Android user agent ("SM-X210"), or "" when it is not there (newer browsers only say "K")."""
    m = re.search(r"Android [\d.]+; (?:[a-z]{2}-[a-zA-Z]{2}; )?([^;)]+)", str(ua or ""))
    v = re.sub(r"\s*Build/.*$", "", m.group(1)).strip() if m else ""
    return "" if v in ("K", "wv") else _clean_name(v)


def detect_kind(ua: str, width) -> str:
    """tablet, phone or computer. width: the short side of the screen in css pixels."""
    ua, w = str(ua or ""), _num(width, 0, 20000)
    if re.search(r"iPad|Macintosh.*Mobile", ua):
        return "tablet"
    if "iPhone" in ua:
        return "phone"
    if "Android" in ua:
        return ("tablet" if w >= 550 else "phone") if w else ("phone" if " Mobile" in ua else "tablet")
    return "computer"


# The settings of a panel. They are kept here and sent again whenever the tablet comes back, so a restart or a reset app setting
# never leaves a wall screen with the wrong ones.
SETTINGS = {"side": False, "auto": False, "day": 80, "night": 15, "from": "22:00", "to": "07:00"}


def clean_settings(new: dict, old: dict | None = None) -> dict:
    """side: hide the sidebar. auto: Intellect sets the brightness: day, night, and when the night starts and ends."""
    out = {**SETTINGS, **(old or {})}
    for k in ("side", "auto"):
        if isinstance(new.get(k), bool):
            out[k] = new[k]
    for k in ("day", "night"):
        v = _num(new.get(k), 1, 100)   # never 0: a black screen looks broken
        if v is not None:
            out[k] = int(v)
    for k in ("from", "to"):
        if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(new.get(k, ""))):
            out[k] = new[k]
    return out


def level_at(st: dict, hm: str) -> int:
    """The brightness that belongs to a time of day ("23:15"). The night may run past midnight."""
    a, b = st["from"], st["to"]
    night = (a <= hm < b) if a < b else (hm >= a or hm < b) if a > b else False
    return st["night"] if night else st["day"]


# ---------------------------------------------------------------- senders
class Sender:
    """How a command reaches a panel. Each sender says which commands it supports."""

    app = ""
    caps: frozenset = frozenset()

    def available(self, p: dict) -> str:
        """"" when Home Assistant can send this panel commands, else the reason why not."""
        return ""

    async def send(self, mon: "PanelMonitor", p: dict, cmd: str, args: dict) -> str:
        """Send one command. Returns "" when it was handed over, else the reason it was not."""
        raise NotImplementedError


class QuintecaSender(Sender):
    app = "quinteca"
    caps = frozenset(COMMANDS)

    def available(self, p: dict) -> str:
        if not p.get("nat"):
            return "The Quinteca app has not reported yet (update the app on the panel)"
        return ""

    async def send(self, mon, p, cmd, args):
        why = self.available(p)
        if why:
            return why
        cid = p.get("_cid") or ""
        q = [x for x in (p.get("q") or []) if time.time() - x.get("at", 0) < CMD_TTL_S and x.get("cmd") != cmd]
        q.append({"id": cid, "cmd": cmd, "args": args, "at": time.time()})
        p["q"] = q[-8:]
        return ""


class CompanionSender(Sender):
    app = "companion"
    caps = frozenset({"wake", "show", "reload", "brightness", "apply"})   # the Companion app has no command that restarts it

    def available(self, p: dict) -> str:
        return "" if p.get("notify") else "Link the tablet's Companion app first"

    async def send(self, mon, p, cmd, args):
        if cmd == "reload":
            p["pq"] = "reload"   # the page takes it with its next heartbeat
            return ""
        why = self.available(p)
        if why:
            return why
        n = p["notify"]
        if cmd == "wake":
            return await mon.notify(n, "command_screen_on", {}) or await mon.notify(n, "command_webview", {"command": "/" + PANEL_PATH})
        if cmd == "show":
            return await mon.notify(n, "command_webview", {"command": "/" + PANEL_PATH})
        if cmd == "brightness":
            # Android's own automatic brightness would change it back at once
            return await mon.notify(n, "command_auto_screen_brightness", {"command": "turn_off"}) or await mon.notify(n, "command_screen_brightness_level", {"command": int(round(args["level"] * 255 / 100))})
        if cmd == "apply":
            for msg, data in WALL_SETTINGS:
                err = await mon.notify(n, msg, data)
                if err:
                    return err
            return ""
        return "Not supported"


class WebSender(Sender):
    """A page that is in neither app (a browser): it can only be reloaded."""

    app = ""
    caps = frozenset({"reload"})

    async def send(self, mon, p, cmd, args):
        p["pq"] = "reload"
        return ""


SENDERS = {"quinteca": QuintecaSender(), "companion": CompanionSender(), "": WebSender()}


def sender_of(p: dict) -> Sender:
    return SENDERS.get(p.get("app") or "", SENDERS[""])


# ---------------------------------------------------------------- the monitor
class PanelMonitor:
    def __init__(self, hass) -> None:
        self.hass = hass
        self._store = None
        self._data: dict = {"panels": {}, "portal": {}}
        self._unsub = None
        self._boot = time.time()
        self._reported_at = 0.0
        self._last_sig = ""
        self.portal_status = ""
        self._adders: dict = {}      # platform -> (add_entities callback, factory)
        self._new: dict = {}         # id -> a screen that has Intellect open and is not a panel (kept in memory only)
        self._ident: dict = {}       # id -> (number, until): screens showing their number
        self._ears: dict = {}        # id -> callbacks of the open page on that screen

    # ----- storage
    async def load(self) -> None:
        from homeassistant.helpers.storage import Store

        self._store = Store(self.hass, 1, "intellect.panels")
        d = await self._store.async_load() or {}
        self._data = {"panels": d.get("panels") or {}, "portal": d.get("portal") or {}}
        for pid, p in self._data["panels"].items():   # data of the old Intellect: give every panel its stable id
            if isinstance(p, dict):
                p.setdefault("uid", pid)
                p.setdefault("app", "companion" if p.get("notify") else "")
                p.setdefault("pg", p.pop("last", 0))
                p.setdefault("heals_total", p.get("heals", 0))

    def _save_soon(self) -> None:
        if self._store is not None:
            self._store.async_delay_save(lambda: self._data, 20)

    async def _save_now(self) -> None:
        if self._store is not None:
            await self._store.async_save(self._data)

    def start(self) -> None:
        from datetime import timedelta

        from homeassistant.helpers.event import async_track_time_interval

        self._boot = time.time()
        if self._unsub is None:
            self._unsub = async_track_time_interval(self.hass, self._tick, timedelta(seconds=60))

    def stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    def judging(self, now: float | None = None) -> bool:
        return (now or time.time()) - self._boot >= GRACE_S

    # ----- status
    @staticmethod
    def _seen(p: dict) -> float:
        """When the panel last reported. Our app: its native side (so a frozen page cannot hide); otherwise the page."""
        if p.get("app") == "quinteca" and p.get("nat"):
            return _f(p["nat"])
        return _f(p.get("pg"))

    def _age(self, p: dict, now: float) -> float:
        last = self._seen(p)
        if now - self._boot < GRACE_S:   # just after a restart the stored times are old: count from the start
            last = max(last, self._boot)
        return now - last

    def frozen(self, p: dict, now: float | None = None) -> bool:
        """Our app is alive but its web page has not shown a sign of life: the page is frozen."""
        now = now or time.time()
        if p.get("app") != "quinteca" or not p.get("nat"):
            return False
        last = _f(p.get("pg"))
        if now - self._boot < GRACE_S:
            last = max(last, self._boot)
        return now - last > ONLINE_S

    def status(self, p: dict, now: float | None = None) -> str:
        now = now or time.time()
        if self._age(p, now) > ONLINE_S:
            return "offline"
        if p.get("vis") is False:
            return "background"
        if p.get("err") or self.frozen(p, now):
            return "error"
        return "online"

    # ----- battery
    def _extra(self, p: dict) -> dict:
        out = {}
        if p.get("battery") is not None:
            out["battery"] = p["battery"]
            if p.get("charging") is not None:
                out["charging"] = bool(p["charging"])
        n = p.get("notify") or ""
        dev = n[len("mobile_app_"):] if n.startswith("mobile_app_") else ""
        if dev and "battery" not in out:   # Companion app sensors, when the page did not know the battery
            b = self.hass.states.get(f"sensor.{dev}_battery_level")
            if b and b.state not in ("unknown", "unavailable"):
                v = _num(b.state, 0, 100)
                if v is not None:
                    out["battery"] = round(v)
            c = self.hass.states.get(f"sensor.{dev}_battery_state") or self.hass.states.get(f"sensor.{dev}_charger_type")
            if c and c.state not in ("unknown", "unavailable"):
                out["charging"] = c.state.lower() not in ("discharging", "not_charging", "none")
        return out

    def notify_targets(self) -> list:
        return sorted(s for s in (self.hass.services.async_services().get("notify") or {}) if s.startswith("mobile_app_"))

    # ----- views
    def _why(self, p: dict) -> str:
        sd = sender_of(p)
        if p.get("platform") == "ios" and p.get("app") != "quinteca":
            return "iPad: no remote wake. Set Auto-Lock to Never and keep it on power"
        return sd.available(p) or p.get("healerr", "")

    def _lc(self, p: dict, now: float) -> dict:
        lc = dict(p.get("lc") or {})
        if lc.get("state") == "sent" and now - lc.get("at", 0) > CMD_WAIT_S:
            lc["state"] = "noanswer"
        return lc

    def listing(self) -> list:
        now, out = time.time(), []
        for pid, p in self._data["panels"].items():
            sd = sender_of(p)
            linked = not sd.available(p) and bool(sd.app)
            seen = self._seen(p)
            out.append({
                "id": pid, "uid": p.get("uid", pid), "name": p.get("name", ""), "status": self.status(p, now), "app": p.get("app", ""),
                "notify": p.get("notify", ""), "ago": int(now - seen) if seen else 999999, "ver": p.get("ver", ""), "page": p.get("page", ""),
                "ss": bool(p.get("ss")), "err": int(p.get("err") or 0), "heals": int(p.get("heals") or 0), "heals_total": int(p.get("heals_total") or 0),
                "user": p.get("user", ""), "linked": linked, "platform": p.get("platform") or "android", "healerr": p.get("healerr", ""),
                "frozen": self.frozen(p, now), "page_ago": int(now - _f(p["pg"])) if _f(p.get("pg")) else None,
                "caps": [c for c in COMMANDS if c in sd.caps and (c == "reload" or p.get("platform") != "ios" or p.get("app") == "quinteca")],
                "why": self._why(p), "lc": self._lc(p, now), "appver": p.get("appver", ""), "model": p.get("model", ""),
                "apps": self.app_matches(p, pid), "num": self._num_of(pid, now), "set": clean_settings(p.get("set") or {}), "kiosk": bool(p.get("kiosk")),
                "seterr": p.get("seterr", ""), **self._extra(p),
            })
        return sorted(out, key=lambda x: x["name"].lower())

    def view(self, uid: str) -> dict | None:
        for x in self.listing():
            if x["uid"] == uid:
                return x
        return None

    def _p_by_uid(self, uid: str):
        for pid, p in self._data["panels"].items():
            if p.get("uid", pid) == uid:
                return pid, p
        return None, None

    # ----- entities (real Home Assistant devices with stable unique ids)
    def register_platform(self, platform: str, add_entities, factory) -> None:
        """A platform (binary_sensor / sensor) offers itself: it gets an entity for every panel, now and later."""
        self._adders[platform] = (add_entities, factory)
        for uid in [p.get("uid", pid) for pid, p in self._data["panels"].items()]:
            self._add_entities(uid, platform)

    def _add_entities(self, uid: str, only: str = "") -> None:
        for plat, (add, factory) in self._adders.items():
            if only and plat != only:
                continue
            try:
                add(factory(self, uid))
            except Exception:  # noqa: BLE001 - one panel must never break the others
                _LOGGER.exception("Intellect: could not add the entities of a wall panel")

    def _signal(self, p: dict) -> None:
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        try:
            async_dispatcher_send(self.hass, SIGNAL_UPDATE.format(p.get("uid")))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("panel signal failed", exc_info=True)

    def _remove_entities(self, uid: str) -> None:
        try:
            from homeassistant.helpers import device_registry as dr, entity_registry as er
            from .const import DOMAIN

            dev = dr.async_get(self.hass).async_get_device(identifiers={(DOMAIN, uid)})
            if dev:
                dr.async_get(self.hass).async_remove_device(dev.id)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("could not remove the device of a panel", exc_info=True)

    def _rename_device(self, uid: str, name: str) -> None:
        try:
            from homeassistant.helpers import device_registry as dr
            from .const import DOMAIN

            reg = dr.async_get(self.hass)
            dev = reg.async_get_device(identifiers={(DOMAIN, uid)})
            if dev:
                reg.async_update_device(dev.id, name=name)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("could not rename the device of a panel", exc_info=True)

    # ----- from the panel
    async def heartbeat(self, user, body: dict) -> dict:
        now = time.time()
        pid = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("pid", "")))[:40]
        if not pid or pid == "p-nostore":
            return {"ok": False, "error": "This browser cannot keep an id, so it cannot be a wall panel"}
        panels = self._data["panels"]
        ua = str(body.get("ua", ""))[:200]
        src = "native" if body.get("src") == "native" else "page"
        app = detect_app(ua, str(body.get("app", "")))
        p = panels.get(pid)
        if p is None:
            return self._hello(user, pid, ua, app, src, body, now)
        was = self.status(p, now)
        if app and p.get("app") != app:
            if p.get("app"):
                p["q"] = []
                p["app_from"] = p["app"]
            p["app"] = app   # moving a panel between the apps keeps its name, id and history
        p["platform"] = detect_platform(ua, str(body.get("platform", "")))
        p["ua"] = ua
        p["user"] = getattr(user, "name", "") or ""
        p["user_id"] = getattr(user, "id", "") or ""
        p["model"] = detect_model(ua) or p.get("model", "")
        p["vis"] = body.get("vis") is not False
        p["ss"] = bool(body.get("ss"))
        p["err"] = int(_num(body.get("err"), 0, 999) or 0)
        p["page"] = str(body.get("page", ""))[:30]
        p["ver"] = str(body.get("ver", ""))[:12]
        if body.get("appver"):
            p["appver"] = str(body["appver"])[:16]
        bat = _num(body.get("battery"), 0, 100)
        if bat is not None and (src == "native" or not p.get("nat") or now - _f(p.get("nat")) > ONLINE_S):
            p["battery"] = round(bat)
            ch = body.get("charging")
            p["charging"] = ch if isinstance(ch, bool) else None
        if src == "native":
            p["nat"] = now
        else:
            p["pg"] = now
        # a command the app confirms, or (Companion) a screen that came back
        lc = p.get("lc")
        acks = body.get("acks") if isinstance(body.get("acks"), list) else []
        if acks and p.get("q"):
            p["q"] = [x for x in p["q"] if x.get("id") not in acks]
        if lc and lc.get("state") == "sent":
            if lc.get("id") in acks:
                lc["state"] = "answered"
            elif p.get("app") == "companion" and src == "page" and now > lc.get("at", 0) and lc.get("cmd") in ("wake", "show", "reload") and p["vis"]:
                lc["state"] = "answered"
        st = self.status(p, now)
        if p.get("outage") and st == "online":
            p["outage"], p["heals"], p["healerr"] = False, 0, ""   # only a new heartbeat counts as recovered
            p.pop("done", None)   # it may have restarted: send its settings again
            p.pop("tried_for", None)
        out: dict = {"ok": True, "panel": True, "name": p["name"], "app": p.get("app", "")}
        if src == "native":
            out["cmds"] = [x for x in (p.get("q") or []) if now - x.get("at", 0) < CMD_TTL_S]
        else:
            pq = p.pop("pq", "")
            out["cmd"] = pq if pq == "reload" else ""
            p["kiosk"] = body.get("kiosk") is True
            out["side"] = bool((p.get("set") or {}).get("side"))
            out["ear"] = pid in self._ears   # not listening (any more)? then the page connects again
        self._signal(p)
        self._save_soon()
        if was and was != st and self.judging(now):
            self.hass.async_create_task(self.report(force=True))
        return out

    # ----- new screens
    def _hello(self, user, pid: str, ua: str, app: str, src: str, body: dict, now: float) -> dict:
        """A device that is not a panel has Intellect open: keep it in the list of new screens."""
        for k in [k for k, x in self._new.items() if now - x["at"] > NEW_KEEP_S]:
            self._new.pop(k)
        if pid not in self._new and len(self._new) >= MAX_NEW:
            self._new.pop(min(self._new, key=lambda k: self._new[k]["at"]))
        x = self._new.setdefault(pid, {"first": now})
        x.update(at=now, ua=ua, app=app or x.get("app", ""), platform=detect_platform(ua, str(body.get("platform", ""))),
                 kind=detect_kind(ua, body.get("sw")) if src == "page" or "kind" not in x else x["kind"],
                 model=detect_model(ua) or x.get("model", ""), user=getattr(user, "name", "") or "", user_id=getattr(user, "id", "") or "",
                 sug=_clean_name(body.get("name")))   # a name from the web address is only a suggestion for the admin
        return {"ok": True, "panel": False, "name": "", "app": app, **({"cmds": []} if src == "native" else {"cmd": "", "side": False, "ear": pid in self._ears})}

    def new_screens(self) -> list:
        now, rank = time.time(), {"tablet": 0, "phone": 1, "computer": 2}
        out = [{"id": k, "kind": x["kind"], "model": x["model"], "app": x["app"], "user": x["user"], "ago": int(now - x["at"]), "sug": x["sug"],
                "num": self._num_of(k, now)} for k, x in self._new.items() if now - x["at"] <= NEW_KEEP_S]
        return sorted(out, key=lambda x: (rank[x["kind"]], x["ago"] > ONLINE_S, x["id"]))

    def listen(self, pid: str, cb):
        """The open page on a screen listens here, so it can show its number at once. Returns the function that stops it."""
        self._ears.setdefault(pid, set()).add(cb)

        def off() -> None:
            self._ears.get(pid, set()).discard(cb)
            if not self._ears.get(pid):
                self._ears.pop(pid, None)

        return off

    def _tell(self, pid: str, event: dict) -> bool:
        ears = list(self._ears.get(pid, ()))
        for cb in ears:
            try:
                cb(event)
            except Exception:  # noqa: BLE001 - a screen that just went away
                _LOGGER.debug("could not reach a screen", exc_info=True)
        return bool(ears)

    def _num_of(self, pid: str, now: float):
        n, until = self._ident.get(pid, (None, 0))
        return n if until > now else None

    def identify(self, pid: str, name: str = "") -> dict:
        """The screen shows a large number; the admin's page shows the same one."""
        now = time.time()
        self._ident = {k: v for k, v in self._ident.items() if v[1] > now and k != pid}
        n = random.choice([x for x in range(10, 100) if x not in {v[0] for v in self._ident.values()}])
        if not self._tell(pid, {"do": "number", "n": n, "name": name, "secs": IDENT_S}):
            return {"ok": False, "error": "That screen is not answering. Open Intellect on it and try again"}
        self._ident[pid] = (n, now + IDENT_S)
        return {"ok": True, "num": n}

    def _hide_number(self, pid: str) -> None:
        self._ident.pop(pid, None)
        self._tell(pid, {"do": "hide"})

    def _name_error(self, name: str, pid: str = "") -> str:
        if not name:
            return "Type a name"
        if any(k != pid and x.get("name", "").lower() == name.lower() for k, x in self._data["panels"].items()):
            return "That name is already used by another panel"
        return ""

    def app_matches(self, x: dict, pid: str = "") -> list:
        """The Companion app registrations that can be this screen: Android, the same signed-in user, and the same model when both know it."""
        if x.get("app") != "companion" or x.get("platform") == "ios":
            return []
        used = {p.get("notify") for k, p in self._data["panels"].items() if k != pid and p.get("notify")}
        out = []
        try:
            from homeassistant.components.mobile_app.util import get_notify_service

            for e in self.hass.config_entries.async_entries("mobile_app"):
                d = e.data
                if str(d.get("os_name", "")).lower() != "android" or d.get("user_id") != x.get("user_id"):
                    continue
                svc = get_notify_service(self.hass, d.get("webhook_id", ""))
                if svc and svc not in used:
                    out.append({"notify": svc, "name": _clean_name(d.get("device_name")), "model": str(d.get("model", ""))})
        except Exception:  # noqa: BLE001 - without the mobile_app integration there is nothing to link
            _LOGGER.debug("could not read the Companion app registrations", exc_info=True)
        m = str(x.get("model", "")).lower()
        return [o for o in out if o["model"].lower() == m] or out if m else out

    async def _auto_link(self, pid: str, p: dict) -> None:
        """Link the Companion app when there is exactly one registration of this user and this model. Otherwise the admin chooses:
        a command must never go to a device nobody picked, it could be somebody's phone."""
        c = self.app_matches(p, pid)
        if len(c) == 1 and p.get("model") and c[0]["model"].lower() == p["model"].lower():
            p["notify"] = c[0]["notify"]
            await self._linked(p)

    async def _linked(self, p: dict) -> None:
        """A new link: give the tablet the wall settings (screen stays on, connection stays open), then wake it to see that it answers."""
        err = await sender_of(p).send(self, p, "apply", {}) if "apply" in sender_of(p).caps else ""
        p["walled"] = not err
        p.pop("done", None)
        await self.run_command(p, "wake")

    async def add(self, body: dict) -> dict:
        pid, name = str(body.get("id", "")), _clean_name(body.get("name"))
        x = self._new.get(pid)
        if x is None:
            return {"ok": False, "error": "That screen has gone. Open Intellect on it again"}
        err = self._name_error(name)
        if not err and len(self._data["panels"]) >= MAX_PANELS:
            err = f"A home can have {MAX_PANELS} wall panels at most"
        if err:
            return {"ok": False, "error": err}
        self._new.pop(pid)
        p = {"uid": pid, "created": time.time(), "heals": 0, "heals_total": 0, "name": name, "vis": True, "pg": x["at"],
             **{k: x[k] for k in ("app", "platform", "ua", "user", "user_id", "model")}}
        self._data["panels"][pid] = p
        self._add_entities(pid)
        return await self._settled(pid, p)

    async def replace(self, body: dict) -> dict:
        """Another tablet takes over a panel: its name, its Home Assistant device and its history stay."""
        pid, new = str(body.get("id", "")), str(body.get("with", ""))
        x, p = self._new.get(new), self._data["panels"].get(pid)
        if x is None or p is None:
            return {"ok": False, "error": "That screen has gone. Open Intellect on it again"}
        self._new.pop(new)
        self._data["panels"].pop(pid)
        for k in ("nat", "q", "pq", "lc", "notify", "healerr", "healed", "battery", "charging", "appver", "err", "done", "tried_for", "seterr", "walled", "kiosk"):
            p.pop(k, None)
        p.update(pg=x["at"], vis=True, heals=0, outage=False, **{k: x[k] for k in ("app", "platform", "ua", "user", "user_id", "model")})
        self._data["panels"][new] = p
        self._tell(pid, {"do": "check"})
        return await self._settled(new, p)

    async def _settled(self, pid: str, p: dict) -> dict:
        self._hide_number(pid)
        await self._auto_link(pid, p)
        await self._save_now()
        self._signal(p)
        self._tell(pid, {"do": "check"})
        self.hass.async_create_task(self.report(force=True))
        return {"ok": True, "added": pid}

    # ----- admin actions
    async def notify(self, target: str, message: str, data: dict) -> str:
        """Send a command to a Companion app. Returns "" when sent, else the reason it was not."""
        if target not in self.notify_targets():
            return "The Companion app is not known to Home Assistant any more"
        try:
            await self.hass.services.async_call("notify", target, {"message": message, "data": {**URGENT, **data}}, blocking=True)
            return ""
        except Exception as err:  # noqa: BLE001 - a tablet that cannot be reached must not break the loop
            _LOGGER.warning("Intellect: %s to %s failed: %s", message, target, err)
            if "local push" in str(err):
                return "The Home Assistant app on the tablet is not connected"
            return (str(err)[:120] or type(err).__name__)

    async def run_command(self, p: dict, cmd: str, args: dict | None = None) -> tuple:
        """Send one command to a panel through its sender. Returns (ok, error)."""
        sd = sender_of(p)
        if cmd not in COMMANDS:
            return False, "Unknown command"
        if cmd not in sd.caps:
            return False, f"{LABELS[cmd]} is not possible with this app"
        if p.get("platform") == "ios" and cmd != "reload" and p.get("app") != "quinteca":
            return False, "These commands only work on Android tablets. On an iPad set Auto-Lock to Never and keep it on power"
        args = dict(args or {})
        if cmd == "brightness":
            lv = _num(args.get("level"), 0, 100)
            if lv is None:
                return False, "Choose a brightness from 0 to 100"
            args = {"level": int(lv)}
        else:
            args = {}
        p["_cid"] = uuid.uuid4().hex[:10]
        err = await sd.send(self, p, cmd, args)
        cid = p.pop("_cid", "")
        state = "failed" if err else "noconfirm" if (p.get("app") == "companion" and cmd in ("brightness", "apply")) else "sent"   # the Companion app confirms nothing for these
        p["lc"] = {"id": cid, "cmd": cmd, "at": time.time(), "state": state, "err": err}
        if err:
            return False, err
        return True, ""

    async def action(self, body: dict) -> dict:
        act, pid = body.get("action"), str(body.get("id", ""))
        if act == "portal":
            site = re.sub(r"[^A-Za-z0-9]", "", str(body.get("site", ""))).upper()[:16]
            key = str(body.get("key", "")).strip()
            cur = self._data["portal"]
            cur["site"] = site
            if key and not key.startswith("•"):
                cur["key"] = key[:120]
            if body.get("clear"):
                cur.pop("key", None)
            await self._save_now()
            await self.report(force=True)
            return {"ok": True}
        if act == "report":
            await self.report(force=True)
            return {"ok": True}
        if act == "refresh":
            return {"ok": True}
        if act == "add":
            return await self.add(body)
        if act == "replace":
            return await self.replace(body)
        p = self._data["panels"].get(pid)
        if act == "number":
            return self.identify(pid, p["name"] if p else "") if p or pid in self._new else {"ok": False, "error": "Unknown screen"}
        if act == "hide":
            self._hide_number(pid)
            return {"ok": True}
        if p is None:
            return {"ok": False, "error": "Unknown panel"}
        if act == "link":
            n = str(body.get("notify", ""))
            if n and n not in [c["notify"] for c in self.app_matches(p, pid)]:
                return {"ok": False, "error": "That is not one of this panel's apps"}
            p["notify"], p["healerr"] = n, ""
            if n:
                await self._linked(p)
        elif act == "set":
            new = body.get("set") if isinstance(body.get("set"), dict) else {}
            for k, x in ([*self._data["panels"].items()] if body.get("all") else [(pid, p)]):
                x["set"] = clean_settings(new, x.get("set"))
                x.pop("done", None)
                x.pop("tried_for", None)
                self._tell(k, {"do": "side", "on": x["set"]["side"]})
                await self._settle(x, time.time())
        elif act == "rename":
            new = _clean_name(body.get("name"))
            err = self._name_error(new, pid)
            if err:
                return {"ok": False, "error": err}
            p["name"] = new
            self._rename_device(p["uid"], new)
        elif act == "forget":
            self._remove_entities(p["uid"])
            self._data["panels"].pop(pid, None)
            await self._save_now()
            self._tell(pid, {"do": "check"})   # still open? then it goes back to the new screens
            self.hass.async_create_task(self.report(force=True))
            return {"ok": True}
        elif act == "cmd":
            ok, err = await self.run_command(p, str(body.get("cmd", "")), body.get("args") if isinstance(body.get("args"), dict) else {})
            await self._save_now()
            self._signal(p)
            return {"ok": ok, **({"error": err} if err else {})}
        else:
            return {"ok": False, "error": "Unknown action"}
        await self._save_now()
        self._signal(p)
        return {"ok": True}

    # ----- every minute
    async def _tick(self, _now=None) -> None:
        now = time.time()
        for pid, p in list(self._data["panels"].items()):
            try:
                self._signal(p)
                if not self.judging(now):
                    continue
                st = self.status(p, now)
                if st != "online":
                    p["outage"] = True
                await self._heal(p, st, now)
                await self._settle(p, now)
            except Exception:  # noqa: BLE001 - one broken panel must never stop the others
                _LOGGER.exception("Intellect: checking wall panel %s failed", p.get("name"))
        self._save_soon()
        if self.judging(now):
            await self.report()

    async def _heal(self, p: dict, st: str, now: float) -> None:
        """A panel that is quiet, behind another app or frozen: wake it and bring Intellect to the front (at most every 5 minutes)."""
        if now - _f(p.get("healed")) < HEAL_EVERY_S:
            return
        quiet = self._age(p, now)
        behind = st == "background"
        frozen = st == "error" and p.get("app") == "quinteca" and self.frozen(p, now)
        if not (quiet > HEAL_AFTER_S or behind or frozen):
            return
        sd = sender_of(p)
        if not sd.app or (p.get("platform") == "ios" and p.get("app") != "quinteca"):
            return
        p["healed"] = now
        p["heals"] = int(p.get("heals") or 0) + 1
        p["heals_total"] = int(p.get("heals_total") or 0) + 1
        _LOGGER.info("Intellect: bringing the %s panel back to the front", p.get("name"))
        p["_cid"] = uuid.uuid4().hex[:10]
        if frozen:
            err = await sd.send(self, p, "reload", {}) if "reload" in sd.caps else ""
            cmd = "reload"
        else:
            err = await sd.send(self, p, "wake", {}) if "wake" in sd.caps else ""
            if not err and p.get("app") == "quinteca":
                p["_cid"] = uuid.uuid4().hex[:10]
                err = await sd.send(self, p, "show", {})
            cmd = "wake"
        cid = p.pop("_cid", "")
        p["lc"] = {"id": cid, "cmd": cmd, "at": now, "state": "failed" if err else "sent", "err": err, "auto": True}
        p["healerr"] = err   # the reason, when the command failed

    # ----- the settings of a panel
    def _hm(self) -> str:
        from homeassistant.util import dt as dt_util

        return dt_util.now().strftime("%H:%M")

    async def _settle(self, p: dict, now: float) -> None:
        """Send the brightness that belongs to this moment, once, and again after the tablet was away or did not take it."""
        st, sd = clean_settings(p.get("set") or {}), sender_of(p)
        if not st["auto"] or "brightness" not in sd.caps or p.get("platform") == "ios" or self.status(p, now) == "offline":
            p["seterr"] = "" if not st["auto"] else p.get("seterr", "")
            return
        want = level_at(st, self._hm())
        if p.get("done") == want or now - _f(p.get("tried")) < RETRY_S and p.get("tried_for") == want:
            return
        p["tried"], p["tried_for"] = now, want
        p["_cid"] = uuid.uuid4().hex[:10]
        err = await sd.send(self, p, "brightness", {"level": want})
        p.pop("_cid", None)
        p["seterr"] = err
        if not err:
            p["done"] = want

    # ----- to Quinteca
    async def report(self, force: bool = False) -> None:
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        cfg = self._data["portal"]
        if not cfg.get("site") or not cfg.get("key"):
            self.portal_status = "not set up"
            return
        if not self.judging():
            return
        panels = []
        for x in self.listing()[:MAX_PANELS]:
            panels.append({
                "id": x["uid"], "name": x["name"], "status": x["status"], "ago": x["ago"], "ver": x["ver"], "page": x["page"], "err": x["err"],
                "heals": x["heals"], "battery": x.get("battery"), "charging": x.get("charging"), "linked": x["linked"],
                "platform": x["platform"] if x["platform"] in ("android", "ios") else "android", "healerr": x["healerr"],
            })
        sig = "|".join(f"{x['id']}:{x['status']}" for x in panels)
        if not force and sig == self._last_sig and time.time() - self._reported_at < REPORT_EVERY_S:
            return
        url = (cfg.get("url") or DEFAULT_PORTAL).rstrip("/") + "/pub/panels/report"
        body = {"site": cfg["site"], "key": cfg["key"], "intellect": VERSION, "ha": _ha_version(), "panels": panels}
        try:
            async with async_get_clientsession(self.hass).post(url, json=body, timeout=20) as r:
                if r.status == 200:
                    self._last_sig, self._reported_at = sig, time.time()
                    self.portal_status = "ok"
                elif r.status == 403:
                    self.portal_status = "wrong site code or key (403)"
                else:
                    self.portal_status = f"portal answered {r.status}"
        except Exception as err:  # noqa: BLE001 - the portal being down must never disturb the panels
            self.portal_status = f"cannot reach portal ({type(err).__name__})"

    def portal_info(self) -> dict:
        c = self._data["portal"]
        return {"site": c.get("site", ""), "key": "••••••" if c.get("key") else "", "status": self.portal_status,
                "last": int(time.time() - self._reported_at) if self._reported_at else None}


def _ha_version() -> str:
    try:
        from homeassistant.const import __version__

        return __version__
    except Exception:  # noqa: BLE001
        return ""
