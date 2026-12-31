"""A profile's gateway owner in this process, for tests that drive the classic CLI's ``GatewaySessionStore``.

``GatewayOwner`` runs a real session authority (``initialize_session_authority``) on its own loop thread; each store
:meth:`GatewayOwner.client` hands out is a ``GatewaySessionStore`` on a real ``GatewayConnection`` whose requests run
through ``AuthorityConnection.dispatch`` on that loop, so the CLI's synchronous calls reach the owner as they do in
production. ``persistence`` is the owner's storage interface handle, for seeding and reading rows.
"""
import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

from hermes_cli.gateway_client import rpc_error
from hermes_cli.gateway_connection import GatewayConnection
from hermes_cli.gateway_session_store import GatewaySessionStore


class _Life:
    """One socket to the owner: each request runs on the owner's loop."""

    def __init__(self, connection, loop):
        self.connection, self.loop = connection, loop
        self.events = asyncio.Queue()

    async def rpc(self, method, *, _timeout=None, **params):
        frame = {"id": 1, "method": method, "params": params}
        reply = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self.connection.dispatch(frame), self.loop))
        if "error" in reply:
            raise rpc_error(reply["error"])
        return reply["result"]


class GatewayOwner:
    """The profile at *home*'s gateway; ``close`` stops it and every client it handed out."""

    def __init__(self, home, monkeypatch):
        from gateway import run
        from gateway.config import GatewayConfig
        from gateway.session import SessionStore
        monkeypatch.setattr(run, "_load_gateway_config",
                            lambda *a, **k: {"platform_toolsets": {"cli": []}, "model": "m"})
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.store = SessionStore(home / "sessions", GatewayConfig())
        self.persistence = self.store.persistence
        self.lives, self.clients = [], []
        self._closed = False
        self.authority = self._run(self._boot(str(home)))

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(30)

    async def _boot(self, profile):
        from gateway.session_authority import initialize_session_authority
        runner = SimpleNamespace(session_store=self.store, _session_db=self.persistence, adapters={}, _draining=False,
                                 _cached_agent_for=lambda route: None, _evict_cached_agent=lambda route: None)
        runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
        runner._adapters_for_profile = lambda profile: runner.adapters  # /new and /clear send command.observe
        return await initialize_session_authority(runner, profile_id=profile, instance_id="owner")

    async def _open(self):
        from gateway.session_controls import AuthorityConnection
        self.lives.append(_Life(AuthorityConnection(self.authority, object(), {"user_id": "owner"}), self.loop))
        return self.lives[-1]

    @asynccontextmanager
    async def _dial(self):
        yield await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._open(), self.loop))

    def client(self):
        """A classic CLI's session store on its own connection to this owner."""
        self.clients.append(GatewaySessionStore(GatewayConnection(connect=self._dial)))
        return self.clients[-1]

    async def _drain(self):
        """Cancel leftover tasks, then release the loop's async-generators and default executor.

        ``asyncio.to_thread`` workers (the ``asyncio_*`` threads) park on the default
        executor's queue forever once the loop stops: only ``shutdown_default_executor``
        reclaims them (t_dd537189). Cancelling pending tasks first keeps their graphs —
        and the sqlite handles they hold — from keeping the loop alive.
        """
        tasks = [task for task in asyncio.all_tasks(self.loop) if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.loop.shutdown_asyncgens()
        await self.loop.shutdown_default_executor()

    def _quiesce(self):
        """Stop and close the loop however far teardown got; partial teardown must still reclaim.

        Stopping without closing left the loop (and every object its tasks reference)
        alive for the whole process; and ``loop.close()`` alone never reaps the default
        executor's workers. Drain first, but never let a failing drain skip the stop/close.
        """
        if self.thread.is_alive():
            # Skipped when the loop thread already died: a coroutine cannot be
            # scheduled onto a dead loop, so attempting the drain would only
            # burn the full 30 s _run timeout before the stop/close below.
            try:
                self._run(self._drain())
            except Exception:
                pass  # wedged: the stop/close below still runs
        try:
            if self.thread.is_alive():
                self.loop.call_soon_threadsafe(self.loop.stop)
                self.thread.join(5)
        finally:
            if not self.thread.is_alive():
                self.loop.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            for client in self.clients:
                client.connection.close()
                client.close_reader()
            for life in self.lives:
                self._run(life.connection.close())
            self.store.close_all_db_handles()
        finally:
            self._quiesce()
