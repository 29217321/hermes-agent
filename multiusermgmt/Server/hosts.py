"""Agent host status for operators: ``python hosts.py`` (reads Server/.env like the server).

Shows every host from AGENT_HOSTS_FILE (or the single default host) with its active agents, its
limit, whether it is draining and whether its Podman answers.

``python hosts.py --list-agents [--user EMAIL]`` shows, for every web user's agent, its container, host and
the host directory that holds its Hermes data (HERMES_HOME).

``python hosts.py --restart-agents`` restarts every running agent container, e.g. after ``hermes update``
on the host when agents run the host's install (HERMES_INSTALL_DIR): each one then starts on the new code.
"""

from __future__ import annotations

import argparse

import psycopg
from psycopg.rows import dict_row

from agent_runtime import PodmanRuntime, RuntimeUnavailable
from config import load_settings
from placement import ACTIVE_STATUSES


def restart_agents(settings, runtime) -> int:
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        agents = conn.execute("SELECT host, container_name FROM agents WHERE status = 'running' "
                              "ORDER BY host, container_name").fetchall()
    failed = 0
    for agent in agents:
        try:
            runtime.restart(agent["host"], agent["container_name"])
            print(f"restarted {agent['container_name']} on {agent['host']}")
        except RuntimeUnavailable as exc:
            failed += 1
            print(f"FAILED   {agent['container_name']} on {agent['host']}: {exc}")
    print(f"{len(agents) - failed} restarted, {failed} failed")
    return 1 if failed else 0


def list_agents(settings, email: str | None) -> int:
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        rows = conn.execute(
            """SELECT coalesce(u.email, u.display_name) AS owner, u.id AS user_id, a.id, a.name, a.status, a.host,
                      a.container_name, a.data_dir, a.volume_name
                 FROM agents a JOIN users u ON u.id = a.user_id
                WHERE %s::text IS NULL OR u.email = lower(%s::text)
                ORDER BY owner, a.created_at""", (email, email)).fetchall()
    for row in rows:
        data = row["data_dir"] or f"podman volume {row['volume_name']} (podman volume inspect --format '{{{{.Mountpoint}}}}')"
        print(f"{row['owner']}  (user {row['user_id']})\n"
              f"  agent     {row['name']}  [{row['status']}]  {row['id']}\n"
              f"  container {row['container_name']} on host {row['host']}\n"
              f"  data      {data}\n")
    print(f"{len(rows)} agent(s)")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--restart-agents", action="store_true",
                        help="restart every running agent container (after `hermes update` on the host)")
    parser.add_argument("--list-agents", action="store_true",
                        help="show each web user's agents with their container, host and data directory")
    parser.add_argument("--user", metavar="EMAIL", help="with --list-agents: only this user's agents")
    options = parser.parse_args()
    settings = load_settings()
    if options.list_agents:
        raise SystemExit(list_agents(settings, options.user))
    if options.restart_agents:
        runtime = PodmanRuntime(settings)
        try:
            raise SystemExit(restart_agents(settings, runtime))
        finally:
            runtime.close()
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
