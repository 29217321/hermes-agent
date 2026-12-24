"""Agent host status for operators: ``python hosts.py`` (reads Server/.env like the server).

Shows every host from AGENT_HOSTS_FILE (or the single default host) with its active user containers (one
per web user; all of a user's agents are Hermes profiles in it), its limit (``max_agents``, counted in
containers), whether it is draining and whether its Podman answers.

``python hosts.py --list-agents [--user EMAIL]`` shows, for every web user's agent, its profile, container,
host and the host directory that holds the profile.

``python hosts.py --restart-agents`` restarts every user container with a running agent, e.g. after
``hermes update`` on the host when agents run the host's install (HERMES_INSTALL_DIR): each one then starts
on the new code.

``python hosts.py --probe-hosts`` checks every host again the way ``--add-host`` did (``init.sh --check``
runs it): rootless Podman, the agent image, the data root and the Hermes install, whose version on each
slave must match the one on host "local".

``python hosts.py --add-host NAME ssh://USER@ADDR[:PORT]/run/user/UID/podman/podman.sock`` registers a slave by IP:
it probes the host through its SSH tunnel exactly as the server will use it (rootless Podman, the agent
image, the data root, the Hermes install), then writes AGENT_HOSTS_FILE. The first time, the file is created
with this machine as host "local" (agents created before keep living there). Restart the service afterwards;
``init.sh --add-slave`` does all of it.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_runtime import PodmanRuntime, RuntimeUnavailable
from config import LOCAL_HOST, SERVER_DIR, ConfigError, HostConfig, Settings, load_hosts_file, load_settings, parse_env_file
from placement import ACTIVE_STATUSES
from policy import sync_hosts


RESERVED_BYTES = 2 * 1024**3  # left to the OS (and, on the master, PostgreSQL and the server)
DEFAULT_HOSTS_FILE = "hosts.json"


def parse_size(text: str) -> int:
    """Podman-style sizes: 512m, 2g, 1.5G, 1048576."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?)b?\s*", text.lower())
    if not match:
        raise ValueError(f"not a size: {text!r}")
    return int(float(match.group(1)) * 1024 ** " kmgt".index(match.group(2) or " "))


def suggest_max_agents(mem_total: int, agent_memory_limit: str) -> int:
    """How many agents fit when each may use its whole memory limit, keeping RESERVED_BYTES free."""
    return max(1, (mem_total - RESERVED_BYTES) // parse_size(agent_memory_limit))


def hosts_file_path(env_file: Path = SERVER_DIR / ".env") -> tuple[Path, bool]:
    """(path, already configured): AGENT_HOSTS_FILE from the environment or .env, else Server/hosts.json."""
    configured = os.environ.get("AGENT_HOSTS_FILE") or (parse_env_file(env_file).get("AGENT_HOSTS_FILE", "")
                                                        if env_file.is_file() else "")
    path = Path(configured or DEFAULT_HOSTS_FILE).expanduser()
    return (path if path.is_absolute() else SERVER_DIR / path), bool(configured)


def host_entry(host: HostConfig) -> dict:
    entry = {"name": host.name, "podman_url": host.podman_url, "max_agents": host.max_agents}
    for key in ("identity", "data_root"):
        if getattr(host, key):
            entry[key] = getattr(host, key)
    if host.draining:
        entry["draining"] = True
    return entry


class NodeOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_agents: int | None = Field(ge=1, le=1000000, strict=True)
    draining: bool = Field(strict=True)


def change_host(settings: Settings, identifier: str, options: NodeOptions | None) -> None:
    path, configured = hosts_file_path()
    if not configured and path.exists():
        raise ConfigError("已有未启用的 hosts.json，请先在 Server/.env 核对 AGENT_HOSTS_FILE")
    current = list(settings.hosts())
    if options is not None:
        host = next((h for h in current if h.name == identifier), None)
        if not host:
            raise ConfigError("节点不存在，请刷新")
        if len(current) > 1 and options.max_agents is None:
            raise ConfigError("多节点必须填写活跃安全运行环境上限")
        current[current.index(host)] = dataclasses.replace(host, **options.model_dump())
        write_hosts_file(path, {"hosts": [host_entry(h) for h in current]})
        return
    matches = [h for h in current if h.podman_url.startswith("ssh://") and urlsplit(h.podman_url).hostname == identifier]
    if len(matches) != 1:
        raise ConfigError("节点不存在或从机 IP 不唯一，请核对清单")
    host = matches[0]
    name = host.name
    if name == LOCAL_HOST or not host.draining:
        raise ConfigError("只能移除已暂停新用户分配的从节点")
    with closing(PodmanRuntime(settings)) as runtime:
        if runtime.list_managed_containers(name):
            raise ConfigError("节点仍有托管的安全运行环境，不能移除")
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('agent-placement', 0))")
        if conn.execute("SELECT 1 FROM user_containers WHERE host=%s LIMIT 1", (name,)).fetchone():
            raise ConfigError("节点仍有关联用户数据，不能移除")
        write_hosts_file(path, {"hosts": [host_entry(h) for h in current if h.name != name]})


