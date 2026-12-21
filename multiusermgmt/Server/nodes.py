"""Management-only node configuration and read-only Podman inventory."""

import asyncio
import logging
import os
import signal
import socket
import subprocess
import time
import uuid
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

import placement
from agent_runtime import RuntimeUnavailable
from config import LOCAL_HOST, SERVER_DIR, ConfigError, load_hosts_file
from hosts import NodeOptions, hosts_file_path

logger = logging.getLogger(__name__)


class Slave(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")
    address: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}$")
    user: str = Field(pattern=r"^[a-z_][a-z0-9_-]{0,31}$")
    port: int = Field(ge=1, le=65535)
    uid: int = Field(ge=1, le=4294967294)
    max_agents: int = Field(ge=1, le=1000000)
    data_root: str | None = Field(default=None, pattern=r"^/[a-zA-Z0-9_./-]+$", max_length=512)

    def arguments(self):
        if self.data_root and any(part in ("", ".", "..") for part in self.data_root.split("/")[1:]):
            raise HTTPException(422, "请使用从机已配置的绝对数据路径，不要以 / 结尾")
        port = f":{self.port}" if self.port != 22 else ""
        url = f"ssh://{self.user}@{self.address.lower()}{port}/run/user/{self.uid}/podman/podman.sock"
        args = ["--add-slave", self.name, url, "--max-agents", str(self.max_agents)]
        return args + (["--data-root", self.data_root] if self.data_root else [])


