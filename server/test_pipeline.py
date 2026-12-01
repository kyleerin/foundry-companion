"""Unit and integration tests for global pipeline state, vault write-back, and agy output parsing."""
import ast
import importlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
import unittest

try:
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:  # pragma: no cover
    TestClient = TestServer = None


def load_server_helpers(vault_dir):
    source = ast.parse(Path(__file__).with_name("server.py").read_text(encoding="utf-8"))
    assign_names = {
        "HEADING_RE", "WIKILINK_RE", "META_RE", "FRONTMATTER_RE", "ILLEGAL_FILENAME_RE",
        "AI_HARNESS", "AI_BIN", "AI_MODEL", "AI_TIMEOUT", "AI_CUSTOM_CMD", "AI_INSTRUCTIONS", "AI_HARNESSES", "AI_HARNESS_IDS",
    }
    fn_names = {
        "default_ai_config",
        "sanitize_ai_config",
        "default_pipeline",
        "sanitize_pipeline",
        "safe_vault_path",
        "safe_filename",
        "atomic_write_text",
        "split_frontmatter",
        "read_markdown_section",
        "upsert_markdown_section",
        "upsert_encounter_fields",
        "parse_encounter",
        "_strip_json_fences",
        "_parse_json_object",
        "parse_ai_output",
        "resolve_ai_binary",
        "build_ai_command",
        "parse_agy_models",
        "parse_codex_models_cache",
    }
    nodes = [
        n for n in source.body
        if (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in assign_names for t in n.targets))
        or (isinstance(n, ast.FunctionDef) and n.name in fn_names)
    ]
    ns = {"re": re, "json": json, "os": os, "shlex": shlex, "shutil": shutil, "Path": Path, "VAULT_DIR": Path(vault_dir)}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "server.py", "exec"), ns)
    return ns


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name)
        self.ns = load_server_helpers(self.vault)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sanitize_pipeline_clamps_and_defaults(self):
        out = self.ns["sanitize_pipeline"]({
            "step": 99,
            "completedSteps": [1, "3", 12, -1, 3],
            "scratchpad": [{"kind": "npc", "text": "Barnaby"}, {"kind": "bogus", "text": "Note"}],
            "secrets": [{"text": "The Duke is a doppelganger", "revealed": True}],
        })
        self.assertEqual(out["step"], 8)
        self.assertEqual(out["completedSteps"], [1, 3])
        self.assertEqual(out["scratchpad"][0]["kind"], "npc")
        self.assertEqual(out["scratchpad"][1]["kind"], "note")
        self.assertEqual(len(out["secrets"]), 1)
        self.assertTrue(out["secrets"][0]["revealed"])

    def test_upsert_markdown_section_preserves_frontmatter_and_other_sections(self):
        doc = "---\ntags: [session]\n---\n\n# Session 4\n\n## Recap\nOld recap\n\n## Encounters\n- [[Dock Fight]]\n"
        updated = self.ns["upsert_markdown_section"](doc, "Recap", "- New bullet 1\n- New bullet 2")
        self.assertTrue(updated.startswith("---\ntags: [session]\n---\n"))
        self.assertIn("## Recap\n\n- New bullet 1\n- New bullet 2\n\n## Encounters\n- [[Dock Fight]]", updated)
        self.assertEqual(self.ns["read_markdown_section"](updated, "recap"), "- New bullet 1\n- New bullet 2")

    def test_upsert_markdown_section_appends_when_missing(self):
        doc = "# Session 4\n\n## Encounters\n- [[Dock Fight]]\n"
        updated = self.ns["upsert_markdown_section"](doc, "Strong Start", "The bell tower explodes.")
        self.assertIn("## Encounters\n- [[Dock Fight]]\n\n## Strong Start\n\nThe bell tower explodes.\n", updated)

    def test_upsert_encounter_fields_roundtrip(self):
        doc = "# Encounter - Tavern Brawl\n\n**Type**: Combat\n**Location**: [[Docks]]\n\n## Overview\nChaos erupts.\n"
        updated = self.ns["upsert_encounter_fields"](doc, scene="The Rusty Anchor", npcs=["Slug Marrow", "[[Lady Niyren]]"])
        self.assertLess(updated.index("**Scene**: The Rusty Anchor"), updated.index("## Overview"))
        self.assertIn("**NPCs**: [[Slug Marrow]], [[Lady Niyren]]", updated)
        p = self.vault / "Encounter.md"
        p.write_text(updated, encoding="utf-8")
        parsed = self.ns["parse_encounter"]("Encounter", p)
        self.assertEqual(parsed["scene"], "The Rusty Anchor")
        self.assertEqual(parsed["npcs"], ["Slug Marrow", "Lady Niyren"])

    def test_parse_ai_output_all_formats(self):
        env = json.dumps({"status": "SUCCESS", "structured_output": {"cliffhanger": "At the gate"}})
        self.assertEqual(self.ns["parse_ai_output"](env, "agy"), {"cliffhanger": "At the gate"})
        ndjson = (
            json.dumps({"event": "init", "init": {}}) + "\n"
            + json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": {"cliffhanger": "Streamed!"}}}) + "\n"
        )
        self.assertEqual(self.ns["parse_ai_output"](ndjson, "agy"), {"cliffhanger": "Streamed!"})
        claude_res = json.dumps({"type": "result", "result": "```json\n{\"summary_markdown\": \"Done\"}\n```"})
        self.assertEqual(self.ns["parse_ai_output"](claude_res, "claude"), {"summary_markdown": "Done"})
        codex_raw = 'Here is your JSON:\n{"summary_markdown": "Codex OK"}\n'
        self.assertEqual(self.ns["parse_ai_output"](codex_raw, "codex"), {"summary_markdown": "Codex OK"})

    def test_build_ai_command_harnesses(self):
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}
        build = self.ns["build_ai_command"]

        cmd, payload, read_out = build(
            {"harness": "agy", "model": "gemini-flash", "customInstructions": "Use dramatic present tense."},
            "Summarize", "notes", schema, "s.json", "o.json", exe_override="agy",
        )
        self.assertEqual(cmd[0], "agy")
        self.assertIn("--input-format", cmd)
        self.assertIn("stream-json", cmd)
        self.assertIn("--json-schema", cmd)
        self.assertIn("--model", cmd)
        self.assertFalse(read_out)
        msg = json.loads(payload)
        self.assertEqual(msg["event"], "user")
        self.assertIn("Summarize", msg["message"]["content"])
        self.assertIn("Use dramatic present tense.", msg["message"]["content"])
        self.assertIn("notes", msg["message"]["content"])

        cmd, payload, read_out = build({"harness": "claude", "model": "sonnet"}, "Summarize", "notes", schema, "s.json", "o.json", exe_override="claude")
        self.assertEqual(cmd[:4], ["claude", "-p", "--output-format", "json"])
        self.assertIn("--json-schema", cmd)
        self.assertIn("sonnet", cmd)
        self.assertFalse(read_out)
        self.assertIn("Summarize", payload)
        self.assertIn("notes", payload)

        cmd, payload, read_out = build({"harness": "codex", "model": "o4-mini"}, "Summarize", "notes", schema, "s.json", "o.json", exe_override="codex")
        self.assertEqual(cmd[:3], ["codex", "exec", "--skip-git-repo-check"])
        self.assertIn("--output-schema", cmd)
        self.assertIn("o.json", cmd)
        self.assertTrue(read_out)
        self.assertIn("Summarize", payload)
        self.assertIn("notes", payload)

        cmd, payload, read_out = build(
            {"harness": "custom", "customCommand": "mycli --schema {schema_file} -o {output_file} --model {model}", "model": "local"},
            "Summarize", "notes", schema, "s.json", "o.json", exe_override="mycli",
        )
        self.assertEqual(cmd, ["mycli", "--schema", "s.json", "-o", "o.json", "--model", "local"])
        self.assertTrue(read_out)
        self.assertIn("Summarize", payload)

    def test_parse_harness_models(self):
        agy_out = "Fetching available models...\ngemini-4-neon-high\tGemini 4 Neon (High)\nclaude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n"
        self.assertEqual(self.ns["parse_agy_models"](agy_out), [
            {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
            {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
        ])
        cache = self.vault / "models_cache.json"
        cache.write_text(json.dumps({"models": [{"slug": "gpt-5.4", "display_name": "GPT-5.4"}, "o4-mini"]}), encoding="utf-8")
        self.assertEqual(self.ns["parse_codex_models_cache"](cache), [
            {"id": "gpt-5.4", "label": "GPT-5.4"},
            {"id": "o4-mini", "label": "o4-mini"},
        ])

    def test_safe_filename_and_vault_path(self):
        self.assertEqual(self.ns["safe_filename"]('Bad/Name:*?"<>|  Here'), "BadName Here")
        self.assertEqual(self.ns["safe_filename"](".."), "")
        self.assertTrue(self.ns["safe_vault_path"](self.vault / "NPCs" / "Bob.md"))
        self.assertFalse(self.ns["safe_vault_path"](self.vault.parent / "outside.md"))


@unittest.skipIf(TestClient is None, "aiohttp not installed")
class ServerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.vault = root / "vault"
        self.data = root / "data"
        (self.vault / "Sessions").mkdir(parents=True)
        (self.vault / "NPCs").mkdir(parents=True)
        (self.vault / "Sessions" / "Session 1.md").write_text(
            "# Session 1\n\n## Encounters\n- [[Dock Fight]]\n", encoding="utf-8"
        )
        (self.vault / "Dock Fight.md").write_text(
            "# Encounter - Dock Fight\n\n## Overview\nAmbush at midnight.\n", encoding="utf-8"
        )
        os.environ["DMC_VAULT_DIR"] = str(self.vault)
        os.environ["DMC_DATA_DIR"] = str(self.data)
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import server as srv
        self.srv = importlib.reload(srv)
        self.client = TestClient(TestServer(self.srv.make_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_pipeline_ws_and_vault_routes(self):
        # 1. Global pipeline persistence over WebSocket
        async with self.client.ws_connect("/ws/ui") as ws:
            snap = await ws.receive_json()
            self.assertEqual(snap["type"], "state")
            self.assertEqual(snap["pipeline"]["step"], 1)

            updated = dict(snap["pipeline"], step=3, strongStart={"text": "Bells ring!", "scene": "Harbor"})
            await ws.send_json({"type": "setPipeline", "pipeline": updated})
            broadcast = await ws.receive_json()
            self.assertEqual(broadcast["type"], "pipeline")
            self.assertEqual(broadcast["pipeline"]["step"], 3)
            self.assertEqual(broadcast["pipeline"]["strongStart"]["text"], "Bells ring!")

        saved = json.loads((self.data / "pipeline.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["step"], 3)

        # 2. Upsert ## Recap directly into Session 1.md and read back
        r = await self.client.post("/api/vault/session-section", json={
            "session": "Session 1", "heading": "Recap", "content": "- Party reached the harbor."
        })
        self.assertEqual(r.status, 200)
        r2 = await self.client.get("/api/pipeline/session-sections?session=Session%201")
        self.assertEqual(r2.status, 200)
        sections = (await r2.json())["sections"]
        self.assertEqual(sections["Recap"], "- Party reached the harbor.")

        # 3. Promote improvised NPC to NPCs/
        r = await self.client.post("/api/vault/npc-create", json={
            "name": "Barnaby", "race": "Halfling", "occupation": "Baker", "notes": "Nervous witness."
        })
        self.assertEqual(r.status, 201 if r.status == 201 else 200)
        npcs = (await (await self.client.get("/api/npcs")).json())["npcs"]
        self.assertEqual([n["name"] for n in npcs], ["Barnaby"])

        # 4. Update encounter canonical Scene/NPCs fields
        r = await self.client.post("/api/vault/encounter-meta", json={
            "path": "Dock Fight.md", "scene": "Foggy Pier", "npcs": ["Barnaby"]
        })
        self.assertEqual(r.status, 200)
        enc = (await r.json())["encounter"]
        self.assertEqual(enc["scene"], "Foggy Pier")
        self.assertEqual(enc["npcs"], ["Barnaby"])

        # 5. Create next session note
        r = await self.client.post("/api/vault/session-create", json={
            "name": "Session 2", "content": "# Session 2\n\n## Encounters\n"
        })
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["sessions"], ["Session 1", "Session 2"])

        # 6. List AI harnesses & models
        r = await self.client.get("/api/llm/harnesses")
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertEqual([h["id"] for h in body["harnesses"]], ["agy", "claude", "codex", "custom"])

        r = await self.client.get("/api/llm/models?harness=claude")
        self.assertEqual(r.status, 200)
        models = (await r.json())["models"]
        self.assertTrue(any(m["id"] == "sonnet" for m in models))

        r = await self.client.get("/api/llm/models?harness=codex")
        self.assertEqual(r.status, 200)
        self.assertTrue(len((await r.json())["models"]) > 0)

    async def test_debug_mode_blocks_obsidian_foundry_and_keeps_state_in_memory(self):
        session_file = self.vault / "Sessions" / "Session 1.md"
        encounter_file = self.vault / "Dock Fight.md"
        orig_session = session_file.read_text(encoding="utf-8")
        orig_encounter = encounter_file.read_text(encoding="utf-8")

        async with self.client.ws_connect("/ws/ui") as ui_ws:
            snap = await ui_ws.receive_json()
            self.assertFalse(snap["debug"])

            # Save a real baseline pipeline + clock before entering Debug Mode
            base_pipe = dict(snap["pipeline"], step=2)
            await ui_ws.send_json({"type": "setPipeline", "pipeline": base_pipe})
            await ui_ws.receive_json()
            await ui_ws.send_json({"type": "setClocks", "clocks": [{"id": "c1", "name": "Real Clock", "segments": 4, "filled": 1}]})
            await ui_ws.receive_json()

            # Turn ON Debug Mode
            await ui_ws.send_json({"type": "setDebug", "enabled": True})
            dbg_snap = await ui_ws.receive_json()
            self.assertTrue(dbg_snap["debug"])

            # Local state mutations stay in-memory only (do NOT overwrite data/*.json)
            await ui_ws.send_json({"type": "setPipeline", "pipeline": dict(base_pipe, step=7)})
            pipe_msg = await ui_ws.receive_json()
            self.assertEqual(pipe_msg["pipeline"]["step"], 7)
            self.assertEqual(json.loads((self.data / "pipeline.json").read_text(encoding="utf-8"))["step"], 2)

            await ui_ws.send_json({"type": "setClocks", "clocks": [{"id": "c1", "name": "Debug Clock", "segments": 6, "filled": 5}]})
            # Expect clocks broadcast + debugEntry broadcast
            msgs = [await ui_ws.receive_json(), await ui_ws.receive_json()]
            self.assertEqual({m["type"] for m in msgs}, {"clocks", "debugEntry"})
            self.assertEqual(json.loads((self.data / "clocks.json").read_text(encoding="utf-8"))[0]["name"], "Real Clock")

            # Connect fake Foundry socket: hello must NOT push clocks or showcase
            async with self.client.ws_connect("/ws/foundry") as f_ws:
                await f_ws.send_json({"type": "hello", "world": "Cressidia", "worldId": "cressidia", "user": "GM", "version": "14"})
                # Drain UI broadcasts (state + debugEntry for helloSyncSkipped)
                m1 = await ui_ws.receive_json()
                m2 = await ui_ws.receive_json()
                self.assertEqual({m1["type"], m2["type"]}, {"state", "debugEntry"})

                # Mutating commands must be intercepted (never sent to Foundry) and base64 image redacted
                await ui_ws.send_json({
                    "type": "command", "requestId": "req1", "command": "syncNpc",
                    "args": {"name": "Slug", "stats": {"ac": 14}, "image": {"name": "slug.png", "data": "data:image/png;base64," + "A" * 5000}},
                })
                r_msgs = [await ui_ws.receive_json(), await ui_ws.receive_json()]
                res = next(m for m in r_msgs if m["type"] == "result")
                self.assertTrue(res["ok"])
                self.assertTrue(res["dryRun"])
                self.assertEqual(res["result"]["name"], "Slug")

                # Read-only command MUST still reach Foundry
                await ui_ws.send_json({"type": "command", "requestId": "req2", "command": "validateEncounter", "args": {"scene": "Dock", "npcs": []}})
                f_msg = await f_ws.receive_json()
                self.assertEqual(f_msg["type"], "command")
                self.assertEqual(f_msg["command"], "validateEncounter")
                await f_ws.send_json({"type": "result", "requestId": "req2", "ok": True, "result": {"ok": True}})
                ro_res = await ui_ws.receive_json()
                self.assertEqual(ro_res["requestId"], "req2")
                self.assertTrue(ro_res["ok"])

            # All 4 Obsidian vault write endpoints must NOT touch disk
            r = await self.client.post("/api/vault/session-section", json={"session": "Session 1", "heading": "Recap", "content": "- Dry run"})
            self.assertTrue((await r.json())["dryRun"])
            r = await self.client.post("/api/vault/session-create", json={"name": "Session 99", "content": "# Session 99"})
            self.assertTrue((await r.json())["dryRun"])
            r = await self.client.post("/api/vault/npc-create", json={"name": "Ghost NPC", "notes": "Dry run"})
            self.assertTrue((await r.json())["dryRun"])
            r = await self.client.post("/api/vault/encounter-meta", json={"path": "Dock Fight.md", "scene": "Pier", "npcs": ["Slug"]})
            self.assertTrue((await r.json())["dryRun"])

            self.assertEqual(session_file.read_text(encoding="utf-8"), orig_session)
            self.assertEqual(encounter_file.read_text(encoding="utf-8"), orig_encounter)
            self.assertFalse((self.vault / "Sessions" / "Session 99.md").exists())
            self.assertFalse((self.vault / "NPCs" / "Ghost NPC.md").exists())

            # Inspect debug log via API + on-disk JSONL
            log_resp = await (await self.client.get("/api/debug/log")).json()
            self.assertTrue(log_resp["enabled"])
            actions = {e["action"] for e in log_resp["entries"]}
            self.assertTrue({
                "foundry.setClocks", "foundry.helloSyncSkipped", "foundry.command.syncNpc",
                "vault.session_section", "vault.session_create", "vault.npc_create", "vault.encounter_meta",
            }.issubset(actions))
            sync_entry = next(e for e in log_resp["entries"] if e["action"] == "foundry.command.syncNpc")
            self.assertTrue(sync_entry["payload"]["image"]["redacted"])
            sec_entry = next(e for e in log_resp["entries"] if e["action"] == "vault.session_section")
            self.assertIn("+## Recap", sec_entry["diff"])

            # Clear debug log
            clr = await self.client.post("/api/debug/clear")
            self.assertEqual(clr.status, 200)
            self.assertEqual((await (await self.client.get("/api/debug/log")).json())["count"], 0)

            # Turn OFF Debug Mode -> restores persisted disk state (step=2, Real Clock)
            await ui_ws.send_json({"type": "setDebug", "enabled": False})
            while True:
                m = await ui_ws.receive_json()
                if m["type"] == "state" and m["debug"] is False:
                    self.assertEqual(m["pipeline"]["step"], 2)
                    self.assertEqual(m["clocks"][0]["name"], "Real Clock")
                    break


if __name__ == "__main__":
    unittest.main()
