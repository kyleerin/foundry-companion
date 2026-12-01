"""DM Companion local server.

Serves the web UI and relays messages between the browser UI and the
Foundry VTT module over WebSockets:

    web UI  <--ws /ws/ui-->  server  <--ws /ws/foundry-->  Foundry module
"""

import asyncio
from datetime import datetime, timezone
import difflib
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import WSMsgType, web

HOST = "127.0.0.1"
PORT = int(os.environ.get("DMC_PORT", 4000))
ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
DATA_DIR = Path(os.environ.get("DMC_DATA_DIR", ROOT / "data"))
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1"}


def load_vault_config(root, environ):
    """Load optional local configuration; all content paths stay inside the vault."""
    defaults = {
        "sessions_dir": "Sessions", "npcs_dir": "NPCs", "players_dir": "Players",
        "factions_dir": "Factions", "locations_dir": "Locations", "improv_note": "improv.md",
    }
    path = root / "config.json"
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(config, dict):
        raise ValueError("config.json must contain a JSON object")
    unknown = config.keys() - (defaults.keys() | {"vault_dir"})
    if unknown:
        raise ValueError(f"Unknown config.json settings: {', '.join(sorted(unknown))}")
    vault = environ.get("DMC_VAULT_DIR", config.get("vault_dir"))
    if vault is not None and not isinstance(vault, str):
        raise ValueError("vault_dir must be a path string or null")
    vault = Path(vault).expanduser() if vault else None
    if vault is not None:
        vault = (root / vault).resolve()
        if not vault.is_dir():
            raise ValueError(f"Vault directory does not exist: {vault}")
    paths = {}
    for key, default in defaults.items():
        value = config.get(key, default)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty relative path")
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"{key} must be a relative path inside the vault")
        resolved = (vault / relative).resolve() if vault is not None else None
        if resolved is not None and resolved != vault and vault not in resolved.parents:
            raise ValueError(f"{key} must stay inside the vault")
        if resolved is not None and resolved.exists():
            valid = resolved.is_file() if key == "improv_note" else resolved.is_dir()
            if not valid:
                raise ValueError(f"{key} has the wrong file type: {resolved}")
        paths[key] = resolved
    return vault, paths


try:
    VAULT_DIR, VAULT_PATHS = load_vault_config(ROOT, os.environ)
except (OSError, ValueError) as error:
    raise SystemExit(f"Vault configuration error: {error}") from error
SESSIONS_DIR = VAULT_PATHS["sessions_dir"]
NPCS_DIR = VAULT_PATHS["npcs_dir"]
PLAYERS_DIR = VAULT_PATHS["players_dir"]
PLAYER_DASHBOARD = "Player Dashboard"
FACTIONS_DIR = VAULT_PATHS["factions_dir"]
LOCATIONS_DIR = VAULT_PATHS["locations_dir"]
IMPROV_NOTE = VAULT_PATHS["improv_note"]
DEBUG_ENV = os.environ.get("DMC_DEBUG")
DEBUG_DEFAULT = (DEBUG_ENV or "").strip().lower() in ("1", "true", "yes", "on")
READONLY_FOUNDRY_COMMANDS = {"syncAll", "findArtwork", "validateEncounter"}
AI_HARNESS = os.environ.get("DMC_AI_HARNESS", "agy").strip().lower() or "agy"
AI_BIN = os.environ.get("DMC_AI_BIN", os.environ.get("DMC_AGY_BIN", "")).strip()
AI_MODEL = os.environ.get("DMC_AI_MODEL", os.environ.get("DMC_AGY_MODEL", "")).strip()
AI_TIMEOUT = int(os.environ.get("DMC_AI_TIMEOUT", os.environ.get("DMC_AGY_TIMEOUT", 180)))
AI_CUSTOM_CMD = os.environ.get("DMC_AI_CUSTOM_CMD", "").strip()
AI_INSTRUCTIONS = os.environ.get("DMC_AI_INSTRUCTIONS", "").strip()

AI_HARNESSES = [
    {"id": "agy", "label": "Antigravity (agy)", "defaultBin": "agy", "description": "Google Antigravity CLI (--print --output-format json --json-schema)"},
    {"id": "claude", "label": "Claude Code (claude)", "defaultBin": "claude", "description": "Anthropic Claude CLI (-p --output-format json --json-schema)"},
    {"id": "codex", "label": "OpenAI Codex (codex)", "defaultBin": "codex", "description": "OpenAI Codex CLI (codex exec --output-schema -o)"},
    {"id": "custom", "label": "Custom CLI", "defaultBin": "", "description": "Custom command template with {prompt}, {schema_file}, {output_file}, {model}"},
]
AI_HARNESS_IDS = {h["id"] for h in AI_HARNESSES}
# relationship map nodes: folder, node type, note names to leave out
MAP_FOLDERS = [(NPCS_DIR, "npc", set()), (PLAYERS_DIR, "pc", {PLAYER_DASHBOARD}),
               (FACTIONS_DIR, "faction", set()), (LOCATIONS_DIR, "location", set())]

log = logging.getLogger("dm-companion")


class JsonStore:
    """A small JSON file, written atomically."""

    def __init__(self, path, default):
        self.path = path
        self.default = default
        self.reload()

    def reload(self):
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = self.default() if callable(self.default) else json.loads(json.dumps(self.default))

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        tmp.replace(self.path)


class DebugLog:
    """Append-only JSONL log of intercepted dry-run actions when Debug Mode is enabled."""

    def __init__(self, path):
        self.path = path
        self._seq = 0

    def append(self, target, action, summary, *, path=None, diff=None, payload=None):
        self._seq += 1
        entry = {
            "id": f"d{int(datetime.now(timezone.utc).timestamp() * 1000)}_{self._seq}",
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "target": target,
            "action": action,
            "summary": summary,
        }
        if path:
            entry["path"] = path
        if diff is not None:
            entry["diff"] = diff
        if payload is not None:
            entry["payload"] = payload
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        log.info("[DEBUG DRY-RUN] [%s] %s — %s", target.upper(), action, summary)
        return entry

    def read(self, limit=200):
        if not self.path.is_file():
            return []
        entries = []
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        entries.reverse()
        return entries[:limit]

    def count(self):
        if not self.path.is_file():
            return 0
        return sum(1 for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())

    def clear(self):
        if self.path.is_file():
            self.path.write_text("", encoding="utf-8")


def default_ai_config():
    harness = AI_HARNESS if AI_HARNESS in AI_HARNESS_IDS else "agy"
    return {
        "harness": harness,
        "model": AI_MODEL,
        "binary": AI_BIN,
        "customCommand": AI_CUSTOM_CMD,
        "customInstructions": AI_INSTRUCTIONS,
    }


def sanitize_ai_config(raw):
    base = default_ai_config()
    if not isinstance(raw, dict):
        return base
    harness = str(raw.get("harness") or base["harness"]).strip().lower()
    if harness not in AI_HARNESS_IDS:
        harness = base["harness"]
    return {
        "harness": harness,
        "model": str(raw.get("model") or "")[:120].strip(),
        "binary": str(raw.get("binary") or "")[:260].strip(),
        "customCommand": str(raw.get("customCommand") or "")[:600].strip(),
        "customInstructions": str(raw.get("customInstructions") or "")[:4000].strip(),
    }


def default_pipeline():
    return {
        "step": 1,
        "completedSteps": [],
        "ai": default_ai_config(),
        "recapSources": [],
        "recap": {
            "playerRecap": "",
            "dmThreads": [],
            "cliffhanger": "",
            "suggestedStrongStart": "",
            "generatedFrom": [],
            "updatedAt": "",
        },
        "partyFocus": [],
        "strongStart": {"text": "", "scene": ""},
        "secrets": [],
        "encounterChecks": {},
        "preflight": {"landingScene": ""},
        "scratchpad": [],
        "debrief": {"stars": "", "wishes": "", "nextDirection": "", "summary": ""},
    }


