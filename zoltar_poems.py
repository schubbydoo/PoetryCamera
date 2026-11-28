"""
Lucky numbers: send each finished poem to Zoltar so guests can hear it read aloud.

Settings (switch, Zoltar's address, shared token) live in zoltar_poems.json and the
numbers used in the last 24 h in zoltar_poem_state.json. Both are kept out of git.
Everything here is best-effort: register() never raises and never takes longer than
the 3 s send timeout, so printing is never blocked by Zoltar.
"""

import json
import logging
import os
import random
import socket
import threading
import time

import requests

import atomic_io

BASE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = os.path.join(BASE, "zoltar_poems.json")
STATE_PATH = os.path.join(BASE, "zoltar_poem_state.json")
STATUS_PATH = os.path.join(BASE, "zoltar_poem_status.json")   # outcome of the last real send, shown on Settings > Zoltar
RETENTION = 24 * 3600
TIMEOUT = 2
MDNS_HOST = "zoltar.local"
SUBMIT_PATH = "/api/poems/submit"
CHECK_PATH = "/api/poems/check"     # Zoltar: checks the token and reports its Poems switch, stores nothing
NUMBERS = [t * 10 + o for t in range(2, 10) for o in range(2, 10)]  # 22..99, no digit 0 or 1
DEFAULTS = {"enabled": False, "address": "http://192.168.128.148:8000", "token": ""}

_lock = threading.Lock()


_last_good = None   # the last settings read successfully: kept if the file is ever empty or unreadable


def get_settings():
    global _last_good
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH) as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
        _last_good = dict(s)
    except FileNotFoundError:
        pass
    except Exception:
        logging.exception("Zoltar settings unreadable; keeping the previous ones")
        if _last_good is not None:
            return dict(_last_good)
        s["enabled"] = False
        s["_unreadable"] = True
    return s


def save_settings(data):
    """Update switch/address; the token only changes when a non-empty one is given."""
    s = get_settings()
    if s.pop("_unreadable", False):
        raise RuntimeError("The saved Zoltar settings could not be read; not overwriting them. Try again.")
    if "enabled" in data:
        s["enabled"] = bool(data["enabled"])
    if "address" in data:
        addr = str(data["address"]).strip().rstrip("/")
        if addr and not addr.startswith(("http://", "https://")):
            addr = "http://" + addr
        s["address"] = addr
    if str(data.get("token") or "").strip():
        s["token"] = str(data["token"]).strip()
    atomic_io.write_json(SETTINGS_PATH, s, mode=0o600)
    return s


def _load_used(now):
    try:
        with open(STATE_PATH) as f:
            used = json.load(f)
        return {int(n): t for n, t in used.items() if now - t < RETENTION}
    except Exception:
        return {}


def pick_number(now=None, rng=random):
    """Random number not used in the last 24 h; if all are used, the oldest. Records the pick."""
    now = now or time.time()
    with _lock:
        used = _load_used(now)
        free = [n for n in NUMBERS if n not in used]
        n = rng.choice(free) if free else min(used, key=used.get)
        used[n] = now
        try:
            atomic_io.write_json(STATE_PATH, {str(k): v for k, v in used.items()}, mode=0o600)
        except Exception:
            logging.exception("Could not save lucky-number state")
        return n


def _mdns_resolves(host, wait=1.0):
    """True if the .local name resolves within `wait` s (a lookup can hang, so it runs in a thread)."""
    ok = []
    def look():
        try:
            socket.gethostbyname(host)
            ok.append(1)
        except Exception:
            pass
    t = threading.Thread(target=look, daemon=True)
    t.start()
    t.join(wait)
    return bool(ok)


def _targets(address):
    """zoltar.local first (same port as the saved address), then the saved address."""
    from urllib.parse import urlsplit
    u = urlsplit(address)
    out = []
    if u.hostname and not u.hostname.endswith(".local") and _mdns_resolves(MDNS_HOST):
        out.append(f"{u.scheme}://{MDNS_HOST}" + (f":{u.port}" if u.port else ""))
    out.append(address)
    return out


def _host(base):
    from urllib.parse import urlsplit
    return urlsplit(base).netloc or base


