"""Agent host status for operators: ``python hosts.py`` (reads Server/.env like the server).

Shows every host from AGENT_HOSTS_FILE (or the single default host) with its active agents, its
limit, whether it is draining and whether its Podman answers.
"""

from __future__ import annotations

import psycopg
from psycopg.rows import dict_row

from agent_runtime import PodmanRuntime, RuntimeUnavailable
from config import load_settings
from placement import ACTIVE_STATUSES


def main() -> None:
    settings = load_settings()
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        rows = conn.execute("SELECT host, count(*) AS n FROM agents WHERE status = ANY(%s) GROUP BY host",
                            (list(ACTIVE_STATUSES),)).fetchall()
    active = {row["host"]: row["n"] for row in rows}
    runtime = PodmanRuntime(settings)
    print(f"{'HOST':<16} {'AGENTS':>8} {'LIMIT':>6}  {'STATE':<9} PODMAN")
    try:
        for host in settings.hosts():
            try:
                runtime.ping(host.name)
                reach = "ok"
            except RuntimeUnavailable as exc:
                reach = f"unreachable: {exc}"
            limit = "-" if host.max_agents is None else str(host.max_agents)
            state = "draining" if host.draining else "active"
            print(f"{host.name:<16} {active.pop(host.name, 0):>8} {limit:>6}  {state:<9} {reach}")
    finally:
        runtime.close()
    for name, count in sorted(active.items()):
        print(f"{name:<16} {count:>8} {'?':>6}  {'unknown':<9} not in AGENT_HOSTS_FILE: these agents cannot be reached")


if __name__ == "__main__":
    main()