def sanitize_pipeline(raw):
    base = default_pipeline()
    if not isinstance(raw, dict):
        return base
    try:
        step = max(1, min(8, int(raw.get("step", 1))))
    except (TypeError, ValueError):
        step = 1
    completed = sorted({
        int(s) for s in (raw.get("completedSteps") or [])
        if isinstance(s, (int, float, str)) and str(s).isdigit() and 1 <= int(s) <= 8
    })
    recap_sources = [str(s)[:120] for s in (raw.get("recapSources") or [])[:20] if isinstance(s, str) and s.strip()]
    recap_in = raw.get("recap") if isinstance(raw.get("recap"), dict) else {}
    threads = []
    for t in (recap_in.get("dmThreads") or [])[:50]:
        if isinstance(t, dict) and str(t.get("title") or t.get("detail") or "").strip():
            threads.append({
                "id": str(t.get("id") or f"t{len(threads)}")[:40],
                "title": str(t.get("title") or "")[:160],
                "detail": str(t.get("detail") or "")[:600],
                "done": bool(t.get("done", False)),
            })
    recap = {
        "playerRecap": str(recap_in.get("playerRecap") or "")[:12000],
        "dmThreads": threads,
        "cliffhanger": str(recap_in.get("cliffhanger") or "")[:2000],
        "suggestedStrongStart": str(recap_in.get("suggestedStrongStart") or "")[:2000],
        "generatedFrom": [str(s)[:120] for s in (recap_in.get("generatedFrom") or [])[:20] if isinstance(s, str)],
        "updatedAt": str(recap_in.get("updatedAt") or "")[:40],
    }
    party_focus = [str(p)[:120] for p in (raw.get("partyFocus") or [])[:30] if isinstance(p, str) and p.strip()]
    ss_in = raw.get("strongStart") if isinstance(raw.get("strongStart"), dict) else {}
    strong_start = {
        "text": str(ss_in.get("text") or "")[:4000],
        "scene": str(ss_in.get("scene") or "")[:200],
    }
    secrets = []
    for s in (raw.get("secrets") or [])[:100]:
        if isinstance(s, dict) and str(s.get("text") or "").strip():
            secrets.append({
                "id": str(s.get("id") or f"s{len(secrets)}")[:40],
                "text": str(s.get("text") or "")[:600],
                "revealed": bool(s.get("revealed", False)),
            })
    enc_in = raw.get("encounterChecks") if isinstance(raw.get("encounterChecks"), dict) else {}
    encounter_checks = {str(k)[:120]: bool(v) for k, v in list(enc_in.items())[:100]}
    pf_in = raw.get("preflight") if isinstance(raw.get("preflight"), dict) else {}
    preflight = {"landingScene": str(pf_in.get("landingScene") or "")[:200]}
    allowed_kinds = {"npc", "loot", "world", "ruling", "note"}
    scratchpad = []
    for item in (raw.get("scratchpad") or [])[:300]:
        if isinstance(item, dict) and str(item.get("text") or "").strip():
            kind = item.get("kind") if item.get("kind") in allowed_kinds else "note"
            scratchpad.append({
                "id": str(item.get("id") or f"n{len(scratchpad)}")[:40],
                "kind": kind,
                "text": str(item.get("text") or "")[:1000],
                "promoted": bool(item.get("promoted", False)),
                "ts": str(item.get("ts") or "")[:40],
            })
    deb_in = raw.get("debrief") if isinstance(raw.get("debrief"), dict) else {}
    debrief = {
        "stars": str(deb_in.get("stars") or "")[:4000],
        "wishes": str(deb_in.get("wishes") or "")[:4000],
        "nextDirection": str(deb_in.get("nextDirection") or "")[:4000],
        "summary": str(deb_in.get("summary") or "")[:12000],
    }
    ai = sanitize_ai_config(raw.get("ai"))
    return {
        "step": step,
        "completedSteps": completed,
        "ai": ai,
        "recapSources": recap_sources,
        "recap": recap,
        "partyFocus": party_focus,
        "strongStart": strong_start,
        "secrets": secrets,
        "encounterChecks": encounter_checks,
        "preflight": preflight,
        "scratchpad": scratchpad,
        "debrief": debrief,
    }


def sanitize_foundry_args(command, args):
    if not isinstance(args, dict):
        return {}
    clean = {}
    for k, v in args.items():
        if command == "syncNpc" and k == "image" and isinstance(v, dict) and isinstance(v.get("data"), str):
            clean[k] = {"name": v.get("name"), "bytes": len(v["data"]), "redacted": True}
        elif command == "syncNpc" and k == "biography" and isinstance(v, str) and len(v) > 600:
            clean[k] = v[:600] + f"… ({len(v)} chars)"
        else:
            clean[k] = v
    return clean


def synthetic_foundry_result(command, args, state):
    args = args if isinstance(args, dict) else {}
    if command == "activateScene":
        scene = next((s for s in state.scenes if s.get("id") == args.get("sceneId")), None)
        return {"sceneId": args.get("sceneId"), "name": scene["name"] if scene else str(args.get("sceneId") or "Scene")}
    if command == "togglePause":
        return {"paused": True}
    if command == "addSelectedTokens":
        return {"added": 0}
    if command == "combatAddCustom":
        return {"name": args.get("name") or "Custom Entry"}
    if command == "combatAddByName":
        return {"name": args.get("name") or "Combatant", "linked": True}
    if command == "loadEncounter":
        return {"scene": args.get("scene") or "", "artwork": []}
    if command == "syncNpc":
        stats = args.get("stats") if isinstance(args.get("stats"), dict) else {}
        return {"name": args.get("name") or "NPC", "created": False, "fields": len(stats), "imageSet": bool(args.get("image"))}
    if command == "combatToggleHidden":
        return {"hidden": True}
    if command == "combatToggleDefeated":
        return {"defeated": True}
    return {}


class State:
    def __init__(self):
        self.foundry = None  # the connected Foundry module socket
        self.foundry_info = {}  # world, user, origin
        self.ui_clients = set()
        self.scenes = []  # last scene list sent by Foundry
        self.combat = None  # last combat state sent by Foundry
        self.favorites = JsonStore(DATA_DIR / "favorites.json", dict)  # world key -> [scene ids]
        self.clocks = JsonStore(DATA_DIR / "clocks.json", list)  # progress clocks, shared across worlds
        # artwork shown in Foundry: {"items": [{id, name, src, shown}], "layout": "column" | "row", "view": "corner" | "fullscreen"}
        self.showcase = JsonStore(DATA_DIR / "showcase.json", lambda: {"items": [], "layout": "column"})
        self._normalize_showcase()
        # global 8-step session pipeline state (not scoped per session)
        self.pipeline = JsonStore(DATA_DIR / "pipeline.json", default_pipeline)
        self.pipeline.data = sanitize_pipeline(self.pipeline.data)
        self.debug_store = JsonStore(DATA_DIR / "debug.json", lambda: {"enabled": DEBUG_DEFAULT})
        if DEBUG_ENV is not None:
            self.debug_store.data = {"enabled": DEBUG_DEFAULT}
        self.debug_log = DebugLog(DATA_DIR / "debug.jsonl")

    def _normalize_showcase(self):
        if isinstance(self.showcase.data, list):  # older files held just the items
            self.showcase.data = {"items": self.showcase.data, "layout": "column"}

    def debug_enabled(self):
        return bool(self.debug_store.data.get("enabled"))

    def set_debug(self, enabled):
        was = self.debug_enabled()
        enabled = bool(enabled)
        self.debug_store.data = {"enabled": enabled}
        self.debug_store.save()
        if was and not enabled:
            # Discard in-memory debug edits and restore real persisted data
            self.favorites.reload()
            self.clocks.reload()
            self.showcase.reload()
            self._normalize_showcase()
            self.pipeline.reload()
            self.pipeline.data = sanitize_pipeline(self.pipeline.data)

    async def record_debug(self, target, action, summary, *, path=None, diff=None, payload=None):
        entry = self.debug_log.append(target, action, summary, path=path, diff=diff, payload=payload)
        await self.broadcast({"type": "debugEntry", "entry": entry, "count": self.debug_log.count()})
        return entry

    def world_key(self):
        return self.foundry_info.get("worldId") or self.foundry_info.get("world")

    def world_favorites(self):
        key = self.world_key()
        return list(self.favorites.data.get(key, [])) if key else []

    def toggle_favorite(self, scene_id):
        key = self.world_key()
        if not key or not isinstance(scene_id, str):
            return
        ids = self.favorites.data.setdefault(key, [])
        if scene_id in ids:
            ids.remove(scene_id)
        else:
            ids.append(scene_id)
        if not self.debug_enabled():
            self.favorites.save()

    def set_clocks(self, clocks):
        if not isinstance(clocks, list):
            return
        valid = []
        for c in clocks[:100]:
            if not isinstance(c, dict) or not isinstance(c.get("id"), str):
                continue
            try:
                segments = max(2, min(12, int(c.get("segments", 4))))
                filled = max(0, min(segments, int(c.get("filled", 0))))
            except (TypeError, ValueError):
                continue
            valid.append({"id": c["id"][:40], "name": str(c.get("name") or "Clock")[:80],
                          "segments": segments, "filled": filled, "visible": c.get("visible", True) is not False})
        self.clocks.data = valid
        if not self.debug_enabled():
            self.clocks.save()

    def set_showcase(self, showcase):
        if not isinstance(showcase, dict) or not isinstance(showcase.get("items"), list):
            return
        items = [
            {"id": i["id"][:40], "name": str(i.get("name") or "")[:80], "src": i["src"][:500], "shown": i.get("shown") is not False}
            for i in showcase["items"][:50]
            if isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("src"), str) and i["src"]
        ]
        layout = "row" if showcase.get("layout") == "row" else "column"
        view = "fullscreen" if showcase.get("view") == "fullscreen" else "corner"
        self.showcase.data = {"items": items, "layout": layout, "view": view}
        if not self.debug_enabled():
            self.showcase.save()

    def set_pipeline(self, pipeline):
        self.pipeline.data = sanitize_pipeline(pipeline)
        if not self.debug_enabled():
            self.pipeline.save()

    def snapshot(self):
        return {
            "type": "state",
            "foundryConnected": self.foundry is not None,
            "foundry": self.foundry_info,
            "scenes": self.scenes,
            "combat": self.combat,
            "favorites": self.world_favorites(),
            "clocks": self.clocks.data,
            "showcase": self.showcase.data,
            "pipeline": self.pipeline.data,
            "debug": self.debug_enabled(),
            "debugLogCount": self.debug_log.count(),
            "debugLogPath": str(self.debug_log.path),
        }

    async def broadcast(self, message):
        data = json.dumps(message)
        for ws in list(self.ui_clients):
            try:
                await ws.send_str(data)
            except ConnectionError:
                self.ui_clients.discard(ws)


