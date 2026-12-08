"""Automatic on-demand & turn-end Roadmap inference for sessions without an explicit roadmap.

Unlike the project-wide Tracker (which may be disabled and only reads incremental deltas),
this inferrer backfills roadmaps for *past* sessions the moment a human opens them — and
refreshes auto-generated roadmaps after a turn ends if the session agent didn't maintain
its own ``board.roadmap``. Results are cached permanently in ``board.json``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import TYPE_CHECKING, Any

from ..capture import CaptureContext
from ..config import RUNTIME_DIR, config
from ..events import hub
from ..harness import get_harness

if TYPE_CHECKING:
    from ..project import Project
    from ..sessions import SessionManager

log = logging.getLogger("atrium.roadmap_auto")

INFER_TIMEOUT = 45
FAILED_COOLDOWN_S = 300
EMPTY_COOLDOWN_S = 120
TURN_REFRESH_COOLDOWN_S = 90
MAX_CONCURRENT = 4
MAX_QUEUED = 8
BACKFILL_LIMIT = 24
BACKFILL_MAX_AGE_S = 7 * 86400
MAX_DIGEST_CHARS = 10_000
ROADMAP_SESSION = "roadmap"  # what its model calls are recorded under (capture.py)
SUPPORTED_HARNESSES = ("antigravity", "claude-code", "codex", "grok")

ROADMAP_INFER_SYSTEM = """
You write a super clear, plain-language node-and-line Session Roadmap for Atrium so a human
switching back to this chat understands in 2 seconds what it is for and where things stand.

Core writing rule — SPEAK LIKE A HUMAN, NOT A REPORT:
- Write the way you would tell a teammate out loud ("what we're doing & which step we're on").
- Translate technical jargon, internal codenames, ticket/PR/job IDs, obscure acronyms, and stiff
  noun-stacks into plain everyday words:
  - Avoid raw labels like "Auth latency triage & smoke POC", "PR #123 workaround", "DB migration
    reconciliation" — say what they actually mean in plain speech (e.g. "Find why login is slow",
    "Work around build error", "Check migrated rows").
  - Prefer natural verb + concrete object ("Fix login timeout", "Run quick test", "Write unit tests"
    / "查清报错原因", "先跑几条试水", "补上单元测试") over crammed noun stacks.
- Write in the language the human uses in the session (e.g. Chinese if their prompts are Chinese).

Field guidelines:
- goal: ONE short, crystal-clear sentence summarizing the core purpose (English: 4–9 words; Chinese:
  ideally 8–20 chars, max 36). Never cram 3 comma-separated clauses that get truncated.
  - Bad: "Investigate auth middleware latency, PR #123 workaround, and cache benchmark"
  - Good: "Fix slow login and verify cache speedup"
  - Bad: "排查后台同步任务的重复配置与接口超时报错"
  - Good: "查清后台同步任务为什么一直报错"
- steps: natural ordered list of real phases (start small with 2–3 steps for simple tasks, or
  include all real phases if the session grew longer — never pad artificially).
  - label: ultra-short plain verb-object phrase that fits under a node without truncation
    (English: 1–3 words; Chinese: ideally 3–6 chars, max 8).
    - Bad: "Investigate auth latency & run smoke tests", "排查接口超时并核对日志"
    - Good: "Find slow query", "查清超时原因"
  - note (optional): ONE plain, concrete sentence (<= 50 chars) with the actual result, key
    number, or blocker shown on hover/tap. No raw file paths, CLI flags, or cryptic IDs.
    - Bad: "Verified src/auth/middleware.ts:142 with --workers=4 under fixture v2"
    - Good: "Found missing index on user_id; query dropped from 2s to 15ms"
  - status:
    - "done": completed work
    - "in_progress": work actively underway right now, or paused mid-task
    - "todo": planned/remaining work not started yet
    - "blocked": hit an unresolved error, failure, or waiting on a blocker

Status rules:
- If the session is NOT currently running (finished/idle) and the agent already delivered its
  answer, mark finished steps as "done" — do NOT leave completed steps as "in_progress".