def _refusal(r):
    """Why a reachable Zoltar said no: (outcome, plain-language detail)."""
    if r.status_code == 401:
        return "token", "Zoltar refused the token: the token here does not match the one on Zoltar."
    try:
        msg = str(r.json().get("message") or r.json().get("error") or "")
    except Exception:
        msg = ""
    if "switched off" in msg:
        return "switched_off", "Zoltar is reachable, but poem reading is switched off on Zoltar's Poems tab."
    return "refused", "Zoltar did not accept the poem (HTTP %s%s)." % (r.status_code, ": " + msg if msg else "")


def _record(outcome, detail, via=None, number=None):
    try:
        atomic_io.write_json(STATUS_PATH, {"time": time.time(), "outcome": outcome, "detail": detail,
                                           "via": via, "number": number}, mode=0o600)
    except Exception:
        logging.exception("Could not save the last Zoltar send result")


def last_send():
    """The outcome of the last real poem send, or None if nothing has been sent yet."""
    try:
        with open(STATUS_PATH) as f:
            return json.load(f)
    except Exception:
        return None


def register(poem):
    """Send the poem to Zoltar. Returns the lucky number if Zoltar accepted it, else None."""
    try:
        s = get_settings()
        if not (s["enabled"] and s["address"] and s["token"]):
            return None
        number = pick_number()
        title = next((l.strip() for l in poem.splitlines() if l.strip()), "")[:120]
        tried = []
        for base in _targets(s["address"]):
            tried.append(_host(base))
            try:
                r = requests.post(base + SUBMIT_PATH,
                                  headers={"X-Poem-Token": s["token"]},
                                  json={"number": number, "text": poem, "title": title},
                                  timeout=TIMEOUT)
            except Exception as e:
                logging.warning("Could not reach Zoltar at %s: %s", base, e)
                continue
            if r.status_code == 200 and r.json().get("ok") is True:
                logging.info("Zoltar accepted the poem as lucky number %d", number)
                _record("accepted", "Zoltar accepted the poem as lucky number %d." % number, _host(base), number)
                return number
            logging.warning("Zoltar did not accept the poem (HTTP %s)", r.status_code)
            outcome, detail = _refusal(r)
            _record(outcome, detail, _host(base))
            return None  # reachable but refused (e.g. switched off there): no number
        _record("unreachable", "Could not reach Zoltar (tried %s)." % " and ".join(tried))
    except Exception as e:
        logging.warning("Could not send the poem to Zoltar: %s", e)
        _record("error", "Could not send the poem to Zoltar: %s" % e)
    return None


def check():
    """Test the link without sending a poem or using a lucky number. Returns {ok, outcome, detail, via}."""
    s = get_settings()
    if not s["address"]:
        return {"ok": False, "outcome": "setup", "detail": "No Zoltar address saved.", "via": None}
    if not s["token"]:
        return {"ok": False, "outcome": "setup", "detail": "No token saved.", "via": None}
    tried = []
    for base in _targets(s["address"]):
        tried.append(_host(base))
        try:
            r = requests.post(base + CHECK_PATH, headers={"X-Poem-Token": s["token"]}, json={}, timeout=TIMEOUT)
        except Exception as e:
            logging.info("Zoltar test: could not reach %s: %s", base, e)
            continue
        via = _host(base)
        if r.status_code == 404:
            return {"ok": False, "outcome": "old", "via": via,
                    "detail": "Something answered at %s, but it has no poem check (not Zoltar, or Zoltar needs updating)." % via}
        if r.status_code == 401:
            return {"ok": False, "outcome": "token", "via": via,
                    "detail": "Zoltar is reachable at %s, but refused the token: it does not match the one on Zoltar." % via}
        try:
            body = r.json()
        except Exception:
            body = {}
        if r.status_code == 200 and body.get("ok") is True:
            if not body.get("enabled"):
                return {"ok": False, "outcome": "switched_off", "via": via,
                        "detail": "Zoltar is reachable at %s and the token matches, but poem reading is switched off "
                                  "on Zoltar's Poems tab." % via}
            if not s["enabled"]:
                return {"ok": False, "outcome": "off_here", "via": via,
                        "detail": "Zoltar is reachable at %s and ready, but lucky numbers are switched off here." % via}
            return {"ok": True, "outcome": "ready", "via": via,
                    "detail": "Zoltar is reachable at %s, the token matches and poem reading is on." % via}
        return {"ok": False, "outcome": "refused", "via": via, "detail": "Zoltar answered HTTP %s." % r.status_code}
    return {"ok": False, "outcome": "unreachable", "via": None,
            "detail": "Could not reach Zoltar (tried %s). Check that both are on the same network." % " and ".join(tried)}
