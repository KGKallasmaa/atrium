"""Minimal async JSON-RPC client for ``codex app-server`` (stdio, newline-delimited JSON).

One process hosts many threads. Notifications and server-initiated requests are
routed to per-thread listeners by ``params.threadId``; anything else goes to the
global listeners.

An app-server that stops answering doesn't come back by itself, and every request would wait out its timeout: the
session lists, a chat, a new agent, the whole page, until Atrium restarts. So a request left unanswered for a few
seconds has the app-server asked whether it answers at all (``_suspect``); one that doesn't is stopped, and the next
request starts another.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import time
from typing import Any, Awaitable, Callable

from ..capture import loopback_env

log = logging.getLogger("atrium.codex.rpc")

Listener = Callable[[str, dict[str, Any]], None]
RequestHandler = Callable[[str, dict[str, Any]], Awaitable[Any]]

CLIENT_INFO = {"name": "atrium", "title": "Atrium", "version": "0.1.0"}
# harnesses.codex.binary values that mean the bundled CLI (else the codex on PATH). "codex" was the default
# before the CLI was bundled, and settings files seeded back then still say so.
DEFAULT_BINARIES = ("", "codex")
# A request unanswered for CHECK_AFTER seconds asks the app-server something it answers in a millisecond
# (server/diagnostics). No answer to that in PING_TIMEOUT, and not a word from it meanwhile: it is stuck.
CHECK_AFTER = 5
PING_TIMEOUT = 10
STUCK = "Codex app-server stopped answering, and Atrium stopped it: the next request starts a new one"
# asked again of the new app-server when a stuck one was stopped before it answered: requests that only read
READS = frozenset({"thread/list", "thread/read", "thread/turns/list", "thread/goal/get", "config/read", "model/list", "skills/list"})


class RpcError(RuntimeError):
    def __init__(self, error: dict[str, Any]):
        super().__init__(error.get("message") or str(error))
        self.code = error.get("code")
        self.data = error.get("data")


class Restarted(RuntimeError):
    """The app-server stopped answering and was stopped before it answered this."""


def bundled_codex() -> tuple[str, str | None] | None:
    """The Codex CLI that comes with Atrium (the ``openai-codex-cli-bin`` wheel) and the directory of
    its helper tools (``rg``), or None when that package isn't installed."""
    try:
        from codex_cli_bin import bundled_codex_path, bundled_path_dir

        path_dir = bundled_path_dir()
        return str(bundled_codex_path()), str(path_dir) if path_dir else None
    except (ImportError, FileNotFoundError):
        return None