def origin_allowed(request):
    origin = request.headers.get("Origin")
    if not origin:
        return True  # non-browser clients
    return urlparse(origin).hostname in ALLOWED_HOSTS


async def foundry_ws(request):
    state = request.app["state"]
    if not origin_allowed(request):
        raise web.HTTPForbidden(text="Origin not allowed")

    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)

    if state.foundry is not None and not state.foundry.closed:
        await state.foundry.close(message=b"Replaced by a newer Foundry connection")
    state.foundry = ws
    log.info("Foundry connected")

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except json.JSONDecodeError:
                continue

            kind = data.get("type")
            if kind == "hello":
                state.foundry_info = {
                    "world": data.get("world"),
                    "worldId": data.get("worldId"),
                    "user": data.get("user"),
                    "origin": data.get("origin"),
                    "version": data.get("version"),
                }
                log.info("Foundry world: %s (v%s)", data.get("world"), data.get("version"))
                await state.broadcast(state.snapshot())
                if state.debug_enabled():
                    await state.record_debug(
                        "foundry", "foundry.helloSyncSkipped",
                        f"Skipped initial clocks ({len(state.clocks.data)}) and showcase ({len(state.showcase.data.get('items', []))}) push on Foundry hello",
                        payload={"world": data.get("world")},
                    )
                else:
                    await ws.send_str(json.dumps({"type": "clocks", "clocks": state.clocks.data}))
                    await ws.send_str(json.dumps({"type": "showcase", "showcase": state.showcase.data}))
            elif kind == "scenes":
                state.scenes = data.get("scenes", [])
                await state.broadcast({"type": "scenes", "scenes": state.scenes})
            elif kind == "combat":
                state.combat = data.get("combat")
                await state.broadcast({"type": "combat", "combat": state.combat})
            elif kind == "result":
                await state.broadcast(data)
    finally:
        if state.foundry is ws:
            state.foundry = None
            state.foundry_info = {}
            state.combat = None
            log.info("Foundry disconnected")
            await state.broadcast(state.snapshot())
    return ws


async def ui_ws(request):
    state = request.app["state"]
    if not origin_allowed(request):
        raise web.HTTPForbidden(text="Origin not allowed")

    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=32 * 1024 * 1024)  # NPC images pass through
    await ws.prepare(request)
    state.ui_clients.add(ws)
    await ws.send_str(json.dumps(state.snapshot()))

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except json.JSONDecodeError:
                continue

            if data.get("type") == "command":
                command = data.get("command")
                args = data.get("args") or {}
                if state.debug_enabled() and command not in READONLY_FOUNDRY_COMMANDS:
                    clean_args = sanitize_foundry_args(command, args)
                    await state.record_debug(
                        "foundry", f"foundry.command.{command}",
                        f"Intercepted Foundry command '{command}'",
                        payload=clean_args,
                    )
                    await ws.send_str(json.dumps({
                        "type": "result",
                        "requestId": data.get("requestId"),
                        "ok": True,
                        "dryRun": True,
                        "result": synthetic_foundry_result(command, args, state),
                    }))
                    continue
                if state.foundry is None:
                    await ws.send_str(json.dumps({
                        "type": "result",
                        "requestId": data.get("requestId"),
                        "ok": False,
                        "error": "Foundry is not connected",
                    }))
                    continue
                await state.foundry.send_str(json.dumps(data))
            elif data.get("type") == "toggleFavorite":
                state.toggle_favorite(data.get("sceneId"))
                await state.broadcast({"type": "favorites", "favorites": state.world_favorites()})
            elif data.get("type") == "setClocks":
                state.set_clocks(data.get("clocks"))
                await state.broadcast({"type": "clocks", "clocks": state.clocks.data})
                if state.debug_enabled():
                    await state.record_debug(
                        "foundry", "foundry.setClocks",
                        f"Would push {len(state.clocks.data)} clock(s) to Foundry (kept in-memory only)",
                        payload={"clocks": state.clocks.data},
                    )
                elif state.foundry is not None:
                    await state.foundry.send_str(json.dumps({"type": "clocks", "clocks": state.clocks.data}))
            elif data.get("type") == "setShowcase":
                state.set_showcase(data.get("showcase"))
                message = json.dumps({"type": "showcase", "showcase": state.showcase.data})
                await state.broadcast({"type": "showcase", "showcase": state.showcase.data})
                if state.debug_enabled():
                    shown = sum(1 for i in state.showcase.data.get("items", []) if i.get("shown"))
                    await state.record_debug(
                        "foundry", "foundry.setShowcase",
                        f"Would push showcase ({shown} shown, {state.showcase.data.get('layout')}/{state.showcase.data.get('view')}) to Foundry (kept in-memory only)",
                        payload=state.showcase.data,
                    )
                elif state.foundry is not None:
                    await state.foundry.send_str(message)
            elif data.get("type") == "setPipeline":
                state.set_pipeline(data.get("pipeline"))
                await state.broadcast({"type": "pipeline", "pipeline": state.pipeline.data})
            elif data.get("type") == "setDebug":
                state.set_debug(data.get("enabled"))
                await state.broadcast(state.snapshot())
    finally:
        state.ui_clients.discard(ws)
    return ws


# ------------------------------------------------------------------ vault

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
META_RE = re.compile(r"^\*\*(Type|Difficulty|Duration|Location)\*\*:\s*(.+)$")
NPC_FIELD_RE = re.compile(r"^\*\*(Race|Occupation|Faction|Location)(?::\*\*|\*\*:)\s*(.+)$")
# headings, tables, rules, quotes, embeds, URLs, bold-only lines and "**Label:**" lines don't make a summary
NPC_SKIP_RE = re.compile(r"^(#|\||---|>|!\[|https?://|\*\*[^*]+\*\*$|\*\*[^*]+(:\*\*|\*\*:)|\w+:\s)")
NPC_TABLE_RE = re.compile(r"^\|\s*(Class/Role|Faction|Location)\s*\|\s*(.+?)\s*\|$")


def natural_key(name):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def list_sessions():
    if SESSIONS_DIR is None or not SESSIONS_DIR.is_dir():
        return []
    return sorted((p.stem for p in SESSIONS_DIR.glob("*.md")), key=natural_key)


def section_links(text, title):
    """Wikilink targets under the heading named `title`, until the next heading of the same or higher level."""
    links, level = [], None
    for line in text.splitlines():
        heading = HEADING_RE.match(line)
        if heading:
            if level is not None and len(heading.group(1)) <= level:
                break
            if level is None and heading.group(2).strip().lower() == title:
                level = len(heading.group(1))
            continue
        if level is not None:
            links += [m.group(1).strip() for m in WIKILINK_RE.finditer(line)]
    return list(dict.fromkeys(links))


def resolve_note(target):
    """Find a vault note the way Obsidian resolves [[target]]: by path, else by file name."""
    if VAULT_DIR is None:
        return None
    direct = (VAULT_DIR / target).with_suffix(".md")
    if direct.is_file() and VAULT_DIR in direct.resolve().parents:
        return direct
    name = Path(target).name + ".md"
    matches = [p for p in VAULT_DIR.rglob(name) if not p.relative_to(VAULT_DIR).parts[0] in ("books", ".obsidian", ".trash")]
    # prefer notes next to the session's act
    matches.sort(key=lambda p: (SESSIONS_DIR.parent not in p.parents, len(p.parts)))
    return matches[0] if matches else None


def parse_encounter(name, path):
    meta, body, title = {}, [], name
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        heading = HEADING_RE.match(line)
        if heading and len(heading.group(1)) == 1 and title == name and not body:
            title = re.sub(r"^Encounter\s*-\s*", "", heading.group(2))
            continue
        field = META_RE.match(line.strip())
        if field and not any(l.startswith("## ") for l in body):
            meta[field.group(1).lower()] = field.group(2)
            continue
        body.append(line)
    scene, npcs, section = "", [], None
    for line in text.splitlines():
        heading = HEADING_RE.match(line)
        if heading:
            section = heading.group(2).strip().lower()
            continue
        field = re.match(r"^\s*(?:\*\*)?(Scene|NPCs)(?:\*\*)?\s*:\s*(?:\*\*)?\s*(.*?)\s*$", line, re.I)
        kind, value = (field.group(1).lower(), field.group(2)) if field else (section, line)
        links = [m.group(1).strip() for m in WIKILINK_RE.finditer(value)]
        if kind == "scene" and not scene:
            scene = links[0] if links else value.strip().lstrip("- ").strip()
        elif kind == "npcs":
            npcs.extend(links or [n.strip().lstrip("- ").strip() for n in value.split(",") if n.strip()])
    return {"name": name, "title": title, "found": True, "meta": meta,
            "scene": scene, "npcs": list(dict.fromkeys(npcs)),
            "path": str(path.relative_to(VAULT_DIR)), "markdown": "\n".join(body).strip()}


