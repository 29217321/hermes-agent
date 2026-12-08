"""Where new agents run: the least-loaded agent host that is reachable, not draining and not full.

An agent stays on the host it was placed on (its data volume lives there). ``choose_host`` runs in
the transaction that inserts the agent, under one advisory lock, so concurrent creates across all
server processes see each other's placements and cannot overfill a host.
"""

from __future__ import annotations

import asyncio
import logging

from psycopg import AsyncConnection
from starlette.concurrency import run_in_threadpool

from agent_runtime import AgentRuntime, RuntimeUnavailable
from config import Settings

logger = logging.getLogger(__name__)

HEALTH_CHECK_SECONDS = 30
ACTIVE_STATUSES = ("creating", "running")


class NoCapacity(Exception):
    """Every host is full, draining or unreachable."""


class HostHealth:
    """Last ping result per host, kept per server process. A host not checked yet counts as up."""

    def __init__(self) -> None:
        self._down: set[str] = set()

    def is_up(self, host: str) -> bool:
        return host not in self._down

    def record(self, host: str, up: bool) -> None:
        if up and host in self._down:
            logger.info("agent host %s is reachable again", host)
            self._down.discard(host)
        elif not up and host not in self._down:
            logger.warning("agent host %s is unreachable; no new agents are placed there", host)
            self._down.add(host)


async def active_agents_per_host(conn: AsyncConnection) -> dict[str, int]:
    cur = await conn.execute(
        "SELECT host, count(*) AS n FROM agents WHERE status = ANY(%s) GROUP BY host", (list(ACTIVE_STATUSES),))
    return {row["host"]: row["n"] for row in await cur.fetchall()}


async def choose_host(conn: AsyncConnection, settings: Settings, health: HostHealth) -> str:
    """Call inside the transaction that inserts the agent; the lock is held until it commits."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('agent-placement', 0))")
    used = await active_agents_per_host(conn)
    best: tuple[float, str] | None = None
    for host in settings.hosts():
        count = used.get(host.name, 0)
        if host.draining or not health.is_up(host.name):
            continue
        if host.max_agents is not None and count >= host.max_agents:
            continue
        load = count / host.max_agents if host.max_agents else 0.0
        if best is None or load < best[0]:  # ties keep the order of the hosts file
            best = (load, host.name)
    if best is None:
        raise NoCapacity
    return best[1]


async def check_host_room(conn: AsyncConnection, settings: Settings, host: str) -> None:
    """For resuming an agent on its own host: raises NoCapacity when that host is full. A draining host
    still takes back its own agents. Call inside the transaction that marks the agent running."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('agent-placement', 0))")
    config = next((h for h in settings.hosts() if h.name == host), None)
    if config is None:
        raise NoCapacity
    if config.max_agents is not None and (await active_agents_per_host(conn)).get(host, 0) >= config.max_agents:
        raise NoCapacity


async def watch_hosts(runtime: AgentRuntime, settings: Settings, health: HostHealth,
                      interval: float = HEALTH_CHECK_SECONDS) -> None:
    """Pings every host now and then every ``interval`` seconds; runs until cancelled."""
    async def check(name: str) -> None:
        try:
            await run_in_threadpool(runtime.ping, name)
        except RuntimeUnavailable as exc:
            logger.debug("ping of agent host %s failed: %s", name, exc)
            health.record(name, False)
        else:
            health.record(name, True)

    while True:
        await asyncio.gather(*(check(host.name) for host in settings.hosts()))
        await asyncio.sleep(interval)
