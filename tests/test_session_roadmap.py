"""Tests for per-session Roadmap storage, MCP board.roadmap tool, REST endpoints, and board HTML rendering."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

_STATE = tempfile.TemporaryDirectory(prefix="atrium-roadmap-tests-")
os.environ.setdefault("ATRIUM_HOME", _STATE.name)

from atrium.board.store import BoardStore, ROADMAP_MAX_STEPS, normalize_roadmap
from atrium.board.template import render_board
from atrium.board.tools import board_toolset
from atrium.events import hub
from atrium.harness.base import SessionSummary
from atrium.project import Project
from atrium.sessions import SessionManager


class SessionRoadmapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Project("roadmap-test", self.temp.name)
        self.manager = SessionManager()

    def test_normalize_roadmap_statuses_limits_and_ids(self):
        rm = normalize_roadmap(
            goal="  实现 Session   Roadmap 功能  ",
            steps=[
                {"label": "调研", "status": "completed", "note": "已看完架构"},
                {"id": "s1", "label": "后端", "status": "working"},
                {"id": "s1", "label": "前端", "status": "pending"},
                {"label": "阻塞项", "status": "failed"},
                {"label": "   ", "status": "todo"},  # skipped
            ],
            source="agent",
        )
        self.assertEqual(rm["goal"], "实现 Session Roadmap 功能")
        self.assertEqual([s["status"] for s in rm["steps"]], ["done", "in_progress", "todo", "blocked"])
        # Duplicate ids are deduplicated cleanly
        ids = [s["id"] for s in rm["steps"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(rm["steps"][0]["note"], "已看完架构")
        self.assertNotIn("note", rm["steps"][1])

        # Cap at ROADMAP_MAX_STEPS (40)
        self.assertEqual(ROADMAP_MAX_STEPS, 40)
        many = normalize_roadmap(goal="Big plan", steps=[{"label": f"Step {i}", "status": "todo"} for i in range(55)])
        self.assertEqual(len(many["steps"]), ROADMAP_MAX_STEPS)

        # Reject completely empty roadmap
        with self.assertRaises(ValueError):
            normalize_roadmap(goal="   ", steps=[])

    def test_board_store_persists_broadcasts_and_renders_roadmap(self):
        from atrium.events import Subscriber

        sub = Subscriber()
        topic = f"project:{self.project.id}"
        hub.subscribe(sub, topic)
        self.addCleanup(hub.drop, sub)

        def drain() -> list[dict]:
            out = []
            while not sub.queue.empty():
                out.append(sub.queue.get_nowait())
            return out

        rm = self.project.board.set_roadmap(
            "sess-1",
            goal="给每个 Session 标题下加节点连线 Roadmap",
            steps=[
                {"label": "后端存储", "status": "done"},
                {"label": "前端节点条", "status": "in_progress", "note": "正在写 CSS"},
                {"label": "移动端验收", "status": "todo"},
            ],
            source="agent",
        )
        self.assertEqual(len(rm["steps"]), 3)
        events = drain()
        self.assertTrue(any(e.get("type") == "session_roadmap" and e.get("session_id") == "sess-1" for e in events))

        # Survives reload from board.json
        reloaded = BoardStore(self.project)
        saved = reloaded.agent("sess-1")["roadmap"]
        self.assertEqual(saved["goal"], "给每个 Session 标题下加节点连线 Roadmap")
        self.assertEqual([s["status"] for s in saved["steps"]], ["done", "in_progress", "todo"])
        self.assertEqual(reloaded.agent_states()["sess-1"]["roadmap"]["goal"], saved["goal"])

        # Rendered into board.html
        html = render_board(reloaded.snapshot(), "TestProj", self.temp.name)
        self.assertIn("rm-tile", html)
        self.assertIn("前端节点条", html)
        self.assertIn("1/3", html)

        # Clear roadmap
        drain()
        self.assertTrue(self.project.board.clear_roadmap("sess-1"))
        self.assertIsNone(self.project.board.agent("sess-1").get("roadmap"))
        events = drain()
        self.assertTrue(any(e.get("type") == "session_roadmap" and e.get("roadmap") is None for e in events))

    async def test_board_roadmap_mcp_tool_and_read(self):
        tools = {t.name: t for t in board_toolset(self.project, "sess-tool")}
        self.assertIn("roadmap", tools)

        res1 = await tools["roadmap"].handler({
            "goal": "端到端打通 Roadmap",
            "steps": [
                {"label": "设计", "status": "done"},
                {"label": "开发", "status": "in_progress"},
                {"label": "验收", "status": "todo"},
            ],
        })
        self.assertIn("1/3 done", res1)
        self.assertIn("端到端打通 Roadmap", res1)

        # Update steps only — existing goal is preserved
        res2 = await tools["roadmap"].handler({
            "steps": [
                {"label": "设计", "status": "done"},
                {"label": "开发", "status": "done"},
                {"label": "验收", "status": "in_progress"},
            ],
        })
        self.assertIn("2/3 done", res2)
        self.assertEqual(self.project.board.agent("sess-tool")["roadmap"]["goal"], "端到端打通 Roadmap")

        # board.read() includes the roadmap summary
        read_out = await tools["read"].handler({})
        self.assertIn("roadmap: 端到端打通 Roadmap", read_out)
        self.assertIn("● 验收", read_out)

        # Clear via tool
        res3 = await tools["roadmap"].handler({"clear": True})
        self.assertEqual(res3, "Roadmap cleared.")
        self.assertIsNone(self.project.board.agent("sess-tool").get("roadmap"))

    async def test_list_sessions_includes_roadmap(self):
        self.project.board.set_roadmap(
            "sess-list",
            goal="目标验证",
            steps=[{"label": "Step A", "status": "done"}, {"label": "Step B", "status": "in_progress"}],
        )
        with patch.object(
            self.manager,
            "summaries",
            AsyncMock(return_value=[SessionSummary("sess-list", "antigravity", "Demo", 1.0, cwd=self.temp.name)]),
        ):
            rows = await self.manager.list_sessions(self.project, details=False)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["roadmap"]["goal"], "目标验证")
        self.assertEqual(len(rows[0]["roadmap"]["steps"]), 2)

    async def test_http_roadmap_endpoints(self):
        import httpx
        from atrium import server

        with (
            patch.object(server, "sessions", self.manager),
            patch.object(server, "P", return_value=self.project),
            patch.object(server.auth, "enabled", False),
            patch.object(self.manager, "session_info", AsyncMock(return_value=(self.temp.name, "antigravity"))),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1"
            ) as client:
                # PUT creates a roadmap
                r = await client.put(
                    f"/api/p/{self.project.id}/sessions/sess-http/roadmap",
                    json={
                        "goal": "HTTP 联调",
                        "steps": [
                            {"label": "第一步", "status": "done"},
                            {"label": "第二步", "status": "in_progress"},
                        ],
                    },
                )
                self.assertEqual(r.status_code, 200)
                body = r.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["roadmap"]["goal"], "HTTP 联调")
                self.assertEqual(body["roadmap"]["source"], "user")
                self.assertEqual(len(body["roadmap"]["steps"]), 2)

                # PUT invalid empty payload -> 400 and must NOT create a ghost agent entry in BoardStore
                r_bad = await client.put(
                    f"/api/p/{self.project.id}/sessions/sess-empty/roadmap",
                    json={"goal": "   ", "steps": []},
                )
                self.assertEqual(r_bad.status_code, 400)
                self.assertNotIn("sess-empty", self.project.board.state["agents"])

                # PATCH updates roadmap inline
                r_patch = await client.patch(
                    f"/api/p/{self.project.id}/sessions/sess-http",
                    json={"roadmap": {"steps": [{"label": "全部完成", "status": "done"}]}},
                )
                self.assertEqual(r_patch.status_code, 200)
                self.assertEqual(r_patch.json()["roadmap"]["goal"], "HTTP 联调")
                self.assertEqual(len(r_patch.json()["roadmap"]["steps"]), 1)

                # DELETE clears roadmap
                r_del = await client.delete(f"/api/p/{self.project.id}/sessions/sess-http/roadmap")
                self.assertEqual(r_del.status_code, 200)
                self.assertIsNone(r_del.json()["roadmap"])
                self.assertIsNone(self.project.board.agent("sess-http").get("roadmap"))

                # Deleted session returns 404 (not 200 {})
                self.project.deleted.add("sess-gone")
                r_gone = await client.put(
                    f"/api/p/{self.project.id}/sessions/sess-gone/roadmap",
                    json={"goal": "已删会话"},
                )
                self.assertEqual(r_gone.status_code, 404)

    def test_p0_step_id_collision_after_delete_and_p1_archived_session(self):
        # P0 regression: deleting step s1 so s2 comes first, then appending an untitled-id step must not hang
        rm = normalize_roadmap(
            goal="回归测试",
            steps=[
                {"id": "s2", "label": "原第二步", "status": "done"},
                {"label": "新追加步", "status": "todo"},
            ],
        )
        self.assertEqual([s["id"] for s in rm["steps"]], ["s2", "s3"])

        # P1 regression: archived session stays marked archived on board
        self.project.set_session_meta("sess-arch", archived=True)
        self.project.board.set_roadmap("sess-arch", goal="已归档会话", steps=[{"label": "A", "status": "done"}])
        self.assertTrue(self.project.board.agent("sess-arch")["stats"].get("archived"))

    async def test_tracker_roadmap_fallback_and_precedence(self):
        from atrium.tracker import Tracker

        # sess-auto has no roadmap -> tracker should populate it (source="tracker")
        # sess-user has a user-authored roadmap -> tracker must NOT overwrite it
        self.project.board.update_agent("sess-auto", name="Auto", status="working", progress=20, doing="coding")
        self.project.board.update_agent("sess-user", name="User", status="working", progress=30, doing="coding")
        self.project.board.set_roadmap(
            "sess-user",
            goal="用户手写目标",
            steps=[{"label": "手写步1", "status": "in_progress"}],
            source="user",
        )

        tracker = Tracker(self.project, self.manager)
        fake_sessions = [
            {"id": "sess-auto", "role": "worker", "harness": "claude-code", "name": "Auto", "title": "Auto", "live": "running", "updated_at": 1000.0, "cwd": self.temp.name, "branch": "main", "worktree": False, "transcript": None},
            {"id": "sess-user", "role": "worker", "harness": "claude-code", "name": "User", "title": "User", "live": "running", "updated_at": 1000.0, "cwd": self.temp.name, "branch": "main", "worktree": False, "transcript": None},
        ]
        fake_harness = type("H", (), {
            "id": "fake",
            "available": staticmethod(lambda: (True, "")),
            "transcript_path": staticmethod(lambda _nid, _cwd: None),
            "digest_lines": staticmethod(lambda _lines: []),
            "complete_json": AsyncMock(return_value=(
                {
                    "agents": [
                        {
                            "session_id": "sess-auto",
                            "name": "",
                            "status": "working",
                            "progress": 40,
                            "doing": "编写单测",
                            "summary": "已完成初版",
                            "roadmap_goal": "自动推断目标",
                            "roadmap_steps": [
                                {"label": "调研", "status": "done"},
                                {"label": "编码", "status": "in_progress"},
                                {"label": "验证", "status": "todo"},
                            ],
                        },
                        {
                            "session_id": "sess-user",
                            "name": "",
                            "status": "working",
                            "progress": 50,
                            "doing": "推进中",
                            "summary": "推进中",
                            "roadmap_goal": "Tracker 试图覆盖",
                            "roadmap_steps": [{"label": "覆盖步", "status": "done"}],
                        },
                    ],
                    "headline": "ok",
                    "overview_html": "",
                    "timeline": [],
                },
                {},
            )),
        })()

        with (
            patch.object(self.manager, "list_sessions", AsyncMock(return_value=fake_sessions)),
            patch("atrium.tracker.get_harness", return_value=fake_harness),
            patch.object(Tracker, "_harness", staticmethod(lambda: fake_harness)),
        ):
            res = await tracker._run(force=True)

        self.assertEqual(res["updated_agents"], 2)
        auto_rm = self.project.board.agent("sess-auto")["roadmap"]
        self.assertEqual(auto_rm["source"], "tracker")
        self.assertEqual(auto_rm["goal"], "自动推断目标")
        self.assertEqual([s["status"] for s in auto_rm["steps"]], ["done", "in_progress", "todo"])

        # User roadmap must remain intact
        user_rm = self.project.board.agent("sess-user")["roadmap"]
        self.assertEqual(user_rm["source"], "user")
        self.assertEqual(user_rm["goal"], "用户手写目标")

    async def test_append_steps_and_long_roadmap_folding(self):
        tools = {t.name: t for t in board_toolset(self.project, "sess-grow")}

        # Start naturally with just 2 steps
        await tools["roadmap"].handler({
            "goal": "长任务动态扩步测试",
            "steps": [
                {"label": "步1", "status": "done"},
                {"label": "步2", "status": "in_progress"},
            ],
        })
        # Mid-session: append 13 newly discovered steps without resending earlier ones
        extra = [{"label": f"步{i}", "status": "done" if i <= 7 else ("in_progress" if i == 8 else "todo")} for i in range(3, 16)]
        # First finish step 2, then append via append_steps
        self.project.board.set_roadmap(
            "sess-grow",
            steps=[
                {"id": "s1", "label": "步1", "status": "done"},
                {"id": "s2", "label": "步2", "status": "done"},
            ],
            append_steps=extra,
            source="agent",
        )
        rm = self.project.board.agent("sess-grow")["roadmap"]
        self.assertEqual(len(rm["steps"]), 15)
        self.assertEqual(len({s["id"] for s in rm["steps"]}), 15)

        # Append one more via MCP tool directly (no steps arg needed)
        res = await tools["roadmap"].handler({
            "append_steps": [{"label": "步16-收尾", "status": "todo"}],
        })
        self.assertIn("7/16 done", res)
        rm2 = self.project.board.agent("sess-grow")["roadmap"]
        self.assertEqual(len(rm2["steps"]), 16)
        self.assertEqual(rm2["steps"][-1]["label"], "步16-收尾")

        # Invalid append_steps type raises ValueError (surfaced cleanly by tool)
        err = await tools["roadmap"].handler({"append_steps": "not-a-list"})
        self.assertIn("append_steps must be a list", err)

        # Board HTML renders a focus window around step 8 (index 7) with left/right fold chips
        html = render_board(self.project.board.snapshot(), "TestProj", self.temp.name)
        self.assertIn("7/16", html)
        self.assertIn("rm-tile-fold", html)
        self.assertIn("✓5", html)
        self.assertIn("+7", html)
        self.assertIn("步8", html)

        # Edge cases: append_steps when no roadmap existed yet, empty append_steps, and cap at 40
        rm_new = self.project.board.set_roadmap(
            "sess-append-new",
            goal="从空追加",
            append_steps=[{"label": "第1步", "status": "in_progress"}],
        )
        self.assertEqual(len(rm_new["steps"]), 1)
        rm_same = self.project.board.set_roadmap("sess-append-new", append_steps=[])
        self.assertEqual(len(rm_same["steps"]), 1)
        rm_capped = self.project.board.set_roadmap(
            "sess-append-new",
            append_steps=[{"label": f"追加{i}", "status": "todo"} for i in range(50)],
        )
        self.assertEqual(len(rm_capped["steps"]), ROADMAP_MAX_STEPS)

        # Exhaustive invariant check for _roadmap_window across caps 4..7, n=1..40, all focus positions
        from atrium.board.template import _roadmap_window

        for cap in (4, 5, 6, 7):
            for n in range(1, ROADMAP_MAX_STEPS + 1):
                for focus in range(n):
                    steps = [{"label": f"s{i}", "status": "in_progress" if i == focus else ("done" if i < focus else "todo")} for i in range(n)]
                    start, end = _roadmap_window(steps, cap=cap)
                    self.assertGreaterEqual(start, 0)
                    self.assertLessEqual(end, n)
                    self.assertLess(start, end)
                    self.assertTrue(start <= focus < end, f"focus {focus} outside [{start},{end}) for n={n}, cap={cap}")
                    left_hidden, right_hidden = start, n - end
                    # Never waste a full fold slot hiding a single step
                    self.assertNotEqual(left_hidden, 1, f"wasted left fold for cap={cap}, n={n}, focus={focus}")
                    self.assertNotEqual(right_hidden, 1, f"wasted right fold for cap={cap}, n={n}, focus={focus}")
                    slots = (end - start) + (1 if left_hidden > 0 else 0) + (1 if right_hidden > 0 else 0)
                    self.assertLessEqual(slots, cap)

    async def test_extract_session_digest(self):
        from atrium.board.roadmap_auto import extract_session_digest

        self.assertEqual(extract_session_digest([]), "")
        items = [
            {"kind": "user", "text": "帮我把登录接口加上限流保护"},
            {"kind": "tool", "name": "TodoWrite", "input": {"todos": [{"content": "加限流中间件", "status": "completed"}, {"content": "补单测", "status": "in_progress"}]}},
            {"kind": "text", "text": "子任务日志", "parent": "sub-1"},
            {"kind": "text", "text": "已完成限流中间件，正在补充单元测试。"},
            {"kind": "error", "text": "pytest failed on test_burst"},
        ]
        digest = extract_session_digest(
            items,
            board_agent={"name": "登录限流", "status": "working", "progress": 60, "doing": "补单测"},
            live_state="running",
        )
        self.assertIn("帮我把登录接口加上限流保护", digest)
        self.assertIn("PLAN[TodoWrite]: 加限流中间件(completed) | 补单测(in_progress)", digest)
        self.assertIn("ERROR: pytest failed on test_burst", digest)
        self.assertNotIn("子任务日志", digest)

    async def test_auto_inferrer_backfill_dedup_and_guards(self):
        import asyncio
        from atrium.board.roadmap_auto import RoadmapAutoInferrer

        inferrer = RoadmapAutoInferrer(self.manager)
        sid = "sess-past-1"
        self.project.set_session_meta(sid, name="历史会话")

        published: list[dict] = []
        snap_items = [
            {"kind": "user", "text": "排查训练脚本 OOM 问题并修复"},
            {"kind": "text", "text": "定位到 dataloader workers 泄漏，已修复并验证通过。"},
        ]
        gate = asyncio.Event()
        calls = 0

        async def fake_complete_json(**_kwargs):
            nonlocal calls
            calls += 1
            await gate.wait()
            return (
                {
                    "goal": "排查并修复训练 OOM",
                    "steps": [
                        {"label": "定位内存泄漏", "status": "done"},
                        {"label": "修复并验证", "status": "done"},
                    ],
                },
                {},
            )

        fake_harness = type("H", (), {"id": "fake", "complete_json": staticmethod(fake_complete_json)})()

        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_harness, "fake-model", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish", side_effect=lambda _ch, ev: published.append(ev)),
        ):
            r1 = inferrer.ensure(self.project, sid, auto=True)
            r2 = inferrer.ensure(self.project, sid, auto=True)
            self.assertTrue(r1["inferring"])
            self.assertTrue(r2["inferring"])
            self.assertTrue(inferrer.is_inferring(self.project.id, sid))

            gate.set()
            await asyncio.gather(*list(inferrer._tasks.values()))

        self.assertEqual(calls, 1)
        self.assertFalse(inferrer.is_inferring(self.project.id, sid))
        rm = self.project.board.agent(sid)["roadmap"]
        self.assertEqual(rm["source"], "auto")
        self.assertEqual(rm["goal"], "排查并修复训练 OOM")
        self.assertEqual([s["status"] for s in rm["steps"]], ["done", "done"])
        self.assertEqual(self.project.board.agent(sid)["name"], "历史会话")
        self.assertEqual(
            [e["inferring"] for e in published if e.get("type") == "session_roadmap_inferring"],
            [True, False],
        )

        # Already populated -> returns immediately without re-running LLM
        r3 = inferrer.ensure(self.project, sid, auto=True)
        self.assertFalse(r3["inferring"])
        self.assertEqual(r3["roadmap"]["goal"], "排查并修复训练 OOM")

        # User roadmap written while an inference is in flight must NEVER be overwritten
        sid_race = "sess-race"
        self.project.set_session_meta(sid_race, name="竞态会话")
        gate.clear()
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_harness, "fake-model", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.ensure(self.project, sid_race, auto=True)
            await asyncio.sleep(0)
            self.project.board.set_roadmap(sid_race, goal="用户手写优先", steps=[{"label": "手写步", "status": "in_progress"}], source="user")
            gate.set()
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertEqual(self.project.board.agent(sid_race)["roadmap"]["goal"], "用户手写优先")
        self.assertEqual(self.project.board.agent(sid_race)["roadmap"]["source"], "user")

        # Explicit clear sets roadmap_auto_disabled -> auto=True skips, auto=False re-enables
        sid_cleared = "sess-cleared"
        self.project.set_session_meta(sid_cleared, name="清空会话", roadmap_auto_disabled=True)
        r_skip = inferrer.ensure(self.project, sid_cleared, auto=True)
        self.assertEqual(r_skip, {"inferring": False, "skipped": "disabled"})

        gate.set()
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_harness, "fake-model", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            r_manual = inferrer.ensure(self.project, sid_cleared, auto=False)
            self.assertTrue(r_manual["inferring"])
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertFalse(self.project.session_meta(sid_cleared).get("roadmap_auto_disabled"))
        self.assertEqual(self.project.board.agent(sid_cleared)["roadmap"]["source"], "auto")

        # Non-worker roles ("git" and "review") must ALWAYS be skipped (P0 regression check)
        self.project.set_session_meta("sess-git", role="git")
        self.project.set_session_meta("sess-review", role="review")
        self.assertEqual(inferrer.ensure(self.project, "sess-git", auto=True), {"inferring": False, "skipped": "non-worker"})
        self.assertEqual(inferrer.ensure(self.project, "sess-review", auto=True), {"inferring": False, "skipped": "non-worker"})

        # Empty session on Turn 0 -> on_turn_end after Turn 1 must bypass _empty_at cooldown
        sid_new = "sess-turn1"
        self.project.set_session_meta(sid_new, name="新会话")
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": []})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_harness, "fake-model", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.ensure(self.project, sid_new, auto=True)
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertEqual(inferrer.ensure(self.project, sid_new, auto=True), {"inferring": False, "skipped": "empty"})
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_harness, "fake-model", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.on_turn_end(self.project, sid_new)
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertEqual(self.project.board.agent(sid_new)["roadmap"]["goal"], "排查并修复训练 OOM")

        # Candidate harness fallback: broken first candidate falls back cleanly to second candidate
        sid_fb = "sess-fallback"
        self.project.set_session_meta(sid_fb, name="回退测试")
        broken_h = type("BrokenH", (), {"id": "broken", "complete_json": AsyncMock(side_effect=RuntimeError("402 quota"))})()
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(broken_h, None, "low"), (fake_harness, "ok-model", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.ensure(self.project, sid_fb, auto=True)
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertEqual(self.project.board.agent(sid_fb)["roadmap"]["goal"], "排查并修复训练 OOM")

        await inferrer.stop()

    async def test_http_roadmap_infer_and_clear_disable_flag(self):
        from atrium import server

        sid = "sess-infer-api"
        self.project.set_session_meta(sid, name="API测试")
        with (
            patch.object(server, "P", return_value=self.project),
            patch.object(server.roadmap_auto, "ensure", return_value={"inferring": True}) as mock_ensure,
        ):
            res = await server.infer_session_roadmap(self.project.id, sid, {"auto": True})
            self.assertEqual(res, {"ok": True, "inferring": True})
            mock_ensure.assert_called_once_with(self.project, sid, auto=True, force=False)

            mock_ensure.reset_mock()
            await server.infer_session_roadmap(self.project.id, sid, {"auto": False, "force": True})
            mock_ensure.assert_called_once_with(self.project, sid, auto=False, force=True)

            # auto=True or auto=None must never honor force=True
            mock_ensure.reset_mock()
            await server.infer_session_roadmap(self.project.id, sid, {"auto": True, "force": True})
            mock_ensure.assert_called_once_with(self.project, sid, auto=True, force=False)

            mock_ensure.reset_mock()
            await server.infer_session_roadmap(self.project.id, sid, {"auto": None, "force": True})
            mock_ensure.assert_called_once_with(self.project, sid, auto=True, force=False)

            await server.delete_session_roadmap(self.project.id, sid)
            self.assertTrue(self.project.session_meta(sid).get("roadmap_auto_disabled"))

            await server.put_session_roadmap(self.project.id, sid, {"goal": "重新手动设置", "steps": [{"label": "步骤1", "status": "todo"}]})
            self.assertFalse(self.project.session_meta(sid).get("roadmap_auto_disabled"))

            # Deleting roadmap of an already-deleted session must NOT resurrect it in agents.json
            self.project.deleted.add("sess-gone")
            await server.delete_session_roadmap(self.project.id, "sess-gone")
            self.assertFalse(self.project.session_meta("sess-gone").get("roadmap_auto_disabled"))

    async def test_force_rewrite_races_and_tracker_notes(self):
        import asyncio
        from atrium.board.prompts import TRACKER_SCHEMA
        from atrium.board.roadmap_auto import RoadmapAutoInferrer
        from atrium.harness.util import strict_schema

        # 1. TRACKER_SCHEMA must include `note` and remain valid under strict_schema()
        strict = strict_schema(TRACKER_SCHEMA)
        step_props = strict["properties"]["agents"]["items"]["properties"]["roadmap_steps"]["items"]["properties"]
        self.assertIn("note", step_props)

        inferrer = RoadmapAutoInferrer(self.manager)
        snap_items = [{"kind": "user", "text": "帮我看看登录接口为什么变慢"}, {"kind": "text", "text": "已查清慢查询原因"}]

        # 2. force=True overwrites auto/user/agent roadmaps when auto=False, but NEVER when auto=True
        sid = "sess-force-e2e"
        self.project.set_session_meta(sid, name="重写测试")
        self.project.board.set_roadmap(sid, goal="旧版黑话目标", steps=[{"label": "延迟摸底", "status": "done"}], source="user")

        # Direct auto=True, force=True must be rejected
        res_auto = inferrer.ensure(self.project, sid, auto=True, force=True)
        self.assertFalse(res_auto.get("inferring"))

        fake_h = type(
            "H",
            (),
            {
                "id": "fake",
                "complete_json": AsyncMock(
                    return_value=({"goal": "查清登录接口为什么变慢", "steps": [{"label": "找慢查询", "status": "done", "note": "已定位缺索引导致超时"}]}, {})
                ),
            },
        )()
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_h, "m", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            res = inferrer.ensure(self.project, sid, auto=False, force=True)
            self.assertTrue(res.get("inferring"))
            await asyncio.gather(*list(inferrer._tasks.values()))
        rm = self.project.board.agent(sid)["roadmap"]
        self.assertEqual(rm["goal"], "查清登录接口为什么变慢")
        self.assertEqual(rm["source"], "auto")
        self.assertEqual(rm["steps"][0]["note"], "已定位缺索引导致超时")

        # 3. Concurrent user edit while force=True is waiting on semaphore must NOT be clobbered
        sid_race = "sess-force-sem-race"
        self.project.set_session_meta(sid_race, name="并发保护")
        self.project.board.set_roadmap(sid_race, goal="最初目标", steps=[{"label": "旧步", "status": "todo"}], source="auto")
        inferrer._sem = asyncio.Semaphore(1)
        await inferrer._sem.acquire()  # hold slot so force=True queues before _infer_once starts
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_h, "m", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.ensure(self.project, sid_race, auto=False, force=True)
            # User saves manual edit while force=True is still queued on semaphore
            self.project.board.set_roadmap(sid_race, goal="用户刚手改的目标", steps=[{"label": "手改步骤", "status": "in_progress"}], source="user")
            inferrer._sem.release()
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertEqual(self.project.board.agent(sid_race)["roadmap"]["goal"], "用户刚手改的目标")
        self.assertEqual(self.project.board.agent(sid_race)["roadmap"]["source"], "user")

        # 4. Concurrent agent board.roadmap write while force=True is in-flight must NOT be clobbered
        sid_ag = "sess-force-agent-race"
        self.project.set_session_meta(sid_ag, name="Agent并发保护")
        self.project.board.set_roadmap(sid_ag, goal="旧目标", steps=[{"label": "旧步", "status": "todo"}], source="agent")
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def slow_complete(**_kw):
            entered.set()
            await gate.wait()
            return ({"goal": "过时的重写", "steps": [{"label": "过时步", "status": "done"}]}, {})

        slow_h = type("SlowH", (), {"id": "slow", "complete_json": AsyncMock(side_effect=slow_complete)})()
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(slow_h, "m", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.ensure(self.project, sid_ag, auto=False, force=True)
            await entered.wait()
            self.project.board.set_roadmap(sid_ag, goal="Agent刚更新的新目标", steps=[{"label": "新步骤", "status": "in_progress"}], source="agent")
            gate.set()
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertEqual(self.project.board.agent(sid_ag)["roadmap"]["goal"], "Agent刚更新的新目标")
        self.assertEqual(self.project.board.agent(sid_ag)["roadmap"]["source"], "agent")

        # 5. force=True arriving while a non-force run is in-flight upgrades it instead of silently aborting
        sid_up = "sess-force-upgrade"
        self.project.set_session_meta(sid_up, name="升级测试")
        self.project.board.set_roadmap(sid_up, goal="旧自动目标", steps=[{"label": "旧步", "status": "todo"}], source="auto")
        gate2 = asyncio.Event()
        entered2 = asyncio.Event()

        async def slow_complete2(**_kw):
            entered2.set()
            await gate2.wait()
            return ({"goal": "升级后的新目标", "steps": [{"label": "新步", "status": "done"}]}, {})

        slow_h2 = type("SlowH2", (), {"id": "slow2", "complete_json": AsyncMock(side_effect=slow_complete2)})()
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(slow_h2, "m", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.ensure(self.project, sid_up, auto=True, refresh_auto=True)
            await entered2.wait()
            # Existing roadmap became agent-authored before user clicked Auto-rewrite
            self.project.board.set_roadmap(sid_up, goal="旧Agent目标", steps=[{"label": "旧步", "status": "todo"}], source="agent")
            # Now user explicitly clicks Auto-rewrite (force=True) while the run is still in flight
            inferrer.ensure(self.project, sid_up, auto=False, force=True)
            gate2.set()
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertEqual(self.project.board.agent(sid_up)["roadmap"]["goal"], "升级后的新目标")

        # 6. Whitespace-only step labels with empty goal record empty cooldown instead of failing
        sid_ws = "sess-ws-steps"
        self.project.set_session_meta(sid_ws, name="空白步骤")
        ws_h = type("WsH", (), {"id": "ws", "complete_json": AsyncMock(return_value=({"goal": "  ", "steps": [{"label": "   ", "status": "done"}]}, {}))})()
        with (
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(ws_h, "m", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.ensure(self.project, sid_ws, auto=False, force=True)
            await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertIn((self.project.id, sid_ws), inferrer._empty_at)
        self.assertNotIn((self.project.id, sid_ws), inferrer._failed_at)

        await inferrer.stop()

    async def test_backfill_project_warms_missing_workers_only(self):
        import asyncio
        import time
        from atrium.board.roadmap_auto import BACKFILL_MAX_AGE_S, RoadmapAutoInferrer

        inferrer = RoadmapAutoInferrer(self.manager)
        self.project.set_session_meta("s-ok", name="历史A")
        self.project.set_session_meta("s-old", name="陈旧会话")
        self.project.set_session_meta("s-dis", name="已清空", roadmap_auto_disabled=True)
        now = time.time()
        fake_rows = [
            {"id": "s-ok", "role": "worker", "live": None, "roadmap": None, "updated_at": now - 60},
            {"id": "s-old", "role": "worker", "live": None, "roadmap": None, "updated_at": now - BACKFILL_MAX_AGE_S - 3600},
            {"id": "s-live", "role": "worker", "live": "running", "roadmap": None, "updated_at": now},
            {"id": "s-dis", "role": "worker", "live": None, "roadmap": None, "updated_at": now - 60},
            {"id": "s-git", "role": "git", "live": None, "roadmap": None, "updated_at": now - 60},
            {"id": "s-has", "role": "worker", "live": None, "roadmap": {"goal": "已有", "steps": []}, "updated_at": now - 60},
        ]
        snap_items = [{"kind": "user", "text": "写个脚本"}, {"kind": "text", "text": "已完成"}]
        fake_h = type("H", (), {"id": "fake", "complete_json": AsyncMock(return_value=({"goal": "写脚本", "steps": [{"label": "实现", "status": "done"}]}, {}))})()
        list_mock = AsyncMock(return_value=fake_rows)

        # Default: backfill_on_open is False so opening a project does not fire background LLM calls
        inferrer.backfill_project(self.project)
        self.assertNotIn(self.project.id, inferrer._backfilled_projects)
        self.assertIsNone(inferrer._backfill_tasks.get(self.project.id))

        # When opted in via roadmap_auto.backfill_on_open=True, warms only recent unarchived missing workers
        with (
            patch("atrium.board.roadmap_auto.config.get", side_effect=lambda k, d=None: True if k in ("roadmap_auto.enabled", "roadmap_auto.backfill_on_open") else d),
            patch.object(self.manager, "list_sessions", list_mock),
            patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
            patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_h, "m", "low")]),
            patch("atrium.board.roadmap_auto.hub.publish"),
        ):
            inferrer.backfill_project(self.project)
            t = inferrer._backfill_tasks.get(self.project.id)
            if t:
                await t
        list_mock.assert_awaited_once_with(self.project, include_archived=False, details=False)
        self.assertEqual(self.project.board.agent("s-ok")["roadmap"]["goal"], "写脚本")
        self.assertIsNone(self.project.board.agent("s-old"))
        self.assertIsNone(self.project.board.agent("s-live"))
        self.assertIsNone(self.project.board.agent("s-dis"))
        self.assertIsNone(self.project.board.agent("s-git"))
        await inferrer.stop()

    async def test_auto_infer_respects_config_and_chat_projects(self):
        import asyncio
        from atrium.board.roadmap_auto import ROADMAP_SESSION, RoadmapAutoInferrer, _pick_harness_candidates

        inferrer = RoadmapAutoInferrer(self.manager)
        sid = "sess-gated"
        self.project.set_session_meta(sid, name="门禁测试")
        snap_items = [{"kind": "user", "text": "Fix login bug"}, {"kind": "text", "text": "Done"}]
        seen_captures = []

        async def cap_complete(**kw):
            seen_captures.append(kw.get("capture"))
            return ({"goal": "Fix login", "steps": [{"label": "Patch auth", "status": "done"}]}, {})

        fake_h = type("H", (), {"id": "fake", "complete_json": AsyncMock(side_effect=cap_complete)})()

        # 1. roadmap_auto.enabled=False disables auto inference & backfill, while manual auto=False still runs
        with patch("atrium.board.roadmap_auto.config.get", side_effect=lambda k, d=None: False if k == "roadmap_auto.enabled" else d):
            self.assertEqual(inferrer.ensure(self.project, sid, auto=True), {"inferring": False, "skipped": "disabled"})
            inferrer.backfill_project(self.project)
            self.assertNotIn(self.project.id, inferrer._backfilled_projects)
            with (
                patch.object(self.manager, "snapshot", AsyncMock(return_value={"live": False, "state": None, "items": snap_items})),
                patch("atrium.board.roadmap_auto._pick_harness_candidates", return_value=[(fake_h, "m", "low")]),
                patch("atrium.board.roadmap_auto.hub.publish"),
            ):
                r_manual = inferrer.ensure(self.project, sid, auto=False)
                self.assertTrue(r_manual["inferring"])
                await asyncio.gather(*list(inferrer._tasks.values()))
        self.assertEqual(self.project.board.agent(sid)["roadmap"]["goal"], "Fix login")
        # CaptureContext is passed with ROADMAP_SESSION so calls show up in Requests panel
        self.assertEqual(len(seen_captures), 1)
        self.assertIsNotNone(seen_captures[0])
        self.assertEqual(seen_captures[0].session(), ROADMAP_SESSION)

        # 2. Chat project with roadmap_auto.chats=False skips automatic inference
        self.project.chat = True
        try:
            with patch("atrium.board.roadmap_auto.config.get", side_effect=lambda k, d=None: True if k == "roadmap_auto.enabled" else (False if k == "roadmap_auto.chats" else d)):
                self.assertEqual(inferrer.ensure(self.project, "sess-chat", auto=True), {"inferring": False, "skipped": "disabled"})
                inferrer.backfill_project(self.project)
                self.assertNotIn(self.project.id, inferrer._backfilled_projects)
        finally:
            self.project.chat = False

        # 3. on_turn_end skips duplicate inference when project.tracker is active
        self.project.tracker = type("FakeTracker", (), {"_on": lambda _self: True})()
        try:
            with patch.object(inferrer, "ensure") as mock_ensure:
                inferrer.on_turn_end(self.project, "sess-with-tracker")
                mock_ensure.assert_not_called()
            self.project.tracker = type("OffTracker", (), {"_on": lambda _self: False})()
            with patch.object(inferrer, "ensure") as mock_ensure:
                inferrer.on_turn_end(self.project, "sess-no-tracker")
                mock_ensure.assert_called_once_with(self.project, "sess-no-tracker", auto=True, refresh_auto=True)
        finally:
            self.project.tracker = None

        # 4. set_roadmap preserves existing updated_at on auto/user updates and uses last_active/name for new entries
        old_ts = 1_700_000_000.0
        self.project.board.set_roadmap(
            "sess-old-hist",
            goal="历史目标",
            steps=[{"label": "步骤1", "status": "done"}],
            source="auto",
            name="历史标题",
            last_active=old_ts,
        )
        ag = self.project.board.agent("sess-old-hist")
        self.assertEqual(ag["name"], "历史标题")
        self.assertEqual(ag["updated_at"], old_ts)
        self.assertEqual(ag["stats"]["last_active"], old_ts)
        self.project.board.set_roadmap("sess-old-hist", goal="用户微调", source="user")
        self.assertEqual(self.project.board.agent("sess-old-hist")["updated_at"], old_ts)

        # 5. Explicit roadmap_auto.harness does not silently fall back to other harnesses
        fake_codex = type("H", (), {"id": "codex", "available": lambda _s: (True, "")})()
        fake_claude = type("H", (), {"id": "claude-code", "available": lambda _s: (True, "")})()
        cfg_map = {
            "roadmap_auto.harness": "codex",
            "roadmap_auto.model": "gpt-5-mini",
            "roadmap_auto.effort": "medium",
            "tracker.enabled": True,
            "tracker.harness": "claude-code",
            "defaults.harness": "claude-code",
        }
        with (
            patch("atrium.board.roadmap_auto.config.get", side_effect=lambda k, d=None: cfg_map.get(k, d)),
            patch("atrium.board.roadmap_auto.get_harness", side_effect=lambda hid: fake_codex if hid == "codex" else fake_claude),
        ):
            cands = _pick_harness_candidates()
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0][0].id, "codex")
            self.assertEqual(cands[0][1], "gpt-5-mini")
            self.assertEqual(cands[0][2], "medium")

        # 6. MCP board.roadmap(clear=True) sets roadmap_auto_disabled=True; setting again clears it
        tools = {t.name: t for t in board_toolset(self.project, "sess-mcp-clear")}
        await tools["roadmap"].handler({"goal": "Test", "steps": [{"label": "Step 1", "status": "todo"}]})
        self.assertFalse(self.project.session_meta("sess-mcp-clear").get("roadmap_auto_disabled"))
        await tools["roadmap"].handler({"clear": True})
        self.assertTrue(self.project.session_meta("sess-mcp-clear").get("roadmap_auto_disabled"))
        await tools["roadmap"].handler({"goal": "Test again", "steps": [{"label": "Step 1", "status": "todo"}]})
        self.assertFalse(self.project.session_meta("sess-mcp-clear").get("roadmap_auto_disabled"))

        await inferrer.stop()


if __name__ == "__main__":
    unittest.main()