def write_hosts_file(path: Path, document: dict, *, dry_run: bool = False) -> None:
    """Validated like the server reads it, then replaced atomically (``dry_run``: validate only)."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hosts-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        load_hosts_file(Path(tmp))
        if not dry_run:
            os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def probe_host(settings: Settings, host: HostConfig) -> dict:
    runtime = PodmanRuntime(dataclasses.replace(settings, agent_hosts=(host,)))
    try:
        return runtime.probe(host.name)
    finally:
        runtime.close()


def add_host(settings: Settings, name: str, url: str, *, max_agents: int | None, data_root: str | None,
             identity: str | None, local_max_agents: int | None) -> int:
    path, configured = hosts_file_path()
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        defaults = conn.execute("SELECT policy FROM platform_defaults").fetchone()
    memory_limit = f"{defaults['policy']['memory_mb']}m" if defaults else "2048m"
    if path.is_file() and not configured:
        raise ConfigError("已有未启用的 hosts.json，请先核对 AGENT_HOSTS_FILE")
    hosts = list(load_hosts_file(path)) if path.is_file() else []
    if not hosts or (len(hosts) == 1 and hosts[0].max_agents is None and hosts[0].name == LOCAL_HOST):
        local_host = settings.hosts()[0]
        print(f"正在检查本机（{LOCAL_HOST}，{settings.podman_url}）…")
        facts = probe_host(settings, local_host)
        local_max = local_max_agents or suggest_max_agents(facts["mem_total"], memory_limit)
        hosts = [dataclasses.replace(local_host, max_agents=local_max)]
        print(f"  ✓ Podman {facts['podman']}，{facts['cpus']} 个 CPU，{facts['mem_total'] / 1024**3:.1f} GiB"
              f"，智能体上限 {local_max}")
    address = urlsplit(url).hostname
    matches = [h for h in hosts if h.podman_url.startswith("ssh://") and urlsplit(h.podman_url).hostname == address]
    if len(matches) > 1 or (matches and matches[0].name == LOCAL_HOST):
        raise ConfigError("从机 IP 不唯一或与主节点冲突，请核对节点清单")
    existing = matches[0] if matches else None
    if any(h.name == name and h != existing for h in hosts):
        raise ConfigError(f"节点标识 {name!r} 已被其他主机使用，请核对从机 IP 和主机名")
    if existing:
        # user_containers.host references this identifier, even after a machine rename.
        name = existing.name
        if max_agents is None:
            max_agents = existing.max_agents
        if data_root is None:
            data_root = existing.data_root
        if identity is None:
            identity = existing.identity
        print(f"已登记 IP {address}：更新节点 {name}，保留原标识和暂停分配状态。")
    identity = str(Path(identity).expanduser()) if identity else None
    new = HostConfig(name, url, max_agents=max_agents if max_agents is not None else 1, identity=identity,
                     data_root=data_root, draining=existing.draining if existing else False)
    index = hosts.index(existing) if existing else len(hosts)
    hosts[index:index + 1] = [new]
    # Name, URL form, data root, key file and clashes are checked before touching the network.
    write_hosts_file(path, {"hosts": [host_entry(h) for h in hosts]}, dry_run=True)
    print(f"正在通过 {url} 检查从机 {name}…")
    facts = probe_host(settings, new)
    if settings.hermes_install:
        master = next((h for h in settings.hosts() if h.name == LOCAL_HOST), None)
        if not master:
            raise ConfigError("缺少 local 主节点")
        expected = probe_host(settings, master)["hermes"]
        if not expected or facts["hermes"] != expected:
            raise ConfigError("主从节点的 Hermes 版本不一致或无法确认版本")
    if max_agents is None:
        new = dataclasses.replace(new, max_agents=suggest_max_agents(facts["mem_total"], memory_limit))
        hosts[index] = new
    print(f"  ✓ Podman {facts['podman']}（非特权模式，cgroup 管理器：{facts['cgroup_manager']}），"
          f"{facts['cpus']} 个 CPU，{facts['mem_total'] / 1024**3:.1f} GiB，智能体上限 {new.max_agents}")
    print(f"  ✓ 镜像 {facts['image']} 已存在，数据目录 {facts['data_root']} 可写")
    if facts["hermes"]:
        print(f"  {name} 的 Hermes 版本：{facts['hermes']}")
    target = dataclasses.replace(settings, agent_hosts=(new,))
    with closing(PodmanRuntime(target)) as runtime:
        if sync_hosts(target, runtime):
            raise RuntimeUnavailable(f"{name} 全局受管配置发布失败")
    print(f"  ✓ 已将全局受管配置发布到 {name}:{target.data_root(name)}/managed")
    write_hosts_file(path, {"hosts": [host_entry(h) for h in hosts]})
    print(f"已{'更新' if existing else '新增'}从机 {name}，写入 {path}（共 {len(hosts)} 台主机）")
    if not configured:
        print(f"所需配置：Server/.env 中的 AGENT_HOSTS_FILE={path.name}")
    print("主机配置在用户端和管理端下次启动时生效。")
    return 0


def probe_hosts(settings: Settings) -> int:
    """Probes every host again as --add-host did; each slave's Hermes must match the one on host "local"."""
    results: dict[str, dict | str] = {}
    for host in settings.hosts():
        try:
            results[host.name] = probe_host(settings, host)
        except RuntimeUnavailable as exc:
            results[host.name] = str(exc)
    reference = results.get(LOCAL_HOST)
    expected = reference.get("hermes") if isinstance(reference, dict) else None
    failed = 0
    for name, facts in results.items():
        if isinstance(facts, str):
            problem = facts
        elif name != LOCAL_HOST and expected and facts.get("hermes") != expected:
            problem = f"{facts.get('hermes') or '未检测到 Hermes 版本'} 与主机 {LOCAL_HOST} 的版本（{expected}）不一致"
        else:
            problem = ""
        failed += bool(problem)
        detail = problem or f"Podman {facts['podman']}，镜像已存在，数据目录可写" + (
            f", {facts['hermes']}" if facts.get("hermes") else "")
        print(f"{'FAILED' if problem else 'ok'} {name}: {detail}")
    return 1 if failed else 0