class AppServerClient:
    def __init__(self, binary: str = "", extra_args: list[str] | None = None):
        self.binary = binary  # "" / "codex" = the bundled Codex (else the one on PATH); or a path / another command
        self.extra_args = extra_args or []
        self.proc: asyncio.subprocess.Process | None = None
        self.path: str | None = None  # the executable the app-server was started from
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._thread_listeners: dict[str, Listener] = {}
        self._thread_handlers: dict[str, RequestHandler] = {}
        self._global_listeners: list[Listener] = []
        self._reader: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self.initialize_result: dict[str, Any] | None = None
        self.stderr_tail: list[str] = []
        self._heard = 0.0  # when the app-server last wrote anything (time.monotonic())
        self._check: asyncio.Task | None = None  # asking whether it answers at all (_suspect)
        self._answered = 0.0  # when that last found it answering
        self._stuck: asyncio.subprocess.Process | None = None  # the process stopped for not answering

    # ---- lifecycle ---------------------------------------------------------
    @property
    def alive(self) -> bool:
        # and heard: one whose output is no longer read (stopped as stuck, its reader gone) answers nothing
        return self.proc is not None and self.proc.returncode is None and self._reader is not None and not self._reader.done()

    def resolve_binary(self) -> str | None:
        if self.binary in DEFAULT_BINARIES:
            bundled = bundled_codex()
            return bundled[0] if bundled else shutil.which("codex")
        b = os.path.expanduser(self.binary)
        if os.path.isabs(b):
            return b if os.access(b, os.X_OK) else None
        return shutil.which(b)

    def not_found(self) -> str:
        if self.binary in DEFAULT_BINARIES:
            return "Codex CLI not found: the bundled one (openai-codex-cli-bin) isn't installed (run make install) and there is no codex on PATH."
        return f"Codex CLI not found ({self.binary}). Install it, or clear harnesses.codex.binary in Atrium settings to use the bundled one."

    async def ensure_started(self) -> None:
        async with self._lock:
            if self.alive:
                return
            for old in (self._reader, self._stderr_task):  # the last process's: its waiters are told, not the new one's
                if old is not None and not old.done():
                    old.cancel()
                    await asyncio.wait({old})
            path = self.resolve_binary()
            if not path:
                raise FileNotFoundError(self.not_found())
            self.path = path
            env = {**os.environ, **loopback_env(os.environ)}  # a thread's capture proxy is on loopback: never through HTTP_PROXY
            bundled = bundled_codex()
            if bundled and bundled[1] and path == bundled[0]:  # its helper tools go first on PATH, as in OpenAI's own SDK
                env["PATH"] = os.pathsep.join(p for p in (bundled[1], os.environ.get("PATH")) if p)
            self.proc = await asyncio.create_subprocess_exec(
                path, "app-server", *self.extra_args,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=env, limit=64 * 1024 * 1024,
            )
            self._reader = asyncio.create_task(self._read_loop(self.proc), name="codex-rpc-reader")
            self._stderr_task = asyncio.create_task(self._stderr_loop(self.proc), name="codex-rpc-stderr")
            self.initialize_result = await self._request_raw(
                "initialize", {"clientInfo": CLIENT_INFO, "capabilities": {"experimentalApi": True}}, timeout=60, check=False
            )
            async with asyncio.timeout(PING_TIMEOUT):  # (with the lock held: every request waits for it)
                await self.notify("initialized", {})

    async def close(self) -> None:
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.stdin.close()  # type: ignore[union-attr]
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except Exception:
                self.proc.kill()
        if self._reader:
            self._reader.cancel()
        if self._stderr_task:
            self._stderr_task.cancel()

    # ---- routing -----------------------------------------------------------
    def add_thread(self, thread_id: str, listener: Listener, handler: RequestHandler) -> None:
        self._thread_listeners[thread_id] = listener
        self._thread_handlers[thread_id] = handler

    def remove_thread(self, thread_id: str) -> None:
        self._thread_listeners.pop(thread_id, None)
        self._thread_handlers.pop(thread_id, None)

    def add_listener(self, listener: Listener) -> None:
        self._global_listeners.append(listener)

    # ---- io ----------------------------------------------------------------
    async def _write(self, msg: dict[str, Any]) -> None:
        proc = self.proc
        if not self.alive or proc is None:
            raise RuntimeError("codex app-server is not running")
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode()
        async with self._write_lock:
            try:
                proc.stdin.write(data)  # type: ignore[union-attr]
                await proc.stdin.drain()  # type: ignore[union-attr]
            except (BrokenPipeError, ConnectionResetError) as e:
                if self._stuck is proc:
                    raise Restarted(STUCK) from e
                raise

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._write({"method": method, "params": params or {}})

    async def _request_raw(self, method: str, params: dict[str, Any] | None, timeout: float | None, check: bool = True) -> Any:
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        later = asyncio.get_running_loop().call_later(CHECK_AFTER, self._suspect) if check else None
        try:
            async with asyncio.timeout(timeout):  # the write too: an app-server that stopped reading would hold it for good
                await self._write({"method": method, "id": rid, "params": params or {}})
                return await fut
        except TimeoutError:
            if timeout is None:
                raise
            raise TimeoutError(f"codex app-server didn't answer {method} in {timeout:g} s") from None
        finally:
            if later:
                later.cancel()
            self._pending.pop(rid, None)
            if fut.done() and not fut.cancelled():
                fut.exception()  # (read: it may have been told as its request ended another way, its write failing)

    async def request(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = 120) -> Any:
        await self.ensure_started()
        try:
            return await self._request_raw(method, params, timeout)
        except (Restarted, BrokenPipeError, ConnectionResetError):
            if method not in READS:
                raise
            await self.ensure_started()  # the same question, of the app-server started in its place
            return await self._request_raw(method, params, timeout)

    def _suspect(self) -> None:
        """A request has waited CHECK_AFTER: does the app-server answer at all? One check at a time, and none for
        CHECK_AFTER after one found it answering: a slow request isn't a stuck app-server."""
        if self._check is None and self.proc is not None and self.alive and time.monotonic() - self._answered > CHECK_AFTER:
            self._check = asyncio.create_task(self._probe(self.proc), name="codex-rpc-check")
            self._check.add_done_callback(lambda _t: setattr(self, "_check", None))

    async def _probe(self, proc: asyncio.subprocess.Process) -> None:
        asked = time.monotonic()
        try:
            await self._request_raw("server/diagnostics", {}, PING_TIMEOUT, check=False)
        except RpcError:
            pass  # an answer all the same (from an app-server that doesn't know the method)
        except TimeoutError:
            if self.proc is not proc or proc.returncode is not None:
                return
            if self._heard > asked:  # it goes on saying things (a turn's progress): slow, not stuck
                log.warning("codex app-server didn't answer server/diagnostics in %s s, but isn't silent: left running", PING_TIMEOUT)
                return
            log.warning("codex app-server (pid %s) stopped answering: stopping it, the next request starts another", proc.pid)
            self._stuck = proc
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(10):
                    await proc.wait()
            if self.proc is proc and self._reader and not self._reader.done():  # (its output kept open by a child of its)
                self._reader.cancel()  # what waits on it is told now
            return
        except Exception:  # it exited meanwhile
            return
        self._answered = time.monotonic()

    async def _stderr_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").rstrip()
            self.stderr_tail = (self.stderr_tail + [line])[-40:]
            log.debug("codex stderr: %s", line)

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        try:
            async for raw in proc.stdout:
                self._heard = time.monotonic()
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.debug("non-json from codex: %s", line[:200])
                    continue
                self._dispatch(msg)
        except Exception:
            log.exception("codex reader crashed")
        finally:
            if proc.returncode is None:  # the reader crashed: nothing the app-server answers could be heard any more
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            if self._stuck is proc:
                err: Exception = Restarted(STUCK)
            else:
                err = RuntimeError("codex app-server exited" + (f": {self.stderr_tail[-1]}" if self.stderr_tail else ""))
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            for listener in list(self._thread_listeners.values()) + self._global_listeners:
                try:
                    listener("atrium/disconnected", {"reason": str(err)} if self._stuck is proc else {})
                except Exception:
                    pass

    def _dispatch(self, msg: dict[str, Any]) -> None:
        if "id" in msg and "method" not in msg:  # response
            fut = self._pending.get(msg["id"])
            if fut and not fut.done():
                if "error" in msg:
                    fut.set_exception(RpcError(msg["error"]))
                else:
                    fut.set_result(msg.get("result"))
            return
        method = msg.get("method", "")
        params = msg.get("params") or {}
        tid = params.get("threadId") or params.get("conversationId") or (params.get("thread") or {}).get("id")
        if "id" in msg:  # server -> client request
            asyncio.create_task(self._serve(msg["id"], method, params, tid))
            return
        listener = self._thread_listeners.get(tid) if tid else None
        targets = [listener] if listener else []
        targets += self._global_listeners
        for t in targets:
            try:
                t(method, params)
            except Exception:
                log.exception("listener failed for %s", method)

    async def _serve(self, rid: Any, method: str, params: dict[str, Any], tid: str | None) -> None:
        handler = self._thread_handlers.get(tid) if tid else None
        try:
            if handler is None:
                if method == "currentTime/read":
                    import time

                    result: Any = {"unixTimeMs": int(time.time() * 1000)}
                else:
                    raise RuntimeError(f"no handler for {method}")
            else:
                result = await handler(method, params)
            await self._write({"id": rid, "result": result})
        except Exception as e:
            log.warning("server request %s failed: %s", method, e)
            try:
                await self._write({"id": rid, "error": {"code": -32000, "message": str(e)}})
            except Exception:
                pass