async def api_sessions(_request):
    return web.json_response({"sessions": list_sessions()})


async def api_encounters(request):
    session = request.query.get("session", "")
    if session not in list_sessions():
        raise web.HTTPNotFound(text="No such session")
    text = (SESSIONS_DIR / f"{session}.md").read_text(encoding="utf-8")
    encounters = []
    for target in section_links(text, "encounters"):
        path = resolve_note(target)
        encounters.append(parse_encounter(Path(target).name, path) if path else
                          {"name": Path(target).name, "title": Path(target).name, "found": False})
    return web.json_response({"session": session, "encounters": encounters})


async def api_note(request):
    session = request.query.get("session", "")
    if session not in list_sessions():
        raise web.HTTPNotFound(text="No such session")
    text = (SESSIONS_DIR / f"{session}.md").read_text(encoding="utf-8")
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)  # drop frontmatter
    return web.json_response({"session": session, "markdown": text.strip()})


async def api_vault_note(request):
    target = request.query.get("target", "").strip()
    path = resolve_note(target) if target else None
    if not path:
        raise web.HTTPNotFound(text=f"No note named {target}")
    text = re.sub(r"\A---\n.*?\n---\n", "", path.read_text(encoding="utf-8"), flags=re.S)
    return web.json_response({"target": target, "title": path.stem,
                              "path": str(path.relative_to(VAULT_DIR)), "markdown": text.strip()})


def parse_npc(path):
    fields = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        match = NPC_FIELD_RE.match(line) or NPC_TABLE_RE.match(line)
        if match:
            key = "occupation" if match.group(1) == "Class/Role" else match.group(1).lower()
            fields.setdefault(key, match.group(2).strip())
        elif "summary" not in fields:
            text = re.sub(r"^([-*+]|\d+\.)\s+", "", line)
            if re.search(r"[a-z]{3}", text) and not NPC_SKIP_RE.match(text):
                fields["summary"] = text
    target = str(path.relative_to(VAULT_DIR).with_suffix(""))
    return {"name": path.stem, "target": target, **fields}


SIZES = {"tiny": "tiny", "small": "sm", "medium": "med", "large": "lg", "huge": "huge", "gargantuan": "grg"}
ABILITIES = ["str", "dex", "con", "int", "wis", "cha"]


def parse_stats(text):
    """Best-effort 5e stat block fields from a note; the first match of each wins."""
    stats = {}
    lines = [re.sub(r"[*_]", "", line).strip() for line in text.splitlines()]
    for i, line in enumerate(lines):
        if "ac" not in stats and (m := re.search(r"\b(?:AC|Armor Class)\s*:?\s*(\d+)", line)):
            stats["ac"] = int(m.group(1))
        if "hp" not in stats and (m := re.search(r"\b(?:HP|Hit Points)\s*:?\s*(\d+)(?:\s*\(([\dd+\- ]+)\))?", line)):
            stats["hp"] = int(m.group(1))
            if m.group(2):
                stats["hpFormula"] = m.group(2).replace(" ", "")
        if "cr" not in stats and (m := re.search(r"\b(?:CR|Challenge(?: Rating)?)\s*:?\s*(\d+(?:/\d+)?)\b", line)):
            num, _, den = m.group(1).partition("/")
            stats["cr"] = int(num) / int(den) if den else int(num)
        if "speed" not in stats and (m := re.search(r"\bSpeed\s*:?\s*(\d+)\s*ft", line)):
            stats["speed"] = int(m.group(1))
            if fly := re.search(r"\bfly\s*(\d+)", line):
                stats["fly"] = int(fly.group(1))
        if "size" not in stats and (m := re.match(r"^(Tiny|Small|Medium|Large|Huge|Gargantuan)\s+([A-Za-z]+)(?:\s*\(([^)]*)\))?\s*,\s*(.+)$", line, re.I)):
            stats["size"] = SIZES[m.group(1).lower()]
            stats["type"] = m.group(2).lower()
            if m.group(3):
                stats["subtype"] = m.group(3)
            stats["alignment"] = m.group(4).strip()
        if "abilities" not in stats and re.match(r"^\|\s*STR\s*\|\s*DEX\s*\|", line, re.I):
            for row in lines[i + 1:i + 3]:
                scores = [int(m.group(1)) for m in re.finditer(r"\|\s*(\d+)", row)]
                if len(scores) >= 6:
                    stats["abilities"] = dict(zip(ABILITIES, scores[:6]))
                    break
    return stats


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif"}
IMAGE_EMBED_RE = re.compile(r"!\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]|!\[[^\]]*\]\(([^)\s]+)\)")


def resolve_file(target):
    """A vault file by path, else by file name, the way Obsidian resolves embeds."""
    if VAULT_DIR is None:
        return None
    direct = VAULT_DIR / target
    if direct.is_file() and VAULT_DIR in direct.resolve().parents:
        return direct
    name = Path(target).name
    return next((p for p in VAULT_DIR.rglob(name) if p.relative_to(VAULT_DIR).parts[0] not in ("books", ".obsidian", ".trash")), None)


def first_image(text):
    for m in IMAGE_EMBED_RE.finditer(text):
        target = m.group(1) or m.group(2)
        if re.match(r"^[a-z]+:", target) or Path(target).suffix.lower() not in IMAGE_EXTS:
            continue  # URLs and attachments that aren't in the vault
        path = resolve_file(target.strip())
        if path:
            return str(path.relative_to(VAULT_DIR))
    return None


async def api_vault_file(request):
    path = resolve_file(request.query.get("path", ""))
    if not path or path.suffix.lower() not in IMAGE_EXTS:
        raise web.HTTPNotFound(text="No such image")
    return web.FileResponse(path)


async def api_npc(request):
    target = request.query.get("target", "")
    path = resolve_note(target) if target else None
    if not path or NPCS_DIR not in path.parents:
        raise web.HTTPNotFound(text=f"No NPC note named {target}")
    text = re.sub(r"\A---\n.*?\n---\n", "", path.read_text(encoding="utf-8"), flags=re.S).strip()
    return web.json_response({"name": path.stem, "markdown": text, "stats": parse_stats(text), "image": first_image(text)})


async def api_npcs(_request):
    paths = NPCS_DIR.rglob("*.md") if NPCS_DIR is not None and NPCS_DIR.is_dir() else []
    npcs = sorted((parse_npc(p) for p in paths), key=lambda n: natural_key(n["name"]))
    return web.json_response({"npcs": npcs})