def restart_agents(settings, runtime) -> int:
    """Restarts every user container that has a running agent (all of a user's agents live in one)."""
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        containers = conn.execute(
            """SELECT c.host, c.container_name FROM user_containers c
                WHERE EXISTS (SELECT 1 FROM agents a WHERE a.user_id = c.user_id AND a.status = 'running')
                ORDER BY c.host, c.container_name""").fetchall()
    failed = 0
    for container in containers:
        try:
            runtime.restart(container["host"], container["container_name"])
            print(f"restarted {container['container_name']} on {container['host']}")
        except RuntimeUnavailable as exc:
            failed += 1
            print(f"FAILED   {container['container_name']} on {container['host']}: {exc}")
    print(f"{len(containers) - failed} restarted, {failed} failed")
    return 1 if failed else 0


def list_agents(settings, email: str | None) -> int:
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        rows = conn.execute(
            """SELECT coalesce(u.email, u.display_name) AS owner, u.id AS user_id, a.id, a.name, a.status,
                      a.profile, c.host, c.container_name, c.data_dir
                 FROM agents a JOIN users u ON u.id = a.user_id LEFT JOIN user_containers c ON c.user_id = a.user_id
                WHERE %s::text IS NULL OR u.email = lower(%s::text)
                ORDER BY owner, a.created_at""", (email, email)).fetchall()
    for row in rows:
        data = f"{row['data_dir']}/profiles/{row['profile']}" if row["data_dir"] else "-"
        print(f"{row['owner']}  (user {row['user_id']})\n"
              f"  agent     {row['name']}  [{row['status']}]  {row['id']}\n"
              f"  profile   {row['profile']} in container {row['container_name'] or '-'} on host {row['host'] or '-'}\n"
              f"  data      {data}\n")
    print(f"{len(rows)} agent(s)")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--restart-agents", action="store_true",
                        help="restart every running agent container (after `hermes update` on the host)")
    parser.add_argument("--probe-hosts", action="store_true",
                        help="check every host again as --add-host does, including its Hermes version")
    parser.add_argument("--list-agents", action="store_true",
                        help="show each web user's agents with their container, host and data directory")
    parser.add_argument("--user", metavar="EMAIL", help="with --list-agents: only this user's agents")
    parser.add_argument("--add-host", nargs=2, metavar=("NAME", "SSH_URL"),
                        help="probe a slave host and add it to AGENT_HOSTS_FILE")
    parser.add_argument("--configure-host", metavar="NAME", help="read node settings as JSON on stdin")
    parser.add_argument("--remove-host", metavar="IP", help="remove an empty draining slave by IP address")
    parser.add_argument("--max-agents", type=int, help="with --add-host (default: from the host's memory)")
    parser.add_argument("--data-root", help="with --add-host: the data root's absolute path on that host")
    parser.add_argument("--identity", help="with --add-host: SSH private key (default: ~/.ssh defaults)")
    parser.add_argument("--local-max-agents", type=int,
                        help="with --add-host, when the hosts file is created: limit for this machine")
    options = parser.parse_args()
    settings = load_settings()
    if options.configure_host or options.remove_host:
        try:
            update = NodeOptions.model_validate_json(sys.stdin.read()) if options.configure_host else None
            change_host(settings, options.configure_host or options.remove_host, update)
            return
        except ValidationError:
            raise SystemExit("节点配置参数不正确") from None
        except (ConfigError, RuntimeUnavailable, ValueError) as exc:
            raise SystemExit(f"未更新节点：{exc}") from None
    if options.add_host:
        try:
            raise SystemExit(add_host(settings, *options.add_host, max_agents=options.max_agents,
                                      data_root=options.data_root, identity=options.identity,
                                      local_max_agents=options.local_max_agents))
        except (ConfigError, RuntimeUnavailable, ValueError) as exc:
            raise SystemExit(f"从机配置未保存：{exc}") from None
    if options.list_agents:
        raise SystemExit(list_agents(settings, options.user))
    if options.probe_hosts:
        raise SystemExit(probe_hosts(settings))
    if options.restart_agents:
        runtime = PodmanRuntime(settings)
        try:
            raise SystemExit(restart_agents(settings, runtime))
        finally:
            runtime.close()
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        rows = conn.execute(
            """SELECT c.host, count(*) AS n FROM user_containers c
                WHERE EXISTS (SELECT 1 FROM agents a WHERE a.user_id = c.user_id AND a.status = ANY(%s))
                GROUP BY c.host""", (list(ACTIVE_STATUSES),)).fetchall()
    active = {row["host"]: row["n"] for row in rows}
    runtime = PodmanRuntime(settings)
    print("主机               用户数   上限    状态      Podman")
    try:
        for host in settings.hosts():
            try:
                runtime.ping(host.name)
                reach = "正常"
            except RuntimeUnavailable as exc:
                reach = f"不可达：{exc}"
            limit = "-" if host.max_agents is None else str(host.max_agents)
            state = "排空中" if host.draining else "运行中"
            print(f"{host.name:<16} {active.pop(host.name, 0):>8} {limit:>6}  {state:<9} {reach}")
    finally:
        runtime.close()
    for name, count in sorted(active.items()):
        print(f"{name:<16} {count:>8} {'?':>6}  未知      AGENT_HOSTS_FILE 中缺少此主机，无法访问其智能体")


if __name__ == "__main__":
    main()