- Only use "in_progress" if the session is actively running or clearly stopped mid-way.
- If the session has too little real context (e.g. an empty chat or a 1-word test), return
  goal="" and steps=[].
""".strip()

ROADMAP_INFER_SCHEMA = {
    "type": "object",
    "properties": {
        "goal": {"type": "string"},
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "status": {"type": "string", "enum": ["done", "in_progress", "todo", "blocked"]},
                    "note": {"type": "string"},
                },
                "required": ["label", "status"],
            },
        },
    },
    "required": ["goal", "steps"],
}


def _clip(text: Any, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _format_plan_tool(name: str, inp: dict[str, Any]) -> str:
    short = name.rsplit("__", 1)[-1]
    lower = short.lower()
    if short in ("TodoWrite", "update_plan") or "todo" in lower or "plan" in lower:
        raw = inp.get("todos") or inp.get("plan") or inp.get("steps")
        if isinstance(raw, list) and raw:
            parts = []
            for item in raw[:16]:
                if isinstance(item, dict):
                    lbl = item.get("content") or item.get("step") or item.get("label") or item.get("text") or ""
                    st = item.get("status") or ""
                    if lbl:
                        parts.append(f"{lbl}({st})" if st else str(lbl))
                elif isinstance(item, str):
                    parts.append(item)
            if parts:
                return f"PLAN[{short}]: " + _clip(" | ".join(parts), 450)
    if lower in ("status", "board_status"):
        return f"BOARD_STATUS: {inp.get('status')} {inp.get('progress', '')}% — {_clip(inp.get('doing'), 120)}"
    if lower in ("publish", "board_publish"):
        return f"BOARD_CARD: {_clip(inp.get('title'), 120)}"
    if lower in ("note", "board_note"):
        return f"BOARD_NOTE: {_clip(inp.get('text'), 160)}"
    return ""


def extract_session_digest(
    items: list[dict[str, Any]],
    *,
    board_agent: dict[str, Any] | None = None,
    live_state: str | None = None,
    title: str = "",
) -> str:
    """Compress a session's normalized chat items and board metadata into a compact prompt digest."""
    user_lines: list[str] = []
    plan_lines: list[str] = []
    tail_events: list[str] = []

    for it in items or []:
        if not isinstance(it, dict):
            continue
        kind = it.get("kind")
        if it.get("parent"):
            continue  # skip noisy subagent internals
        if kind == "user" and not it.get("command"):
            txt = _clip(it.get("text"), 500)
            if txt:
                user_lines.append(f"USER: {txt}")
                tail_events.append(f"USER: {txt}")
        elif kind == "text":
            txt = _clip(it.get("text"), 450)
            if txt:
                tail_events.append(f"AGENT: {txt}")
        elif kind == "tool":
            name = str(it.get("name") or "")
            inp = it.get("input") if isinstance(it.get("input"), dict) else {}
            plan_line = _format_plan_tool(name, inp)
            if plan_line:
                plan_lines.append(plan_line)
        elif kind == "error":
            txt = _clip(it.get("text"), 240)
            if txt:
                tail_events.append(f"ERROR: {txt}")

    doing = _clip((board_agent or {}).get("doing"), 160)
    summary = _clip((board_agent or {}).get("summary"), 400)
    name = _clip((board_agent or {}).get("name") or title, 100)
    status = (board_agent or {}).get("status") or ""
    progress = (board_agent or {}).get("progress")

    if not user_lines and not tail_events and not plan_lines and not doing and not summary:
        return ""

    parts: list[str] = [
        f"Session: {name or '(untitled)'}",
        f"Live state: {live_state or 'idle/finished'}",
    ]
    if status:
        parts.append(f"Board status: {status} ({progress if progress is not None else 0}%)")
    if doing:
        parts.append(f"Board doing: {doing}")
    if summary:
        parts.append(f"Board summary: {summary}")

    if user_lines:
        # Preserve the original goal (first 2 user prompts) even in long sessions
        first_users = user_lines[:2]
        parts.append("\n## Initial user requests\n" + "\n".join(first_users))

    if plan_lines:
        parts.append("\n## Explicit plans / status updates\n" + "\n".join(plan_lines[-6:]))

    if tail_events:
        parts.append("\n## Recent conversation turns\n" + "\n".join(tail_events[-14:]))

    digest = "\n".join(parts)
    if len(digest) > MAX_DIGEST_CHARS:
        digest = digest[: MAX_DIGEST_CHARS - 20] + "\n… (truncated)"
    return digest


