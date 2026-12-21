"""Where users' containers run: the least-loaded agent host that is reachable, not draining and not full.

Each web user has one container (all their agents are profiles in it), placed with their first agent and
kept on that host (its data lives there). A host's ``max_agents`` limits these containers: a container
counts while one of its agents is creating or running. ``choose_host`` runs in the transaction that
creates the container record, under one advisory lock, so concurrent creates across all server processes
see each other's placements and cannot overfill a host.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid

from psycopg import AsyncConnection
from starlette.concurrency import run_in_threadpool

from agent_runtime import AgentRuntime, RuntimeUnavailable
from config import HostConfig, Settings, load_hosts_file

logger = logging.getLogger(__name__)

HEALTH_CHECK_SECONDS = 30
ACTIVE_STATUSES = ("creating", "running")


def worker_tag(hosts: tuple[HostConfig, ...]) -> str:
    return "mum-worker-" + hashlib.sha256(repr(hosts).encode()).hexdigest()[:32]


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


async def active_containers_per_host(conn: AsyncConnection, exclude_user: uuid.UUID | None = None) -> dict[str, int]:
    """Containers with an active agent, per host (optionally not counting one user's)."""
    cur = await conn.execute(
        """SELECT c.host, count(*) AS n FROM user_containers c
            WHERE c.user_id IS DISTINCT FROM %s
              AND EXISTS (SELECT 1 FROM agents a WHERE a.user_id = c.user_id AND a.status = ANY(%s))
            GROUP BY c.host""", (exclude_user, list(ACTIVE_STATUSES)))
    return {row["host"]: row["n"] for row in await cur.fetchall()}


async def choose_host(conn: AsyncConnection, settings: Settings, health: HostHealth) -> str:
    """For a user's new container; call inside the transaction that inserts it (the lock is held until commit)."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('agent-placement', 0))")
    used = await active_containers_per_host(conn)
    # A removed slave must not receive a user from a worker awaiting restart.
    registered = ({h.name: h.podman_url for h in load_hosts_file(settings.agent_hosts_file)}
                  if settings.agent_hosts_file else None)
    best: tuple[float, str] | None = None
    for host in settings.hosts():
        if registered is not None and registered.get(host.name) != host.podman_url:
            continue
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


async def check_host_room(conn: AsyncConnection, settings: Settings, host: str, user_id: uuid.UUID) -> None:
    """For running an agent in a user's existing container on its own host: raises NoCapacity when that
    container is not active yet and the host is full. A draining host still takes back its own users.
    Call inside the transaction that marks the agent running or creating."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('agent-placement', 0))")
    config = next((h for h in settings.hosts() if h.name == host), None)
    if config is None:
        raise NoCapacity
    cur = await conn.execute("SELECT 1 FROM agents WHERE user_id = %s AND status = ANY(%s) LIMIT 1",
                             (user_id, list(ACTIVE_STATUSES)))
    if await cur.fetchone() is not None:
        return  # the container already counts
    if config.max_agents is not None and \
            (await active_containers_per_host(conn, exclude_user=user_id)).get(host, 0) >= config.max_agents:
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