def run_init(args, data):
    try:
        with subprocess.Popen(["/bin/bash", str(SERVER_DIR.parent / "init.sh"), *args, "--defer-restart"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              start_new_session=True, encoding="utf-8", errors="replace") as proc:
            try:
                output, _ = proc.communicate(data or "", timeout=120)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                raise HTTPException(504, "节点操作超时，请刷新清单并检查 SSH 和 Podman") from None
    except OSError:
        logger.exception("Cannot execute node installer")
        raise HTTPException(503, "无法执行 init.sh，请检查主机安装") from None
    if proc.returncode:
        logger.warning("Node installer %s failed: %s", args[0], proc.returncode)
        for reason in ("尚未信任该从机", "节点仍有关联用户数据", "节点仍有托管的安全运行环境",
                       "主从节点的 Hermes 版本不一致", "已有未启用的 hosts.json", "正在更新节点配置"):
            if reason in output:
                raise HTTPException(409, reason + "，请核对后重试")
        raise HTTPException(409, "节点操作失败，请核对清单、SSH 信任、从机配置及主机服务日志")


def schedule_restart():
    try:
        subprocess.run(["systemd-run", "--user", "--collect", "--on-active=2s", "--timer-property=AccuracySec=1s",
                        "systemctl", "--user", "restart", "hermes-mum.service", "management-console.service"],
                       check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        logger.exception("Failed to schedule node activation")
        raise HTTPException(503, "无法安排重启，请检查用户级 systemd") from None


def master_identity() -> tuple[str, str | None]:
    hostname = socket.gethostname()
    try:
        addresses = subprocess.check_output(["hostname", "-I"], text=True, timeout=3).split()
    except (OSError, subprocess.SubprocessError):
        logger.warning("Cannot read host IP addresses", exc_info=True)
        return hostname, None
    return hostname, "、".join(addresses) or None


def describe(host, master):
    name, address = master if host.name == LOCAL_HOST else (host.name, urlsplit(host.podman_url).hostname)
    return dict(name=host.name, display_name=name, address=address,
                max_agents=host.max_agents, draining=host.draining)


def saved_hosts(settings):
    path, configured = hosts_file_path()
    try:
        return load_hosts_file(path) if configured else settings.hosts()
    except (ConfigError, OSError):
        raise HTTPException(409, "无法读取节点清单，请检查 AGENT_HOSTS_FILE") from None


def register(app, admin, publishing):
    router = APIRouter(prefix="/api/nodes", dependencies=[Depends(admin)])
    state = app.state
    active = {h.name: h for h in state.settings.hosts()}
    instance = uuid.uuid4().hex
    restarting_until = 0.0

    async def loaded(hosts):
        async with state.pool.connection() as conn:
            rows = await (await conn.execute(
                """SELECT DISTINCT application_name FROM pg_stat_activity
                   WHERE datname=current_database() AND usename=current_user
                   AND application_name LIKE 'mum-worker-%%'""")).fetchall()
        return {r["application_name"] for r in rows} == {placement.worker_tag(hosts)}

    @router.get("")
    async def catalog():
        saved = saved_hosts(state.settings)
        worker = await loaded(saved)
        master = await asyncio.to_thread(master_identity)
        return {"saved": [describe(h, master) for h in saved], "active": [describe(h, master) for h in active.values()],
                "pending": saved != state.settings.hosts() or not worker, "instance": instance,
                "quota": state.settings.agent_project_quota_gib}

    async def change(name, args, options=None):
        async with publishing:
            if time.monotonic() < restarting_until:
                raise HTTPException(409, "正在重启服务，请稍后重试")
            saved = saved_hosts(state.settings)
            target = next((h for h in saved if h.name == name), None)
            if args[0] == "--add-slave":
                if target or name in active or name == LOCAL_HOST or any(h.podman_url == args[2] for h in saved):
                    raise HTTPException(409, "节点名称或连接地址已登记，请核对已保存和已加载的清单")
            elif not target:
                raise HTTPException(404, "节点不存在")
            elif args[0] == "--remove-slave":
                if (name == LOCAL_HOST or not target.draining or target != active.get(name)
                        or not await loaded(state.settings.hosts())):
                    raise HTTPException(409, "请先暂停从节点的新用户分配并应用配置")
            elif len(saved) > 1 and options.max_agents is None:
                raise HTTPException(422, "多节点必须填写活跃安全运行环境上限")
            await asyncio.to_thread(run_init, args, options.model_dump_json() if options else None)
            return await catalog()

    @router.post("")
    async def add(data: Slave):
        return await change(data.name, data.arguments())

    @router.put("/{name}")
    async def update(name: str, data: NodeOptions):
        return await change(name, ["--configure-node", name], data)

    @router.delete("/{name}")
    async def remove(name: str):
        return await change(name, ["--remove-slave", name])

    @router.post("/apply")
    async def apply():
        nonlocal restarting_until
        async with publishing:
            if time.monotonic() < restarting_until or not (await catalog())["pending"]:
                raise HTTPException(409, "没有待应用的更改或服务正在重启")
            await asyncio.to_thread(schedule_restart)
            restarting_until = time.monotonic() + 45
            return {"instance": instance}

    @router.get("/{name}")
    async def inventory(name: str):
        if name not in active:
            raise HTTPException(404, "节点尚未加载")
        try:
            stats = await asyncio.to_thread(state.runtime.node_stats, name)
            items = await asyncio.to_thread(state.runtime.list_managed_containers, name)
        except RuntimeUnavailable:
            raise HTTPException(503, "无法读取此节点，请检查 SSH 和 Podman 服务") from None
        async with state.pool.connection() as conn:
            counts = await placement.active_containers_per_host(conn)
        master = await asyncio.to_thread(master_identity) if name == LOCAL_HOST else None
        return {**describe(active[name], master), **stats, "count": counts.get(name, 0),
                "root": state.settings.data_root(name),
                "items": [{"id": item.id, "name": item.name, "state": item.state} for item in items]}

    @router.get("/{name}/{identifier}")
    async def details(name: str, identifier: str):
        if name not in active or len(identifier) != 64 or any(c not in "0123456789abcdef" for c in identifier):
            raise HTTPException(404, "无效的节点或 Podman ID")
        try:
            info = await asyncio.to_thread(state.runtime.environment_details, name, identifier)
        except RuntimeUnavailable:
            raise HTTPException(404, "无法读取该安全运行环境，请刷新节点或检查连接") from None
        async with state.pool.connection() as conn:
            agents = await (await conn.execute(
                """SELECT a.name, a.status, a.created_at, coalesce(nullif(u.display_name, ''), u.email) AS owner_name,
                          greatest(c.updated_at, a.updated_at) AS activity
                   FROM user_containers c JOIN users u ON u.id=c.user_id
                   LEFT JOIN agents a ON a.user_id=c.user_id
                   WHERE c.host=%s AND c.id::text=%s AND c.user_id::text=%s AND c.container_id=%s
                   ORDER BY a.name""", (name, info["record"], info["owner"], identifier))).fetchall()
        return {**info, "agents": [a for a in agents if a["name"]],
                "activity": max((a["activity"] for a in agents), default=None)}

    app.include_router(router)
