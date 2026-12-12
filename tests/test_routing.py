import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import codex_mcp_server as mcp
import model_router as router
from import_modeldial import extract

SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
PAIRS = {(model, e) for model in (SOL, ASTRA, "gpt-6.2-astra") for e in router.EFFORTS}


class RoutingTests(unittest.TestCase):
    def test_snapshot_integrity(self):
        for source, price in (("aa-codex", "usd_per_task"), ("modeldial", "usd_per_suite")):
            with (router.REFERENCES / f"{source}.csv").open() as f:
                rows = list(csv.DictReader(f))
            self.assertTrue(rows)
            self.assertEqual(len({(r["model"], r["effort"]) for r in rows}), len(rows))
            for row in rows:
                self.assertTrue(row["model"].startswith("gpt-"))
                self.assertIn(row["effort"], router.EFFORTS)
                self.assertTrue(0 <= float(row["score"]) <= 100)
                self.assertTrue(0 < float(row[price]) < float("inf"))

    def test_current_policy(self):
        for group, expected in (("simple", (SOL, "low")), ("standard", (SOL, "medium")),
                                ("multi_step", (SOL, "high")),
                                ("complex", (ASTRA, "medium")), ("hard", (ASTRA, "medium"))):
            with self.subTest(group=group):
                choice = router.select_route(group, PAIRS)
                self.assertEqual((choice["model"], choice["effort"]), expected)
                if group in ("complex", "hard"):
                    self.assertEqual(choice["reason"], "complex_execution")
                else:
                    self.assertGreaterEqual(choice["score"], choice["target"])

    def test_guided_requires_both_suites_and_honors_constraints(self):
        choice = router.select_route("guided", PAIRS)
        self.assertEqual((choice["model"], choice["effort"]), (ASTRA, "low"))
        self.assertEqual(choice["reason"], "guided_execution")
        self.assertGreaterEqual(choice["modeldial_score"], router.FLOORS["modeldial"]["complex"])
        self.assertNotIn("usd_per_suite", choice)
        for pool, kwargs in [(PAIRS - {(ASTRA, "low")}, {}), (PAIRS, {"model": SOL}),
                             (PAIRS, {"effort": "medium"})]:
            with self.subTest(kwargs=kwargs):
                route = router.select_route("guided", pool, **kwargs)
                self.assertEqual((route["model"], route["effort"]), (SOL, "medium"))
        with tempfile.TemporaryDirectory() as tmp, patch.object(router, "REFERENCES", Path(tmp)):
            (Path(tmp) / "aa-codex.csv").write_bytes((ROOT / "references/aa-codex.csv").read_bytes())
            self.assertEqual(router.select_route("guided", PAIRS)["model"], SOL)

    def test_complex_fallback_and_phase_limits(self):
        route = router.select_route("complex", PAIRS - {(ASTRA, "medium")})
        self.assertEqual((route["model"], route["effort"]), (ASTRA, "medium"))
        self.assertEqual(route["reason"], "astra_medium_unavailable")
        for group in ("complex", "hard"):
            for pool in (None, set(), {(SOL, "xhigh"), (ASTRA, "high")}, PAIRS):
                choice = router.select_route(group, pool)
                self.assertEqual((choice["model"], choice["effort"]), (ASTRA, "medium"))
            self.assertEqual(router.select_route(group, PAIRS, ASTRA, "high")["effort"], "high")
        for phase in ("research", "review"):
            with self.assertRaises(ValueError):
                router.select_route("guided", PAIRS, phase=phase)

    def test_cost_and_score_are_read_from_data(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(router, "REFERENCES", Path(tmp)):
            (Path(tmp) / "aa-codex.csv").write_text(
                "model,effort,score,usd_per_task\n"
                f"{SOL},low,44,0.01\n{SOL},medium,48,1.0\n{ASTRA},medium,47,0.1\n"
                f"{SOL},xhigh,,0.001\n{ASTRA},low,52,\n{SOL},max,60,0.04\n"
            )
            self.assertEqual(router.select_route("standard", PAIRS)["model"], ASTRA)
            self.assertEqual(router.select_route("standard", PAIRS)["score"], 47)

    def test_available_pairs_and_low_score(self):
        choice = router.select_route("multi_step", {(SOL, "medium"), (SOL, "low"), (SOL, "max")})
        self.assertEqual(choice["effort"], "medium")
        self.assertEqual(choice["reason"], "below_target")

    def test_separate_backup_units(self):
        choice = router.select_route("standard", {("gpt-6.1-terra", "high")})
        self.assertEqual(choice["source"], "modeldial")
        self.assertIn("usd_per_suite", choice)
        self.assertNotIn("usd_per_task", choice)
        self.assertEqual(choice["cost_coverage"], "estimated")
        self.assertEqual(choice["connection"], "codex-local")

    def test_backup_can_cover_missing_pairs_but_never_rescore_failures(self):
        pairs = {(SOL, "low"), ("gpt-6.1-sol", "high")}
        choice = router.select_route("multi_step", pairs)
        self.assertEqual(choice["model"], "gpt-6.1-sol")
        self.assertEqual(choice["source"], "modeldial")
        self.assertEqual(router.select_route("standard", {(SOL, "low")})["reason"], "below_target")

    def test_manual_preview_returns_data_without_changing_the_choice(self):
        choice = router.select_route("simple", None, ASTRA, "max")
        self.assertEqual(choice["effort"], "max")
        self.assertEqual(choice["reason"], "manual")
        self.assertIn("usd_per_task", choice)

    def test_overrides_and_missing_data(self):
        self.assertEqual(router.select_route("standard", PAIRS, model=ASTRA)["model"], ASTRA)
        self.assertEqual(router.select_route("simple", PAIRS, effort="high")["effort"], "high")
        self.assertEqual(router.select_route("hard", None, ASTRA, "persistent")["reason"], "manual")
        self.assertEqual(router.select_route("hard", None)["reason"], "catalog_unavailable")
        choice = router.select_route("standard", {("gpt-future", "low")}, model="gpt-future")
        self.assertEqual(choice["reason"], "no_measured_pair")
        self.assertIsNone(choice["effort"])
        self.assertNotIn("score", choice)
        with self.assertRaises(ValueError):
            router.select_route("typo", PAIRS)

    def test_import_rejects_duplicates_and_drops_incomplete_scores(self):
        row = dict(model_id=SOL, reasoning_effort="medium", overall_score=51, candidate_id="a",
                   five_axis_variant="mainline", connection_id="codex-local")
        data = {"snapshot": {"entries": [row, dict(row, overall_score=None)]},
                "metrics": {"a": {"overall": {"cost_coverage": "estimated", "estimated_api_cost_usd": 2}}}}
        self.assertEqual(len(extract(data)), 1)
        data["snapshot"]["entries"].append(row)
        with self.assertRaises(ValueError):
            extract(data)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_exec_wait_and_resume(self):
        server = mcp.MCPStdioServer()
        bridge = server.bridge
        bridge.ensure_started = AsyncMock()
        starts = []
        async def rpc(method, params):
            if method == "model/list":
                if not params.get("cursor"):
                    return {"data": [], "nextCursor": "second"}
                return {"data": [{"model": SOL, "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]}
            if method in ("thread/start", "thread/resume"):
                self.assertEqual(params["model"], SOL)
                return {"thread": {"id": "tid"}}
            self.assertEqual(method, "turn/start")
            starts.append(params)
            return {"turn": {"id": str(len(starts)), "status": "completed"}}

        bridge.rpc = rpc
        with tempfile.TemporaryDirectory() as tmp, patch.object(mcp, "_artifact_dir_for", return_value=Path(tmp)):
            preview = await server.handle_tool_call("codex_route", {})
            self.assertFalse(starts)
            result = await server.handle_tool_call("codex_exec", {"workdir": tmp, "plan": "change", "wait_seconds": 0})
            self.assertEqual(result["route"], preview)
            self.assertIn("outputSchema", starts[0])
            waited = await server.handle_tool_call("codex_followup", {"thread_id": "tid", "action": "wait"})
            self.assertEqual(waited["route"], preview)
            args = {"thread_id": "tid", "action": "resume", "message": "fix"}
            await server.handle_tool_call("codex_followup", args)
            await server.handle_tool_call("codex_followup", dict(args, effort="high"))
            self.assertEqual([p["effort"] for p in starts], ["medium", "medium", "high"])
            self.assertEqual([p["model"] for p in starts], [SOL] * 3)

    async def test_guided_rework_and_escalation_in_same_thread(self):
        server = mcp.MCPStdioServer()
        bridge = server.bridge
        bridge.ensure_started = AsyncMock()
        bridge._available_pairs = AsyncMock(return_value=PAIRS)
        turns = []
        async def rpc(method, params):
            if method in ("thread/start", "thread/resume"):
                self.assertEqual(params["sandbox"], "workspace-write")
                return {"thread": {"id": "tid"}}
            self.assertEqual(method, "turn/start")
            self.assertEqual(params["threadId"], "tid")
            turns.append((params["model"], params["effort"]))
            return {"turn": {"id": str(len(turns)), "status": "completed"}}

        bridge.rpc = rpc
        with tempfile.TemporaryDirectory() as tmp, patch.object(mcp, "_artifact_dir_for", return_value=Path(tmp)):
            args = dict(workdir=tmp, plan="plan", task_class="guided", sandbox="workspace-write")
            first = await server.handle_tool_call("codex_exec", args)
            self.assertEqual(first["route"], await server.handle_tool_call("codex_route", dict(task_class="guided")))
            for count in (20, 30):
                bridge._handle_notification("thread/tokenUsage/updated",
                    dict(threadId="tid", turnId="1", tokenUsage={"total": {"totalTokens": count}}))
            waited = await bridge.followup(thread_id="tid", action="wait")
            self.assertEqual(waited["thread_token_usage_total"]["totalTokens"], 30)
            resume = dict(thread_id="tid", action="resume", message="fix")
            for task in ("complex", "hard", "guided"):
                await server.handle_tool_call("codex_followup", dict(resume, task_class=task))
            self.assertEqual(turns, [(ASTRA, level) for level in ("low", "medium", "medium", "low")])
            await server.handle_tool_call("codex_exec", dict(args, model=SOL))
            await server.handle_tool_call("codex_followup", dict(resume, task_class="complex"))
            self.assertEqual(turns[-2:], [(SOL, "medium"), (SOL, "medium")])

    async def test_read_only_research_and_review(self):
        server = mcp.MCPStdioServer()
        bridge = server.bridge
        bridge.ensure_started = AsyncMock()
        bridge._available_pairs = AsyncMock(return_value=PAIRS)
        bridge.rpc = AsyncMock(side_effect=[
            {"thread": {"id": "scan"}}, {"turn": {"id": "t1"}},
            {"thread": {"id": "review"}}, {"turn": {"id": "t2"}},
        ])
        with tempfile.TemporaryDirectory() as tmp, patch.object(mcp, "_artifact_dir_for", return_value=Path(tmp)):
            args = dict(workdir=tmp, wait_seconds=0)
            await server.handle_tool_call("codex_research", dict(args, prompt="scan", task_class="simple"))
            res = await server.handle_tool_call("codex_review", dict(args, task_class="hard"))
            self.assertEqual(res["route"]["effort"], "medium")
            scan, turn, review, native = [c.args[1] for c in bridge.rpc.await_args_list]
            self.assertEqual((scan["model"], turn["effort"]), (SOL, "low"))
            self.assertEqual((scan["sandbox"], review["sandbox"]), ("read-only", "read-only"))
            self.assertEqual(review["model"], ASTRA)
            self.assertEqual(review["config"], {"review_model": ASTRA, "model_reasoning_effort": "medium"})
            self.assertEqual(native, {"threadId": "review", "target": {"type": "uncommittedChanges"}})
            with self.assertRaises(ValueError):
                await server.handle_tool_call("codex_review", dict(args, thread_id="tid", task_class="hard"))

    async def test_missing_binary(self):
        with patch.dict(os.environ, {"CODEX_BIN": "/nonexistent/codex"}):
            route = await mcp.CodexAppServerBridge().route_exec()
            self.assertEqual(route["reason"], "catalog_unavailable")

    async def test_older_app_server(self):
        bridge = mcp.CodexAppServerBridge()
        bridge.rpc = AsyncMock(side_effect=RuntimeError("Unknown method"))
        route = await bridge.route_exec("standard", effort="medium")
        self.assertIsNone(route["model"])
        self.assertEqual(route["effort"], "medium")


class WrapperTests(unittest.TestCase):
    def test_cli_preview_and_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            fake = folder / "fake codex"
            catalog = {"models": [
                {"slug": SOL, "visibility": "list", "supported_reasoning_levels": [{"effort": "medium"}]},
                {"slug": ASTRA, "visibility": "hide", "supported_reasoning_levels": [{"effort": "medium"}]},
            ]}
            fake.write_text('#!/bin/bash\nif [ "$1" = debug ]; then echo "$CATALOG"; else printf "%s\\n" "$@"; fi\n')
            fake.chmod(0o755)
            env = dict(PATH=os.environ["PATH"], HOME=tmp, CODEX_BIN=str(fake), CODEX_PROFILE="none",
                       CODEX_TASK_CLASS="hard", CATALOG=json.dumps(catalog))
            wrapper = str(ROOT / "scripts/run_codex.sh")
            preview = json.loads(subprocess.check_output([wrapper, "route"], env=env))
            self.assertEqual(preview["model"], ASTRA)
            self.assertEqual(preview["reason"], "astra_medium_unavailable")
            prompt, log = folder / "prompt", folder / "log"
            prompt.write_text("test")
            files = [str(prompt), str(folder / "out"), str(log)]
            def run(*args):
                return subprocess.check_output([wrapper, *args], env=env, text=True)
            summary = run("exec", tmp, *files)
            self.assertIn("ROUTE=" + json.dumps(preview, separators=(",", ":")), summary)
            self.assertIn('-m\n' + ASTRA, log.read_text())
            self.assertIn('model_reasoning_effort="medium"', log.read_text())
            run("resume", tmp, "tid", *files)
            self.assertNotIn("model_reasoning_effort", log.read_text())
            env["CATALOG"] = json.dumps({"models": [
                {"slug": m, "visibility": "list", "supported_reasoning_levels":
                 [{"effort": e} for e in router.EFFORTS]} for m in (SOL, ASTRA)
            ]})
            for phase, group, args, model, effort in [
                ("exec", "guided", files, ASTRA, "low"),
                ("exec", "complex", files, ASTRA, "medium"),
                ("resume", "complex", ["tid", *files], ASTRA, "medium"),
                ("research", "simple", files, SOL, "low"),
                ("review", "complex", files[1:], ASTRA, "medium"),
                ("review", "hard", files[1:], ASTRA, "medium"),
            ]:
                with self.subTest(phase=phase, group=group):
                    env["CODEX_RESUME_CLASS" if phase == "resume" else "CODEX_TASK_CLASS"] = group
                    summary = run(phase, tmp, *args)
                    self.assertIn(f"MODEL={model}", summary)
                    self.assertIn(f"EFFORT={effort}", summary)
                    self.assertIn('-m\n' + model, log.read_text())
                    self.assertIn(f'model_reasoning_effort="{effort}"', log.read_text())
                    if phase == "review":
                        self.assertIn(f'review_model="{model}"', log.read_text())
                    if phase == "research":
                        self.assertIn("read-only", log.read_text())
            env["CATALOG"] = "invalid"
            self.assertIn("catalog_unavailable", run("exec", tmp, *files))
            self.assertIn('-m\n' + ASTRA, log.read_text())
            self.assertIn('model_reasoning_effort="medium"', log.read_text())
            env["CODEX_TASK_CLASS"] = "standard"
            self.assertIn("catalog_unavailable", run("exec", tmp, *files))
            self.assertNotIn("-m", log.read_text().splitlines())
            env["CODEX_EFFORT"] = "max"
            run("exec", tmp, *files, ASTRA)
            self.assertIn('-m\n' + ASTRA, log.read_text())
            self.assertIn('model_reasoning_effort="max"', log.read_text())


if __name__ == "__main__":
    unittest.main()