def _pick_harness_candidates() -> list[tuple[Any, str | None, str | None]]:
    """Return ordered ``(harness, model, effort)`` candidates for one-shot JSON inference."""
    explicit_hid = config.get("roadmap_auto.harness") or ""
    explicit_model = config.get("roadmap_auto.model") or ""
    tracker_enabled = bool(config.get("tracker.enabled"))
    tracker_hid = config.get("tracker.harness")
    default_hid = config.get("defaults.harness")

    if explicit_hid:
        ordered_ids = [explicit_hid] if explicit_hid in SUPPORTED_HARNESSES else []
    else:
        preferred = (tracker_hid, default_hid) if tracker_enabled else (default_hid, tracker_hid)
        ordered_ids = []
        for hid in preferred:
            if hid and hid in SUPPORTED_HARNESSES and hid not in ordered_ids:
                ordered_ids.append(hid)

    rm_effort = config.get("roadmap_auto.effort")
    if rm_effort:
        effort: str | None = str(rm_effort)
    else:
        tr_effort = config.get("tracker.effort")
        effort = None if tr_effort == "" else (str(tr_effort) if tr_effort else "low")

    def _collect(ids: list[str]) -> list[tuple[Any, str | None, str | None]]:
        found: list[tuple[Any, str | None, str | None]] = []
        for hid in ids:
            if config.get(f"harnesses.{hid}.enabled") is False:
                continue
            try:
                h = get_harness(hid)
            except Exception:
                continue
            ok, _ = h.available()
            if not ok:
                continue
            if explicit_model:
                model: str | None = explicit_model
            elif tracker_enabled and hid == tracker_hid and config.get("tracker.model"):
                model = config.get("tracker.model")
            else:
                model = config.get(f"harnesses.{hid}.model") or (config.get("tracker.model") if hid == tracker_hid else None) or None
            found.append((h, model, effort))
        return found

    out = _collect(ordered_ids)
    # Only fall back to other harnesses when no explicit harness was configured and none of the preferred ones are available
    if not out and not explicit_hid:
        rest = [hid for hid in SUPPORTED_HARNESSES if hid not in ordered_ids]
        out = _collect(rest)[:1]
    return out


def _pick_harness_and_model() -> tuple[Any, str | None, str | None]:
    """Return the primary ``(harness, model, effort)`` candidate, or ``(None, None, None)``."""
    cands = _pick_harness_candidates()
    return cands[0] if cands else (None, None, None)


