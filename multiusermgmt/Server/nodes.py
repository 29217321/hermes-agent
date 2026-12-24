"""Management-only node configuration, Podman inventory and empty environment cleanup."""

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

import agents_routes
import placement
from agent_runtime import AGENT_DATA_DIR, ContainerSpec, RuntimeUnavailable, container_data_dir
from config import LOCAL_HOST, SERVER_DIR, ConfigError, load_hosts_file
from hosts import NodeOptions, hosts_file_path

logger = logging.getLogger(__name__)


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
        for reason in ("节点不存在", "节点仍有关联用户数据", "节点仍有托管的安全运行环境",
                       "已有未启用的 hosts.json", "正在更新节点配置"):
            if reason in output:
                raise HTTPException(409, reason + "，请核对后重试")
        raise HTTPException(409, "节点配置失败，请核对清单及主机服务日志")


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


def environment_spec(settings, name, info):
    try:
        owner = str(uuid.UUID(info["owner"] or ""))
        record = str(uuid.UUID(info["record"] or ""))
    except ValueError:
        return None
    path = container_data_dir(settings.data_root(name), owner, record)
    if (info["owner"] != owner or info["record"] != record
            or info["name"] != f"hermes-{owner[:8]}-{record[:8]}"
            or [(m["Type"], m["Source"]) for m in info["mounts"] if m["Destination"] == AGENT_DATA_DIR]
            != [("bind", path)]):
        return None
    return ContainerSpec(record, owner, info["name"], settings.container_image(), name, path)


async def deletion_blocker(conn, spec, identifier):
    if not spec:
        return "环境标签、名称或数据挂载与平台配置不一致，禁止删除。"
    rows = await (await conn.execute(
        """SELECT id, user_id, host, container_name, container_id, data_dir FROM user_containers
           WHERE id=%s OR user_id=%s OR container_name=%s OR container_id=%s OR data_dir=%s""",
        (spec.container_id, spec.owner_id, spec.container_name, identifier, spec.data_dir))).fetchall()
    for row in rows:
        if (str(row["id"]) != spec.container_id or str(row["user_id"]) != spec.owner_id
                or row["host"] != spec.host or row["container_name"] != spec.container_name
                or row["container_id"] not in (None, identifier) or row["data_dir"] != spec.data_dir):
            return "环境与数据库部署记录不一致，禁止删除。"
    if await (await conn.execute("SELECT 1 FROM agents WHERE user_id=%s LIMIT 1", (spec.owner_id,))).fetchone():
        return "所属用户仍有智能体，禁止删除。"
    return None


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

    async def change(name: str, data: NodeOptions | None):
        async with publishing:
            if time.monotonic() < restarting_until:
                raise HTTPException(409, "正在重启服务，请稍后重试")
            saved = saved_hosts(state.settings)
            target = next((h for h in saved if h.name == name), None)
            if not target:
                raise HTTPException(404, "节点不存在")
            if data is None:
                if (name == LOCAL_HOST or not target.draining or saved != state.settings.hosts()
                        or not await loaded(saved)):
                    raise HTTPException(409, "请先暂停从节点的新用户分配并应用配置")
                address = urlsplit(target.podman_url).hostname
                if not address:
                    raise HTTPException(409, "从机缺少 IP 地址，请核对清单")
                await asyncio.to_thread(run_init, ["--remove-slave", address], None)
            else:
                if len(saved) > 1 and data.max_agents is None:
                    raise HTTPException(422, "多节点必须填写活跃安全运行环境上限")
                await asyncio.to_thread(run_init, ["--configure-node", name], data.model_dump_json())
            return await catalog()

    @router.put("/{name}")
    async def update(name: str, data: NodeOptions):
        return await change(name, data)

    @router.delete("/{name}")
    async def remove(name: str):
        return await change(name, None)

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

    async def inspect(name: str, identifier: str):
        if name not in active or len(identifier) != 64 or any(c not in "0123456789abcdef" for c in identifier):
            raise HTTPException(404, "无效的节点或 Podman ID")
        try:
            return await asyncio.to_thread(state.runtime.environment_details, name, identifier)
        except RuntimeUnavailable:
            raise HTTPException(404, "无法读取该安全运行环境，请刷新节点或检查连接") from None

    @router.get("/{name}/{identifier}")
    async def details(name: str, identifier: str):
        info = await inspect(name, identifier)
        spec = environment_spec(state.settings, name, info)
        async with state.pool.connection() as conn:
            blocked = await deletion_blocker(conn, spec, identifier)
            agents = await (await conn.execute(
                """SELECT a.name, a.status, a.created_at, coalesce(nullif(u.display_name, ''), u.email) AS owner_name,
                          greatest(c.updated_at, a.updated_at) AS activity
                   FROM user_containers c JOIN users u ON u.id=c.user_id
                   LEFT JOIN agents a ON a.user_id=c.user_id
                   WHERE c.host=%s AND c.id::text=%s AND c.user_id::text=%s AND (c.container_id=%s OR c.container_id IS NULL)
                   ORDER BY a.name""", (name, info["record"], info["owner"], identifier))).fetchall()
        return {**info, "agents": [a for a in agents if a["name"]], "registered": bool(agents),
                "can_delete": not blocked, "delete_blocked": blocked,
                "activity": max((a["activity"] for a in agents), default=None)}

    @router.delete("/{name}/{identifier}")
    async def delete_environment(name: str, identifier: str):
        async with publishing:
            if time.monotonic() < restarting_until or saved_hosts(state.settings) != state.settings.hosts():
                raise HTTPException(409, "请先应用节点配置并等待服务重启完成")
            spec = environment_spec(state.settings, name, await inspect(name, identifier))
            if not spec:
                raise HTTPException(409, "无法核对环境身份或挂载目录，禁止删除")
            async with agents_routes._user_guard(state.pool, uuid.UUID(spec.owner_id)) as conn:
                blocked = await deletion_blocker(conn, spec, identifier)
                if blocked:
                    raise HTTPException(409, blocked)
                try:
                    await asyncio.to_thread(state.runtime.remove_container, spec, expected_id=identifier)
                except RuntimeUnavailable:
                    logger.exception("Environment cleanup failed on %s: %s", name, identifier)
                    raise HTTPException(503, "清理未完成，数据库记录已保留，请检查节点并刷新后重试") from None
                await conn.execute("DELETE FROM user_containers WHERE id=%s AND user_id=%s AND host=%s",
                                   (spec.container_id, spec.owner_id, name))
            logger.info("Removed empty environment on %s: %s", name, identifier)
            return {"deleted": identifier}

    app.include_router(router)