def player_dashboard():
    """Player and class per character from the Player Dashboard note: "## Rob" then "**Dana - artificer**"."""
    path = PLAYERS_DIR / f"{PLAYER_DASHBOARD}.md"
    players, player = [], None
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            heading = re.match(r"^##\s+(.+?)\s*$", line)
            if heading:
                player = heading.group(1)
                continue
            bold = re.match(r"^\*\*(.+?)\*\*\s*$", line.strip())
            if player and bold:
                character, _, cls = bold.group(1).rpartition(" - ")
                character = re.sub(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", r"\1", character)
                players.append({"player": player, "character": character, "class": cls})
                player = None
    return players


def parse_player(path, dashboard):
    text = path.read_text(encoding="utf-8")
    info = {"name": path.stem, "target": str(path.relative_to(VAULT_DIR).with_suffix(""))}
    entry = next((d for d in dashboard if d["character"] and path.stem.lower().startswith(d["character"].lower())), None)
    if entry:
        info.update(player=entry["player"], **{"class": entry["class"]})
    else:
        # "# Rob - Dana", "## Chris" or "**Chase**" near the top of the note
        for line in text.splitlines()[:30]:
            match = re.match(r"^(?:#{1,2}\s+([A-Z]\w+)\s+-\s|##\s+([A-Z]\w+)\s*$|\*\*([A-Z]\w+)\*\*\s*$)", line.strip())
            if match:
                info["player"] = next(g for g in match.groups() if g)
                cls = next((d["class"] for d in dashboard if d["player"] == info["player"]), None)
                if cls:
                    info["class"] = cls
                break
    role = re.search(r"^\|\s*\**Class\s*/\s*Role\**\s*\|\s*(.+?)\s*\|", text, re.M)
    if role:
        info["role"] = role.group(1)

    # open checklist items under an "Active ..." heading
    storylines, active = [], False
    for line in text.splitlines():
        heading = HEADING_RE.match(line)
        if heading:
            active = "active" in heading.group(2).lower()
        elif active:
            item = re.match(r"^\s*[-*]\s+\[ \]\s+(?:\*\*(.+?)\*\*|(.+))", line)
            if item:
                storylines.append((item.group(1) or item.group(2)).strip())
    info["storylines"] = storylines
    return info


async def api_players(_request):
    if PLAYERS_DIR is None or not PLAYERS_DIR.is_dir():
        return web.json_response({"players": [], "dashboard": None})
    dashboard = player_dashboard()
    paths = [p for p in PLAYERS_DIR.rglob("*.md") if p.stem != PLAYER_DASHBOARD]
    players = sorted((parse_player(p, dashboard) for p in paths), key=lambda n: natural_key(n["name"]))
    has_dashboard = (PLAYERS_DIR / f"{PLAYER_DASHBOARD}.md").is_file()
    return web.json_response({"players": players,
                              "dashboard": (PLAYERS_DIR / PLAYER_DASHBOARD).relative_to(VAULT_DIR).as_posix() if has_dashboard else None})


def link_snippet(line):
    """A line of a note, trimmed for showing why two nodes are connected."""
    text = re.sub(r"^\s*([-*+]|\d+\.)\s+(\[.\]\s+)?", "", line).strip()
    return text if len(text) <= 240 else text[:237].rstrip() + "…"


def build_relations():
    """Nodes for every NPC, player, faction and location note, edges for the [[links]] between them."""
    paths = [(p, kind) for folder, kind, skip in MAP_FOLDERS if folder is not None and folder.is_dir()
             for p in folder.rglob("*.md") if p.stem not in skip]
    by_target, by_name = {}, {}
    nodes = []
    for path, kind in paths:
        target = str(path.relative_to(VAULT_DIR).with_suffix("")).replace("\\", "/")
        node = {"id": target, "name": path.stem, "type": kind}
        nodes.append((node, path))
        by_target[target.lower()] = node
        by_name.setdefault(path.stem.lower(), node)

    def resolve(link):
        link = link.strip().replace("\\", "/")
        return by_target.get(link.lower()) or by_name.get(link.split("/")[-1].lower())

    edges = {}
    for node, path in nodes:
        text = path.read_text(encoding="utf-8")
        image = first_image(text)
        if image:
            node["image"] = image.replace("\\", "/")
        heading = ""
        for line in text.splitlines():
            match = HEADING_RE.match(line)
            if match:
                heading = match.group(2).lower()
                continue
            field = NPC_FIELD_RE.match(line.strip()) or NPC_TABLE_RE.match(line.strip())
            if field and field.group(1) == "Faction":
                kind = "member"
            elif field and field.group(1) == "Location":
                kind = "location"
            elif "knows" in heading:
                kind = "knows"
            else:
                kind = "link"
            for m in WIKILINK_RE.finditer(line):
                other = resolve(m.group(1))
                if not other or other is node:
                    continue
                key = tuple(sorted((node["id"], other["id"])))
                edge = edges.setdefault(key, {"id": "|".join(key), "source": key[0], "target": key[1], "kinds": [], "evidence": []})
                if kind not in edge["kinds"]:
                    edge["kinds"].append(kind)
                item = {"from": node["id"], "kind": kind, "text": link_snippet(line)}
                if item not in edge["evidence"] and len(edge["evidence"]) < 8:
                    edge["evidence"].append(item)
    return {"nodes": [n for n, _ in nodes], "edges": list(edges.values())}


relations_cache = {"key": None, "value": None}

ROLL_HEADING_RE = re.compile(r"^(.*?)\s*\((d\d+)\b,?\s*(.*?)\)\s*$")


def table_cells(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


async def api_improv(_request):
    """Every "## Title (dN)" heading in the improv note that is followed by a table."""
    if IMPROV_NOTE is None or not IMPROV_NOTE.is_file():
        return web.json_response({"tables": [], "note": None})
    tables, current, intro = [], None, []
    for line in IMPROV_NOTE.read_text(encoding="utf-8").splitlines():
        heading = HEADING_RE.match(line)
        if heading:
            current = None
            roll = ROLL_HEADING_RE.match(heading.group(2))
            if roll:
                current = {"title": roll.group(1), "die": roll.group(2), "hint": roll.group(3), "columns": [], "rows": [], "intro": []}
                tables.append(current)
            continue
        if not current:
            continue
        if line.strip().startswith("|"):
            cells = table_cells(line)
            if all(re.fullmatch(r":?-+:?", c) for c in cells):
                continue
            if not current["columns"]:
                current["columns"] = cells[1:]
            else:
                current["rows"].append(cells[1:])
        elif line.strip() and not current["rows"]:
            current["intro"].append(line.strip())
    tables = [{**t, "intro": " ".join(t["intro"]), "split": "twice" in t["hint"].lower()} for t in tables if t["rows"]]
    note = str(IMPROV_NOTE.relative_to(VAULT_DIR).with_suffix("")).replace("\\", "/")
    return web.json_response({"tables": tables, "note": note})


async def api_relations(request):
    files = [p for folder, _, _ in MAP_FOLDERS if folder is not None and folder.is_dir() for p in folder.rglob("*.md")]
    key = tuple(sorted((str(p), p.stat().st_mtime_ns) for p in files))
    if relations_cache["key"] != key:
        relations_cache["value"] = build_relations()
        relations_cache["key"] = key
    graph = relations_cache["value"]

    # nodes the selected session note links to
    session, linked = request.query.get("session", ""), []
    if session in list_sessions():
        names = {n["name"].lower(): n["id"] for n in graph["nodes"]}
        ids = {n["id"].lower(): n["id"] for n in graph["nodes"]}
        text = (SESSIONS_DIR / f"{session}.md").read_text(encoding="utf-8")
        for m in WIKILINK_RE.finditer(text):
            link = m.group(1).strip().replace("\\", "/")
            node = ids.get(link.lower()) or names.get(link.split("/")[-1].lower())
            if node and node not in linked:
                linked.append(node)
    return web.json_response({**graph, "session": linked})


# ------------------------------------------------------ vault write & LLM

FRONTMATTER_RE = re.compile(r"\A(---\n.*?\n---\n)", re.S)
ILLEGAL_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_vault_path(path):
    """Ensure a resolved path stays inside VAULT_DIR."""
    if VAULT_DIR is None or path is None:
        return False
    vault_root = VAULT_DIR.resolve()
    resolved = path.resolve()
    return resolved == vault_root or vault_root in resolved.parents


def safe_filename(name):
    cleaned = ILLEGAL_FILENAME_RE.sub("", str(name or "")).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned or cleaned in (".", ".."):
        return ""
    return cleaned[:100]


def atomic_write_text(path, text, crlf=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n")
    if crlf:
        normalized = normalized.replace("\n", "\r\n")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(normalized, encoding="utf-8")
    tmp.replace(path)


def split_frontmatter(text):
    normalized = text.replace("\r\n", "\n")
    match = FRONTMATTER_RE.match(normalized)
    if match:
        return match.group(1), normalized[match.end():]
    return "", normalized


def read_markdown_section(text, heading):
    """Return the trimmed body of the first heading matching `heading` (case-insensitive)."""
    _, body = split_frontmatter(text)
    lines = body.splitlines()
    target = heading.strip().lower()
    level, start, end = None, None, len(lines)
    for i, line in enumerate(lines):
        m = HEADING_RE.match(line)
        if not m:
            continue
        if level is None and m.group(2).strip().lower() == target:
            level, start = len(m.group(1)), i + 1
        elif level is not None and len(m.group(1)) <= level:
            end = i
            break
    if start is None:
        return ""
    return "\n".join(lines[start:end]).strip()


def upsert_markdown_section(text, heading, content, level=2):
    """Replace the body of `## heading` in-place, or append it if missing. Preserves frontmatter."""
    fm, body = split_frontmatter(text)
    lines = body.splitlines()
    target = heading.strip().lower()
    matched_level, heading_idx, end_idx = None, None, len(lines)
    for i, line in enumerate(lines):
        m = HEADING_RE.match(line)
        if not m:
            continue
        if matched_level is None and m.group(2).strip().lower() == target:
            matched_level, heading_idx = len(m.group(1)), i
        elif matched_level is not None and len(m.group(1)) <= matched_level:
            end_idx = i
            break

    clean = content.replace("\r\n", "\n").strip()
    section_lines = ["", *clean.splitlines(), ""] if clean else [""]
    if heading_idx is not None:
        new_lines = lines[:heading_idx + 1] + section_lines + lines[end_idx:]
    else:
        while lines and not lines[-1].strip():
            lines.pop()
        prefix = [*lines, ""] if lines else []
        new_lines = prefix + [f"{'#' * level} {heading.strip()}", *section_lines]

    result = "\n".join(new_lines).rstrip() + "\n"
    return fm + result


def upsert_encounter_fields(text, scene="", npcs=None):
    """Set canonical **Scene** and **NPCs** fields before the first ## heading."""
    fm, body = split_frontmatter(text)
    lines = body.splitlines()
    first_h2 = next((i for i, l in enumerate(lines) if re.match(r"^##\s+", l)), len(lines))
    top, rest = lines[:first_h2], lines[first_h2:]

    field_re = re.compile(r"^\s*(?:\*\*)?(Scene|NPCs)(?:\*\*)?\s*:\s*", re.I)
    top = [l for l in top if not field_re.match(l)]

    new_fields = []
    clean_scene = str(scene or "").strip()
    if clean_scene:
        new_fields.append(f"**Scene**: {clean_scene}")
    clean_npcs = []
    for n in (npcs or []):
        name = str(n or "").strip()
        if not name:
            continue
        if not (name.startswith("[[") and name.endswith("]]")):
            name = f"[[{name}]]"
        if name not in clean_npcs:
            clean_npcs.append(name)
    if clean_npcs:
        new_fields.append(f"**NPCs**: {', '.join(clean_npcs)}")

    # insert right after the leading # Title (and any immediately following blank line)
    insert_at = 0
    for i, l in enumerate(top):
        if re.match(r"^#\s+", l):
            insert_at = i + 1
            break
    while insert_at < len(top) and not top[insert_at].strip():
        insert_at += 1

    if new_fields:
        before = top[:insert_at]
        after = top[insert_at:]
        if before and before[-1].strip():
            before.append("")
        if after and after[0].strip():
            new_fields.append("")
        top = before + new_fields + after

    while top and not top[-1].strip():
        top.pop()
    combined = (top + [""] + rest) if (top and rest) else (top + rest)
    return fm + "\n".join(combined).rstrip() + "\n"


def require_origin(request):
    if not origin_allowed(request):
        raise web.HTTPForbidden(text="Origin not allowed")


def make_unified_diff(old_text, new_text, rel_path):
    old_lines = old_text.replace("\r\n", "\n").splitlines(keepends=True)
    new_lines = new_text.replace("\r\n", "\n").splitlines(keepends=True)
    diff = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{rel_path}", tofile=f"b/{rel_path}", n=2))
    return diff or "(no changes)"


async def api_debug_log(request):
    state = request.app["state"]
    try:
        limit = max(1, min(1000, int(request.query.get("limit", 200))))
    except ValueError:
        limit = 200
    return web.json_response({
        "enabled": state.debug_enabled(),
        "path": str(state.debug_log.path),
        "count": state.debug_log.count(),
        "entries": state.debug_log.read(limit=limit),
    })


async def api_debug_clear(request):
    require_origin(request)
    state = request.app["state"]
    state.debug_log.clear()
    await state.broadcast({"type": "debugCleared", "count": 0})
    return web.json_response({"ok": True, "count": 0})


async def api_pipeline_session_sections(request):
    session = request.query.get("session", "")
    if session not in list_sessions():
        raise web.HTTPNotFound(text="No such session")
    text = (SESSIONS_DIR / f"{session}.md").read_text(encoding="utf-8")
    headings = ["Recap", "Strong Start", "Secrets & Clues", "Live Notes", "Debrief"]
    return web.json_response({
        "session": session,
        "sections": {h: read_markdown_section(text, h) for h in headings},
    })


async def api_vault_session_section(request):
    require_origin(request)
    state = request.app["state"]
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise web.HTTPBadRequest(text="Invalid JSON")
    session = str(data.get("session") or "").strip()
    heading = re.sub(r"[\r\n#]+", "", str(data.get("heading") or "")).strip()
    content = str(data.get("content") or "")
    if session not in list_sessions():
        raise web.HTTPNotFound(text=f"No such session: {session}")
    if not heading:
        raise web.HTTPBadRequest(text="Heading is required")
    path = SESSIONS_DIR / f"{session}.md"
    if not safe_vault_path(path):
        raise web.HTTPForbidden(text="Invalid vault path")
    original = path.read_text(encoding="utf-8")
    updated = upsert_markdown_section(original, heading, content)
    rel = str(path.relative_to(VAULT_DIR)).replace("\\", "/")
    if state.debug_enabled():
        await state.record_debug(
            "obsidian", "vault.session_section",
            f"Would upsert ## {heading} in {rel}",
            path=rel,
            diff=make_unified_diff(original, updated, rel),
        )
        return web.json_response({"ok": True, "dryRun": True, "session": session, "heading": heading, "path": rel})
    atomic_write_text(path, updated, crlf="\r\n" in original)
    relations_cache["key"] = None
    return web.json_response({"ok": True, "session": session, "heading": heading, "path": rel})


async def api_vault_session_create(request):
    require_origin(request)
    state = request.app["state"]
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise web.HTTPBadRequest(text="Invalid JSON")
    name = safe_filename(data.get("name"))
    content = str(data.get("content") or "")
    overwrite = bool(data.get("overwrite", False))
    if not name:
        raise web.HTTPBadRequest(text="Valid session name is required")
    if SESSIONS_DIR is None:
        raise web.HTTPBadRequest(text="No vault configured")
    path = SESSIONS_DIR / f"{name}.md"
    if not safe_vault_path(path):
        raise web.HTTPForbidden(text="Invalid vault path")
    if path.exists() and not overwrite:
        raise web.HTTPConflict(text=f"Session note '{name}' already exists")
    rel = str(path.relative_to(VAULT_DIR)).replace("\\", "/")
    body = content.rstrip() + "\n"
    if state.debug_enabled():
        await state.record_debug(
            "obsidian", "vault.session_create",
            f"Would create session note {rel}",
            path=rel,
            diff=body,
        )
        return web.json_response({
            "ok": True, "dryRun": True, "session": name, "path": rel, "sessions": list_sessions(),
        })
    atomic_write_text(path, body)
    relations_cache["key"] = None
    return web.json_response({
        "ok": True,
        "session": name,
        "path": rel,
        "sessions": list_sessions(),
    })


async def api_vault_npc_create(request):
    require_origin(request)
    state = request.app["state"]
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise web.HTTPBadRequest(text="Invalid JSON")
    name = safe_filename(data.get("name"))
    if not name:
        raise web.HTTPBadRequest(text="Valid NPC name is required")
    if NPCS_DIR is None:
        raise web.HTTPBadRequest(text="No vault configured")
    path = NPCS_DIR / f"{name}.md"
    if not safe_vault_path(path):
        raise web.HTTPForbidden(text="Invalid vault path")
    if path.exists():
        raise web.HTTPConflict(text=f"NPC note '{name}' already exists")

    lines = [f"# {name}", ""]
    for label, key in [("Race", "race"), ("Occupation", "occupation"), ("Faction", "faction"), ("Location", "location")]:
        val = str(data.get(key) or "").strip()
        if val:
            lines.append(f"**{label}**: {val}")
    notes = str(data.get("notes") or "").strip()
    if len(lines) > 2:
        lines.append("")
    lines.extend(["## Notes", "", notes or "_Improvised during session._", ""])
    body = "\n".join(lines)
    target = str(path.relative_to(VAULT_DIR).with_suffix("")).replace("\\", "/")
    rel = str(path.relative_to(VAULT_DIR)).replace("\\", "/")
    if state.debug_enabled():
        await state.record_debug(
            "obsidian", "vault.npc_create",
            f"Would create NPC note {rel}",
            path=rel,
            diff=body,
        )
        return web.json_response({"ok": True, "dryRun": True, "name": name, "target": target, "path": rel})
    atomic_write_text(path, body)
    relations_cache["key"] = None
    return web.json_response({"ok": True, "name": name, "target": target, "path": rel})


async def api_vault_encounter_meta(request):
    require_origin(request)
    state = request.app["state"]
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise web.HTTPBadRequest(text="Invalid JSON")
    rel = str(data.get("path") or "").strip()
    if not rel:
        raise web.HTTPBadRequest(text="Encounter path is required")
    if VAULT_DIR is None:
        raise web.HTTPBadRequest(text="No vault configured")
    path = VAULT_DIR / rel
    if not safe_vault_path(path) or not path.is_file() or path.suffix.lower() != ".md":
        raise web.HTTPNotFound(text="Encounter note not found")
    scene = str(data.get("scene") or "").strip()
    raw_npcs = data.get("npcs")
    if isinstance(raw_npcs, str):
        npcs = [n.strip() for n in raw_npcs.split(",") if n.strip()]
    elif isinstance(raw_npcs, list):
        npcs = [str(n).strip() for n in raw_npcs if str(n).strip()]
    else:
        npcs = []
    original = path.read_text(encoding="utf-8")
    updated = upsert_encounter_fields(original, scene=scene, npcs=npcs)
    rel_norm = str(path.relative_to(VAULT_DIR)).replace("\\", "/")
    if state.debug_enabled():
        await state.record_debug(
            "obsidian", "vault.encounter_meta",
            f"Would update Scene/NPCs in {rel_norm}",
            path=rel_norm,
            diff=make_unified_diff(original, updated, rel_norm),
            payload={"scene": scene, "npcs": npcs},
        )
        return web.json_response({"ok": True, "dryRun": True, "path": rel_norm, "scene": scene, "npcs": npcs})
    atomic_write_text(path, updated, crlf="\r\n" in original)
    relations_cache["key"] = None
    return web.json_response({"ok": True, "encounter": parse_encounter(path.stem, path)})


def _strip_json_fences(text):
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.S).strip()


def _parse_json_object(text):
    cleaned = _strip_json_fences(text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Fallback: extract outermost JSON object if CLI printed preamble/epilogue text
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(cleaned[start:end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("No JSON object found")


def parse_ai_output(stdout_text, harness="ai"):
    """Extract structured JSON from any CLI harness output (NDJSON stream, envelope, raw JSON, or fenced JSON)."""
    text = (stdout_text or "").strip()
    if not text:
        raise RuntimeError(f"{harness} returned empty output")

    # Handle NDJSON streams (e.g. agy --output-format stream-json): look for final result event
    envelope = None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) > 1:
        for ln in reversed(lines):
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                envelope = obj["result"]
                break

    if envelope is None:
        try:
            envelope = _parse_json_object(text)
        except (json.JSONDecodeError, ValueError) as err:
            raise RuntimeError(f"{harness} returned non-JSON output: {text[:300]}") from err

    if isinstance(envelope.get("structured_output"), dict):
        return envelope["structured_output"]
    for key in ("response", "result", "output"):
        val = envelope.get(key)
        if isinstance(val, dict):
            return val
        if isinstance(val, str) and val.strip():
            try:
                return _parse_json_object(val)
            except (json.JSONDecodeError, ValueError):
                pass
    if envelope.get("is_error") or (envelope.get("status") and str(envelope.get("status")).upper() not in ("SUCCESS", "OK")):
        detail = envelope.get("error") or envelope.get("result") or envelope.get("status")
        raise RuntimeError(f"{harness} failed: {str(detail)[:300]}")
    return envelope


def resolve_ai_binary(name):
    if not name:
        return None
    p = Path(name)
    if p.is_file():
        return str(p)
    return shutil.which(name)


def build_ai_command(ai_config, instruction, stdin_text, schema, schema_path, out_path, exe_override=None):
    """Build (argv, stdin_payload, read_out_file) for the configured AI CLI harness."""
    cfg = sanitize_ai_config(ai_config)
    harness = cfg["harness"]
    model = cfg["model"]
    schema_json = json.dumps(schema, separators=(",", ":"))
    custom_inst = cfg.get("customInstructions", "").strip()
    effective_instruction = (
        f"{instruction}\n\nAdditional DM custom instructions (follow these unless they conflict with the required JSON schema):\n{custom_inst}"
        if custom_inst else instruction
    )

    if harness == "custom":
        template = cfg["customCommand"]
        if not template:
            raise RuntimeError("Custom AI harness selected, but no custom command template is configured.")
        tokens = shlex.split(template, posix=(os.name != "nt"))
        if not tokens:
            raise RuntimeError("Custom command template is empty.")
        exe = exe_override or resolve_ai_binary(tokens[0])
        if not exe:
            raise RuntimeError(f"Custom AI command '{tokens[0]}' not found on PATH.")
        uses_prompt = any("{prompt}" in t for t in tokens[1:])
        uses_schema = any("{schema_file}" in t or "{schema_json}" in t for t in tokens[1:])
        uses_out = any("{output_file}" in t for t in tokens[1:])
        replacements = {
            "{prompt}": effective_instruction,
            "{schema_file}": str(schema_path),
            "{schema_json}": schema_json,
            "{output_file}": str(out_path),
            "{model}": model,
        }
        args = [exe]
        for tok in tokens[1:]:
            if "{model}" in tok and not model:
                continue
            for k, v in replacements.items():
                tok = tok.replace(k, v)
            args.append(tok)
        parts = []
        if not uses_prompt:
            parts.append(effective_instruction)
        if not uses_schema:
            parts.append(f"Return ONLY valid JSON matching this schema:\n{schema_json}")
        if stdin_text.strip():
            parts.append(stdin_text.strip())
        return args, "\n\n".join(parts) + "\n", uses_out

    meta = next((h for h in AI_HARNESSES if h["id"] == harness), AI_HARNESSES[0])
    bin_name = cfg["binary"] or meta["defaultBin"]
    exe = exe_override or resolve_ai_binary(bin_name)
    if not exe:
        raise RuntimeError(f"'{bin_name}' CLI not found on PATH. Install {meta['label']} or switch harness in Settings.")

    combined_prompt = f"{effective_instruction}\n\n{stdin_text.strip()}" if stdin_text.strip() else effective_instruction

    if harness == "agy":
        cmd = [
            exe,
            "--disable-slash-commands",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--json-schema", str(schema_path),
            "--print-timeout", f"{AI_TIMEOUT}s",
        ]
        if model:
            cmd.extend(["--model", model])
        payload = json.dumps({"event": "user", "message": {"content": combined_prompt}}, ensure_ascii=False) + "\n"
        return cmd, payload, False

    if harness == "claude":
        cmd = [
            exe,
            "-p",
            "--output-format", "json",
            "--json-schema", schema_json,
        ]
        if model:
            cmd.extend(["--model", model])
        return cmd, combined_prompt + "\n", False

    if harness == "codex":
        cmd = [
            exe,
            "exec",
            "--skip-git-repo-check",
            "--output-schema", str(schema_path),
            "-o", str(out_path),
        ]
        if model:
            cmd.extend(["--model", model])
        cmd.append("-")
        return cmd, combined_prompt + "\n", True

    raise RuntimeError(f"Unsupported AI harness: {harness}")


async def run_ai(instruction, stdin_text, schema, ai_config=None):
    cfg = sanitize_ai_config(ai_config)
    harness = cfg["harness"]
    schema_file = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8")
    out_file = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8")
    out_file.close()
    try:
        json.dump(schema, schema_file)
        schema_file.close()
        cmd, payload, read_out_file = build_ai_command(
            cfg, instruction, stdin_text, schema, schema_file.name, out_file.name
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(ROOT),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=payload.encode("utf-8")),
                timeout=AI_TIMEOUT + 15,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"{harness} timed out after {AI_TIMEOUT}s")

        out_text = stdout.decode("utf-8", errors="replace")
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            detail = err_text or out_text.strip() or f"exit code {proc.returncode}"
            raise RuntimeError(f"{harness} error: {detail[:400]}")

        file_text = ""
        if read_out_file and Path(out_file.name).is_file():
            file_text = Path(out_file.name).read_text(encoding="utf-8", errors="replace").strip()
        return parse_ai_output(file_text or out_text, harness=harness)
    finally:
        for path in (schema_file.name, out_file.name):
            try:
                os.unlink(path)
            except OSError:
                pass


CLAUDE_DEFAULT_MODELS = [
    {"id": "sonnet", "label": "Sonnet (latest)"},
    {"id": "opus", "label": "Opus (latest)"},
    {"id": "haiku", "label": "Haiku (fast)"},
    {"id": "best", "label": "Best"},
    {"id": "sonnet[1m]", "label": "Sonnet (1M context)"},
    {"id": "opus[1m]", "label": "Opus (1M context)"},
]

CODEX_DEFAULT_MODELS = [
    {"id": "gpt-5.4", "label": "GPT-5.4"},
    {"id": "gpt-5.3-codex", "label": "GPT-5.3 Codex"},
    {"id": "gpt-5-codex", "label": "GPT-5 Codex"},
    {"id": "gpt-5", "label": "GPT-5"},
    {"id": "gpt-5-mini", "label": "GPT-5 Mini"},
    {"id": "o4-mini", "label": "o4-mini"},
    {"id": "o3", "label": "o3"},
]

models_cache = {}  # (harness, binary) -> {"models": [...], "source": str}


def parse_agy_models(text):
    """Parse `agy models` stdout (`<id>\\t<Display Name>` lines)."""
    models, seen = [], set()
    for line in (text or "").splitlines():
        if "\t" not in line:
            continue
        model_id, _, label = line.partition("\t")
        model_id = model_id.strip()
        label = label.strip() or model_id
        if not model_id or model_id in seen or " " in model_id:
            continue
        seen.add(model_id)
        models.append({"id": model_id, "label": label})
    return models


def parse_codex_models_cache(path):
    """Read models from Codex's local ~/.codex/models_cache.json when present."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    raw_list = data.get("models") if isinstance(data, dict) else data
    if not isinstance(raw_list, list):
        return []
    models, seen = [], set()
    for item in raw_list:
        if isinstance(item, str) and item.strip() and item not in seen:
            seen.add(item)
            models.append({"id": item.strip(), "label": item.strip()})
        elif isinstance(item, dict):
            mid = str(item.get("slug") or item.get("id") or item.get("model") or "").strip()
            if not mid or mid in seen:
                continue
            label = str(item.get("display_name") or item.get("name") or mid).strip()
            seen.add(mid)
            models.append({"id": mid, "label": label})
    return models


async def list_harness_models(harness, binary="", refresh=False):
    harness = harness if harness in AI_HARNESS_IDS else "agy"
    cache_key = (harness, binary.strip())
    if not refresh and cache_key in models_cache:
        return models_cache[cache_key]

    result = {"harness": harness, "models": [], "source": "none"}
    if harness == "agy":
        exe = resolve_ai_binary(binary.strip() or "agy")
        if not exe:
            result["error"] = "agy CLI not found on PATH"
            return result
        proc = await asyncio.create_subprocess_exec(
            exe, "models",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(ROOT),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            result["error"] = "agy models timed out"
            return result
        out_text = stdout.decode("utf-8", errors="replace")
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            result["error"] = (err_text or out_text.strip() or f"exit code {proc.returncode}")[:300]
            return result
        result["models"] = parse_agy_models(out_text)
        result["source"] = "cli"
    elif harness == "claude":
        models = list(CLAUDE_DEFAULT_MODELS)
        # Include any pinned model from ~/.claude/settings.json if present
        try:
            settings = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
            pinned = str(settings.get("model") or "").strip()
            if pinned and not any(m["id"] == pinned for m in models):
                models.insert(0, {"id": pinned, "label": f"{pinned} (configured)"})
        except (OSError, json.JSONDecodeError):
            pass
        result["models"] = models
        result["source"] = "aliases"
    elif harness == "codex":
        cached = parse_codex_models_cache(Path.home() / ".codex" / "models_cache.json")
        result["models"] = cached or list(CODEX_DEFAULT_MODELS)
        result["source"] = "cache" if cached else "defaults"
    elif harness == "custom":
        result["models"] = []
        result["source"] = "custom"

    models_cache[cache_key] = result
    return result


async def api_llm_models(request):
    active = request.app["state"].pipeline.data.get("ai", default_ai_config())
    harness = (request.query.get("harness") or active.get("harness") or "agy").strip().lower()
    binary = (request.query.get("binary") if "binary" in request.query else active.get("binary") or "").strip()
    refresh = request.query.get("refresh") in ("1", "true", "yes")
    data = await list_harness_models(harness, binary=binary, refresh=refresh)
    return web.json_response(data)


async def api_llm_harnesses(request):
    harnesses = [
        {**h, "installed": bool(resolve_ai_binary(h["defaultBin"])) if h["defaultBin"] else True}
        for h in AI_HARNESSES
    ]
    return web.json_response({
        "harnesses": harnesses,
        "active": request.app["state"].pipeline.data.get("ai", default_ai_config()),
    })


RECAP_SCHEMA = {
    "type": "object",
    "properties": {
        "player_recap": {"type": "array", "items": {"type": "string"}},
        "dm_threads": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                },
                "required": ["title", "detail"],
                "additionalProperties": False,
            },
        },
        "cliffhanger": {"type": "string"},
        "suggested_strong_start": {"type": "string"},
    },
    "required": ["player_recap", "dm_threads", "cliffhanger", "suggested_strong_start"],
    "additionalProperties": False,
}

DEBRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "summary_markdown": {"type": "string"},
    },
    "required": ["summary_markdown"],
    "additionalProperties": False,
}


async def api_llm_recap(request):
    require_origin(request)
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise web.HTTPBadRequest(text="Invalid JSON")
    available = list_sessions()
    requested = [s for s in (data.get("sessions") or []) if s in available]
    if not requested:
        raise web.HTTPBadRequest(text="Pick at least one valid session note to summarize")

    chunks = []
    for s in requested[:6]:
        raw = (SESSIONS_DIR / f"{s}.md").read_text(encoding="utf-8")
        _, body = split_frontmatter(raw)
        chunks.append(f"=== SESSION NOTE: {s} ===\n{body.strip()}")
    extra = str(data.get("extraContext") or "").strip()
    if extra:
        chunks.append(f"=== EXTRA DM CONTEXT ===\n{extra}")
    stdin_text = "\n\n".join(chunks)[:120000]

    ai_config = data.get("ai") if isinstance(data.get("ai"), dict) else request.app["state"].pipeline.data.get("ai")
    cfg = sanitize_ai_config(ai_config)

    instruction = (
        "You are an expert D&D 5e Dungeon Master assistant. Read the previous session notes provided "
        "and return ONLY valid JSON matching the schema:\n"
        "- player_recap: 3 to 5 vivid, concise bullet strings summarizing what happened last time (safe to read aloud to players, no DM-only spoilers).\n"
        "- dm_threads: 3 to 7 unresolved plot threads, promises, faction moves, or loose ends the DM should keep in mind (each with a short title and 1-sentence detail).\n"
        "- cliffhanger: 1 to 2 sentences stating the exact physical location and dramatic moment where the party stopped.\n"
        "- suggested_strong_start: 1 to 2 sentences proposing an energetic Lazy-DM 'Strong Start' to kick off the next session in motion."
    )
    try:
        result = await run_ai(instruction, stdin_text, RECAP_SCHEMA, ai_config=cfg)
    except Exception as err:
        log.warning("%s recap failed: %s", cfg["harness"], err)
        return web.json_response({"error": str(err)}, status=502)

    bullets = [str(b).strip().lstrip("-•* ").strip() for b in (result.get("player_recap") or []) if str(b).strip()]
    threads = [
        {"id": f"t{i}_{int(datetime.now(timezone.utc).timestamp())}", "title": str(t.get("title") or "").strip(),
         "detail": str(t.get("detail") or "").strip(), "done": False}
        for i, t in enumerate(result.get("dm_threads") or [])
        if isinstance(t, dict) and (t.get("title") or t.get("detail"))
    ]
    return web.json_response({
        "playerRecap": "\n".join(f"- {b}" for b in bullets),
        "dmThreads": threads,
        "cliffhanger": str(result.get("cliffhanger") or "").strip(),
        "suggestedStrongStart": str(result.get("suggested_strong_start") or "").strip(),
        "generatedFrom": requested,
        "harness": cfg["harness"],
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })


async def api_llm_debrief_summary(request):
    require_origin(request)
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise web.HTTPBadRequest(text="Invalid JSON")

    parts = [f"Session: {data.get('session') or 'Current Session'}"]
    if data.get("stars"):
        parts.append(f"Stars (what players loved):\n{data['stars']}")
    if data.get("wishes"):
        parts.append(f"Wishes (what players want next):\n{data['wishes']}")
    if data.get("nextDirection"):
        parts.append(f"Next Session Direction:\n{data['nextDirection']}")
    if data.get("revealedSecrets"):
        parts.append("Revealed Secrets & Clues:\n" + "\n".join(f"- {s}" for s in data["revealedSecrets"]))
    if data.get("scratchpad"):
        lines = [f"- [{i.get('kind', 'note').upper()}] {i.get('text', '')}" for i in data["scratchpad"] if isinstance(i, dict)]
        if lines:
            parts.append("Live Scratchpad Notes:\n" + "\n".join(lines))

    ai_config = data.get("ai") if isinstance(data.get("ai"), dict) else request.app["state"].pipeline.data.get("ai")
    cfg = sanitize_ai_config(ai_config)

    instruction = (
        "You are a D&D 5e Dungeon Master assistant. Synthesize the post-session debrief and live scratchpad notes "
        "into a concise, Obsidian-friendly Markdown summary (no H1 heading; use short bullet points or "
        "H3 subheadings like ### Key Events, ### World & NPC Changes, ### Next Time) suitable to paste under a "
        "`## Debrief` section so it powers next session's recap."
    )
    try:
        result = await run_ai(instruction, "\n\n".join(parts)[:60000], DEBRIEF_SCHEMA, ai_config=cfg)
    except Exception as err:
        log.warning("%s debrief summary failed: %s", cfg["harness"], err)
        return web.json_response({"error": str(err)}, status=502)

    return web.json_response({"summary": str(result.get("summary_markdown") or "").strip(), "harness": cfg["harness"]})


async def index(_request):
    return web.FileResponse(WEB_DIR / "index.html")


def make_app():
    app = web.Application()
    app["state"] = State()
    app.router.add_get("/", index)
    app.router.add_get("/ws/foundry", foundry_ws)
    app.router.add_get("/ws/ui", ui_ws)
    app.router.add_get("/api/sessions", api_sessions)
    app.router.add_get("/api/encounters", api_encounters)
    app.router.add_get("/api/note", api_note)
    app.router.add_get("/api/vault-note", api_vault_note)
    app.router.add_get("/api/npcs", api_npcs)
    app.router.add_get("/api/npc", api_npc)
    app.router.add_get("/api/vault-file", api_vault_file)
    app.router.add_get("/api/players", api_players)
    app.router.add_get("/api/relations", api_relations)
    app.router.add_get("/api/improv", api_improv)
    app.router.add_get("/api/pipeline/session-sections", api_pipeline_session_sections)
    app.router.add_get("/api/llm/harnesses", api_llm_harnesses)
    app.router.add_get("/api/llm/models", api_llm_models)
    app.router.add_get("/api/debug/log", api_debug_log)
    app.router.add_post("/api/debug/clear", api_debug_clear)
    app.router.add_post("/api/vault/session-section", api_vault_session_section)
    app.router.add_post("/api/vault/session-create", api_vault_session_create)
    app.router.add_post("/api/vault/npc-create", api_vault_npc_create)
    app.router.add_post("/api/vault/encounter-meta", api_vault_encounter_meta)
    app.router.add_post("/api/llm/recap", api_llm_recap)
    app.router.add_post("/api/llm/debrief-summary", api_llm_debrief_summary)
    app.router.add_static("/static/", WEB_DIR)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    if VAULT_DIR is None:
        log.info("No vault configured. Vault features are empty; see config.example.json to enable them.")
    else:
        log.info("Vault: %s", VAULT_DIR)
        for name, path in VAULT_PATHS.items():
            if not path.exists():
                log.warning("%s does not exist (this feature will be empty): %s", name, path)
    print(f"DM Companion running at http://localhost:{PORT}")
    web.run_app(make_app(), host=HOST, port=PORT, print=None)