class RoadmapAutoInferrer:
    """Deduplicated background backfill & turn-end refresher for session roadmaps."""

    def __init__(self, sessions: "SessionManager"):
        self.sessions = sessions
        self._inflight: set[tuple[str, str]] = set()
        self._failed_at: dict[tuple[str, str], float] = {}
        self._empty_at: dict[tuple[str, str], float] = {}
        self._last_auto_at: dict[tuple[str, str], float] = {}
        self._tasks: dict[tuple[str, str], asyncio.Task[Any]] = {}
        self._backfill_tasks: dict[str, asyncio.Task[Any]] = {}
        self._backfilled_projects: set[str] = set()
        self._force_requested_at: dict[tuple[str, str], float] = {}
        self._sem: asyncio.Semaphore | None = None
        self.cwd = str(RUNTIME_DIR / "roadmap-auto")

    def _semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(MAX_CONCURRENT)
        return self._sem

    @staticmethod
    def _auto_enabled(project: "Project") -> bool:
        if not config.get("roadmap_auto.enabled", True):
            return False
        if getattr(project, "chat", False) and not config.get("roadmap_auto.chats", False):
            return False
        return True

    def is_inferring(self, pid: str, sid: str) -> bool:
        return (pid, sid) in self._inflight

    def backfill_project(self, project: "Project", *, limit: int = BACKFILL_LIMIT) -> None:
        """Warm-backfill missing roadmaps for recent unarchived worker sessions in the background."""
        if not self._auto_enabled(project) or not config.get("roadmap_auto.backfill_on_open", False):
            return
        pid = project.id
        if pid in self._backfilled_projects or pid in self._backfill_tasks:
            return
        self._backfilled_projects.add(pid)
        task = asyncio.create_task(self._backfill_project_run(project, limit=limit), name=f"roadmap-backfill-{pid[:8]}")
        self._backfill_tasks[pid] = task
        task.add_done_callback(lambda t, p=pid: self._backfill_tasks.pop(p, None) if self._backfill_tasks.get(p) is t else None)

    async def _backfill_project_run(self, project: "Project", *, limit: int) -> None:
        try:
            rows = await self.sessions.list_sessions(project, include_archived=False, details=False)
            all_meta = project.sessions_meta()
            cutoff = time.time() - BACKFILL_MAX_AGE_S
            candidates = [
                r["id"]
                for r in rows
                if r.get("role", "worker") == "worker"
                and r.get("live") not in ("starting", "running")
                and not r.get("roadmap")
                and not (all_meta.get(r["id"]) or {}).get("roadmap_auto_disabled")
                and (not r.get("updated_at") or float(r["updated_at"]) >= cutoff)
            ][:limit]
            for i in range(0, len(candidates), MAX_CONCURRENT):
                wave_tasks: list[asyncio.Task[Any]] = []
                for sid in candidates[i : i + MAX_CONCURRENT]:
                    res = self.ensure(project, sid, auto=True)
                    if res.get("inferring"):
                        t = self._tasks.get((project.id, sid))
                        if t is not None:
                            wave_tasks.append(t)
                if wave_tasks:
                    await asyncio.gather(*wave_tasks, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("roadmap project backfill failed for %s", project.name, exc_info=True)

    def ensure(
        self,
        project: "Project",
        sid: str,
        *,
        auto: bool = True,
        refresh_auto: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Schedule background roadmap inference if needed. Returns immediate status dict."""
        if not sid or sid in project.deleted:
            return {"inferring": False, "skipped": "deleted"}
        meta = project.session_meta(sid)
        if meta.get("role", "worker") != "worker":
            return {"inferring": False, "skipped": "non-worker"}
        if auto and (not self._auto_enabled(project) or meta.get("roadmap_auto_disabled")):
            return {"inferring": False, "skipped": "disabled"}
        if not auto and meta.get("roadmap_auto_disabled"):
            project.set_session_meta(sid, roadmap_auto_disabled=False)

        allow_force = bool(force and not auto)
        existing = (project.board.agent(sid) or {}).get("roadmap")
        has_existing = isinstance(existing, dict) and bool(existing.get("goal") or existing.get("steps"))
        if has_existing and not allow_force:
            src = existing.get("source") or "agent"
            if not refresh_auto or src in ("user", "agent"):
                return {"inferring": False, "roadmap": existing}
            if refresh_auto and src == "tracker" and config.get("tracker.enabled"):
                return {"inferring": False, "roadmap": existing}

        now = time.time()
        key = (project.id, sid)
        if key in self._inflight:
            if allow_force:
                self._force_requested_at[key] = now
            return {"inferring": True}

        if auto:
            if now - self._failed_at.get(key, 0.0) < FAILED_COOLDOWN_S:
                return {"inferring": False, "skipped": "cooldown"}
            if not refresh_auto and now - self._empty_at.get(key, 0.0) < EMPTY_COOLDOWN_S:
                return {"inferring": False, "skipped": "empty"}
            if refresh_auto and has_existing and now - self._last_auto_at.get(key, 0.0) < TURN_REFRESH_COOLDOWN_S:
                return {"inferring": False, "skipped": "recent"}
            if len(self._inflight) >= MAX_QUEUED:
                return {"inferring": False, "skipped": "busy"}
        elif len(self._inflight) >= MAX_QUEUED * 2:
            return {"inferring": False, "skipped": "busy"}

        self._inflight.add(key)
        if allow_force:
            self._force_requested_at[key] = now
        hub.publish(f"project:{project.id}", {"type": "session_roadmap_inferring", "session_id": sid, "inferring": True})
        task = asyncio.create_task(
            self._run(project, sid, auto=auto, force=allow_force, requested_at=now),
            name=f"roadmap-auto-{sid[:12]}",
        )
        self._tasks[key] = task
        task.add_done_callback(lambda t, k=key: self._tasks.pop(k, None) if self._tasks.get(k) is t else None)
        return {"inferring": True}

    async def cancel_project(self, pid: str) -> None:
        self._backfilled_projects.discard(pid)
        tasks = [t for (p, _), t in list(self._tasks.items()) if p == pid]
        bf = self._backfill_tasks.pop(pid, None)
        if bf is not None:
            tasks.append(bf)
        for t in tasks:
            t.cancel()
        if tasks:
            try:
                async with asyncio.timeout(2.0):
                    await asyncio.gather(*tasks, return_exceptions=True)
            except TimeoutError:
                pass
        for store in (self._force_requested_at, self._failed_at, self._empty_at, self._last_auto_at):
            for k in [k for k in store if k[0] == pid]:
                store.pop(k, None)

    async def stop(self) -> None:
        tasks = [*self._tasks.values(), *self._backfill_tasks.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                async with asyncio.timeout(2.0):
                    await asyncio.gather(*tasks, return_exceptions=True)
            except TimeoutError:
                pass
        self._tasks.clear()
        self._backfill_tasks.clear()
        self._backfilled_projects.clear()
        self._inflight.clear()
        self._force_requested_at.clear()

    def on_turn_end(self, project: "Project", sid: str) -> None:
        """Refresh auto-generated (or missing) roadmaps after a worker turn completes."""
        try:
            tracker = getattr(project, "tracker", None)
            if tracker is not None and tracker._on():
                return  # Tracker.after_turn() already maintains fallback roadmaps for this project
            self.ensure(project, sid, auto=True, refresh_auto=True)
        except Exception:
            log.debug("roadmap auto turn-end trigger failed for %s", sid, exc_info=True)

    async def _run(
        self,
        project: "Project",
        sid: str,
        *,
        auto: bool,
        force: bool = False,
        requested_at: float | None = None,
    ) -> None:
        key = (project.id, sid)
        try:
            async with self._semaphore():
                await self._infer_once(project, sid, auto=auto, force=force, requested_at=requested_at)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._failed_at[key] = time.time()
            log.warning("roadmap auto-infer failed for %s/%s: %s", project.name, sid, e)
        finally:
            self._inflight.discard(key)
            self._force_requested_at.pop(key, None)
            hub.publish(f"project:{project.id}", {"type": "session_roadmap_inferring", "session_id": sid, "inferring": False})

    async def _complete_with_fallback(
        self,
        digest: str,
        *,
        capture: CaptureContext | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        candidates = _pick_harness_candidates()
        if not candidates:
            h, m, e = _pick_harness_and_model()
            if h is not None:
                candidates = [(h, m, e)]
        if not candidates:
            return None, ""
        os.makedirs(self.cwd, exist_ok=True)
        last_err: Exception | None = None
        for harness, model, effort in candidates:
            try:
                async with asyncio.timeout(INFER_TIMEOUT):
                    try:
                        data, _usage = await harness.complete_json(
                            system=ROADMAP_INFER_SYSTEM,
                            prompt=digest,
                            schema=ROADMAP_INFER_SCHEMA,
                            model=model,
                            effort=effort,
                            cwd=self.cwd,
                            capture=capture,
                        )
                    except ValueError:
                        if effort is None:
                            raise
                        # Retry once without effort (e.g. Antigravity custom models without "low" effortModel)
                        data, _usage = await harness.complete_json(
                            system=ROADMAP_INFER_SYSTEM,
                            prompt=digest,
                            schema=ROADMAP_INFER_SCHEMA,
                            model=model,
                            effort=None,
                            cwd=self.cwd,
                            capture=capture,
                        )
                if isinstance(data, dict):
                    return data, harness.id
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_err = exc
                log.debug("roadmap auto candidate %s failed: %s", getattr(harness, "id", "?"), exc)
        if last_err is not None:
            raise last_err
        return None, ""

    async def _infer_once(
        self,
        project: "Project",
        sid: str,
        *,
        auto: bool,
        force: bool = False,
        requested_at: float | None = None,
    ) -> dict[str, Any] | None:
        key = (project.id, sid)
        started_at = requested_at if requested_at is not None else time.time()
        if sid in project.deleted:
            return None

        # Gather full transcript items without blocking the caller
        snap = await self.sessions.snapshot(project, sid)
        items = snap.get("items") or []
        live_state = snap.get("state") if snap.get("live") else None
        board_agent = project.board.agent(sid)
        meta = project.session_meta(sid)
        summary = None
        if not board_agent or not meta.get("name"):
            try:
                summary = await self.sessions.find_summary(project, sid)
            except Exception:
                summary = None
        title = meta.get("name") or (summary.title if summary else "") or ""
        last_active: float | None = summary.updated_at if summary and summary.updated_at else None
        if last_active is None:
            for it in reversed(items):
                ts = it.get("ts") if isinstance(it, dict) else None
                if isinstance(ts, (int, float)) and ts > 0:
                    last_active = float(ts)
                    break

        digest = extract_session_digest(items, board_agent=board_agent, live_state=live_state, title=title)
        if not digest:
            self._empty_at[key] = time.time()
            return None

        turn = {
            "id": f"roadmap-{int(started_at * 1000)}-{sid[:8]}",
            "text": f"Roadmap for {title or sid[:12]} ({'auto' if auto else 'manual'})",
            "ts": started_at,
        }
        cap = CaptureContext(project.id, lambda: ROADMAP_SESSION, lambda _s, t=turn: t, oneshot=True)
        data, used_hid = await self._complete_with_fallback(digest, capture=cap)
        if not isinstance(data, dict):
            self._failed_at[key] = time.time()
            return None

        goal = str(data.get("goal") or "").strip()
        raw_steps = data.get("steps") if isinstance(data.get("steps"), list) else []
        steps = [
            s
            for s in raw_steps
            if (isinstance(s, dict) and str(s.get("label") or s.get("title") or s.get("name") or "").strip())
            or (isinstance(s, str) and s.strip())
        ]
        if not goal and not steps:
            self._empty_at[key] = time.time()
            return None

        # Never clobber a user/agent roadmap or explicit clear that occurred while we were inferring
        if sid in project.deleted:
            return None
        if project.session_meta(sid).get("roadmap_auto_disabled"):
            return None
        effective_force = force or (key in self._force_requested_at)
        cutoff = self._force_requested_at.get(key, started_at)
        cur = (project.board.agent(sid) or {}).get("roadmap")
        if isinstance(cur, dict):
            if effective_force:
                if cur.get("source") in ("user", "agent") and (cur.get("updated_at") or 0) >= cutoff:
                    return None
            elif cur.get("source") in ("user", "agent"):
                return None

        rm = project.board.set_roadmap(
            sid,
            goal=goal if effective_force else (goal or None),
            steps=steps,
            source="auto",
            name=title or None,
            last_active=last_active,
        )
        self._failed_at.pop(key, None)
        self._empty_at.pop(key, None)
        self._last_auto_at[key] = time.time()
        log.info("auto-inferred roadmap for %s/%s (%d steps via %s)", project.name, sid[:12], len((rm or {}).get("steps") or []), used_hid)
        return rm
