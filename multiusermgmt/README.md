# Tang Gou（唐狗）智能体平台（multiusermgmt）

基于 Hermes Agent 的多用户智能体平台。

用户用邮箱注册，或用微信、QQ 登录。每个用户可以创建多个自己的 Hermes Agent：系统为每个用户启动**一个**常驻的 Podman 容器，用户的每个 Agent 是这个容器里 Hermes 的一个 profile（各自独立的模型、配置、身份设定、记忆、技能和会话）。用户在浏览器里的交互窗口与 Agent 对话，并查看账户余额和账单。

```text
浏览器 / 手机 PWA (Client/)
  │  同源 HTTPS：页面、/api、SSO 回调
  ▼
FastAPI + uvicorn (Server/server.py)，内置 HTTPS 与 Let's Encrypt 自动证书 (Server/tls.py)
  ├─ 注册与登录：邮箱验证码、微信、QQ ──→ 腾讯开放平台接口（仅在登录回调中调用）
  ├─ Agent 管理与对话 ──→ 本机 Podman socket，或经 SSH 隧道连到其他主机的 Podman socket（podman-py）
  │                         └─ 每个用户一个容器：hermes gateway run（多 profile 模式）+ 宿主机目录
  │                            <AGENT_DATA_ROOT>/users/<用户>/containers/<容器>/hermes-home → /opt/data
  │                            每个 Agent 一个 profile：/opt/data/profiles/agent-<Agent ID 前 12 位>
  │                            用户的第一个 Agent 决定容器放到负载最低的可用主机上，之后一直留在该主机
  └─ 用户、会话、Agent、消息、余额与账单 ──→ PostgreSQL
```

## 目录

| 路径 | 内容 |
|---|---|
| `init.sh` | 在 Ubuntu 24.04 上准备和检查运行环境，并安装、启动服务（以服务用户运行，可重复执行） |
| `Server/server.py` | 应用入口：组装 API 路由、静态页面、安全响应头，启动 uvicorn |
| `Server/tls.py` | 内置 HTTPS：自动申请和续期 Let's Encrypt 证书（或加载自备证书），80 端口重定向与 ACME 验证 |
| `Server/auth_routes.py` | 邮箱注册、验证码确认、密码登录、刷新登录状态、退出 |
| `Server/sso.py` | 微信（网站扫码和公众号网页授权）与 QQ 互联的 OAuth 2.0 授权码流程，用于登录和账号绑定 |
| `Server/agents_routes.py` | 创建智能体、列出当前用户的容器、运行设置、旧版单条执行接口 |
| `Server/terminal_sessions.py`、`console_routes.py` | 交互窗口：服务端为每个智能体保持一个伪终端（PTY），运行 Hermes 的命令行对话；浏览器用 xterm.js 经 WebSocket 附着；输出缓存、输入检查 |
| `Client/vendor/xterm/` | xterm.js 6.0.0 与 addon-fit 0.11.0（MIT 许可，原样随附） |
| `Server/agent_runtime.py` | Podman 操作：拉取镜像、创建 Agent 的数据目录和容器、暂停、恢复、删除、按标签查询、流式 `exec`；到远程主机的 SSH 隧道 |
| `Server/host_install.py` | 宿主机安装模式：把服务用户已安装的 Hermes 只读挂载进容器运行（基础镜像由 `init.sh` 在本机构建） |
| `Server/placement.py`、`hosts.py` | 多主机：为新 Agent 选择主机、定时检查各主机是否可达；`python hosts.py` 查看各主机状态 |
| `Server/account_routes.py`、`billing.py` | 账户信息、登录方式的绑定与解绑、余额、账单流水（余额变动与账单记录在同一事务中写入） |
| `Server/policy.py`、`policy_setup.py`、`relay.py`、`secretbox.py` | 平台策略、首次引导、模型请求转发和凭据加密 |
| `Server/agent_settings.py` | 每个 Agent 可调整的 Hermes 运行参数（白名单、类型校验）和身份设定 SOUL.md，以及交给容器的方式 |
| `Server/connectors.py`、`connector_routes.py` | 连接器（本地电脑、百度网盘、QQ邮箱）：表单定义、校验、加密保存，写入智能体的 profile；交互窗口偏好 |
| `Client/js/views/agent-config.js` | “配置智能体”对话框：模型配置、连接器、分类设置及控制台窗口 |
| `Server/sql/` | 建库脚本 `00_create_database.sql`，表结构 `01_schema.sql`（可重复执行；没有升级脚本：表结构变化后清空数据库重建） |
| `Server/tests/` | 后端测试：使用真实 PostgreSQL，Podman、SMTP、微信和 QQ 接口用替身代替 |
| `Client/` | 无需构建的 HTML5 + JavaScript 模块、样式、PWA 清单、Service Worker 和图标 |

## 部署到 Ubuntu

**支持 Ubuntu 24.04 LTS 及更新版本。** 24.04 自带 Python 3.12、PostgreSQL 16 和 Podman 4.9.3，满足全部依赖。Ubuntu 22.04 自带的 Python 3.10 和 Podman 3.4 版本过低，不受支持。

以下示例用专门的系统用户 `hermesmgmt` 运行服务，并使用**无 root 权限的 Podman**，用户在 Agent 中执行的命令不会以宿主机 root 身份运行。示例假设项目位于 `/home/hermesmgmt/multiusermgmt`。

### 快速开始：`init.sh`

以将要运行服务的普通用户（例如 `zhengc`）登录（直接 SSH 登录，不要经 `su` 切换），然后：

```bash
git clone -b multiusermgmt https://github.com/29217321/hermes-agent.git ~/hermes-mum
cd ~/hermes-mum/multiusermgmt
./init.sh --check     # 检查环境，不执行安装或修复
./init.sh             # 安装和配置缺少的部分，然后再检查一遍
```

`./init.sh` 等同于 `./init.sh --role master`，`./init.sh --slave` 等同于 `./init.sh --role slave`。仅初始化、检查和两种配额命令接受角色选项，主机维护命令单独运行。两种角色初始化时，若默认目录 `~/.hermes/hermes-agent` 不存在，脚本以当前用户执行 `curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash`，再检查源码和依赖环境。已有目录或自定义路径只检查，不覆盖。`--check` 和配额命令不会安装 Hermes。

`init.sh` 每次只执行一个命令。`./init.sh --help` 按 `--role master`、`--role slave`、`--hidden` 分组列出全部参数。`./init.sh --hidden` 或 `./init.sh --help hidden` 单独说明 ManagementConsole 在 Master 上使用的内部参数。`--hidden` 不是部署角色；查看帮助不会修改系统。

| 命令 | 在哪台主机运行 | 作用 | 修改什么 |
|---|---|---|---|
| `./init.sh --restart-service NAME` | Master | 先检查受管服务的虚拟环境和依赖，通过后只重启并验证指定的 `Multiusermgmt`、`ManagementConsole` 或 `BackendService`（已停止则启动） | 不安装依赖、不改写配置或重启其他服务。检查失败时请运行 `./init.sh` 修复。前置服务使用 sudo。省略名称或名称无效返回 2 |
| `./init.sh` | Master | 安装和配置 Master 缺少的部分并检查全部项目（包括询问 HTTPS 证书位置，见第 5 节）；写入 `Server/.env` 后依次启动（或重启）Web 服务，并在结尾打印服务监听的地址和端口 | apt 软件包、subuid/subgid、linger、cgroup 委派、`podman.socket`、基础镜像（缺少时构建）、PostgreSQL 角色/库/表、`Server/.venv`、`Server/.env`、Agent 数据目录、端口 sysctl 与 ufw、证书的读取权限（ACL）与 certbot 续期 hook（`/etc/letsencrypt/renewal-hooks/deploy/50-hermes-mum-tls.sh`）、没有任何续期任务时的 `/etc/cron.d/hermes-mum-certbot-renew`、`hermes-mum.service`、`management-console.service`、`backend-service.service`（前置部署）、`~/.ssh/hermes_nodes` |
| `./init.sh --slave [--master-ip IPv4] [--data-root DIR]` | 每台 Slave | 准备无 root Podman、基础镜像、数据目录和 SSH，自动在 Master 上执行 `--add-slave` | 从机 `Server/.env`、apt 软件包、subuid/subgid、linger、cgroup 委派、`podman.socket`、基础镜像、数据目录、sshd、ufw、`~/.ssh/authorized_keys`；主机服务用户的 `known_hosts`、节点清单及运行中的服务 |
| `./init.sh --add-slave IP [--slave-uid UID] [--ssh-port PORT] [--slave-hostname HOSTNAME] [--slave-data-root DIR] [--max-agents N]` | Master | 由从机初始化自动调用，核对指纹并经 SSH 隧道检查 Slave | `~/.ssh/known_hosts`、`Server/hosts.json`、`.env` 的 `AGENT_HOSTS_FILE`，重启服务 |
| `./init.sh --remove-slave IP` | Master | 按 IPv4 删除已暂停分配且无关联用户和托管环境的从节点 | 只改清单，不删除从机文件。命令行重启运行中的服务，控制台操作需另点应用 |
| `./init.sh --set-hermes-dir DIR` | Master 或 Slave，各自在本机执行 | 检查并记录本机 Hermes 安装目录。Master 为新环境指定路径，Slave 初始化时使用本机配置检查安装，各机路径和版本须一致 | 本机 `.env` 的 `HERMES_INSTALL_DIR`；Master 路径变更时重启运行中的用户端和管理端，不修改其他机器 |
| `./init.sh --build-base-image` | Master 或 Slave | 即使镜像已存在也重新构建，然后运行测试容器 | 当前用户的 Podman 镜像；缺少时安装 debootstrap |
| `./init.sh --enable-loop-quota 50 5 [--role slave]` | 每台主机 | 为全新部署创建 50 GiB ext4 镜像，每用户 5 GiB | 确认后预分配、挂载并更新 fstab，安装隔离服务、更新 `.env` |
| `./init.sh --enable-quota 5 [--data-root DIR] [--slave]` | 每台主机 | 使用本机已有受保护的 ext4 挂载 | 检查项目配额、安装隔离服务、更新 `.env` |
| `./init.sh --check` | Master（默认 `--role master`） | 检查本机及已登记的 Slave，包括 Hermes 版本 | 不应用修复；可能请求 sudo、运行临时测试容器、连接数据库、SMTP 和 Slave |
| `./init.sh --check --slave [--data-root DIR]` | Slave | 检查 Master 地址、Podman、本机数据目录和 SSH。Hermes 版本由 Master 检查 | 不应用修复；可能请求 sudo、运行临时测试容器 |

`--slave` 等同于 `--role slave`。从机初始化、两种配额命令和 `--check` 每次都要输入 Master IPv4 地址，或传入 `--master-ip 10.79.17.47`。初始化和配额命令在配置隔离前写入 `Server/.env` 的 `PUBLIC_BASE_URL=https://10.79.17.47/AgentService`（使用实际输入的地址）。`--check` 仅核对，缺失或不一致时报错。配额命令和检查均不登录 Master。

`--check` 汇总及退出码：检查通过（0）、待配置（3）、检查失败（1，优先于待配置）。首次安装前没有 `Server/.env` 时读取示例配置检查存储，跳过依赖实际配置的校验。参数错误返回 2，不进入安装流程。命令和选项不可重复，`--master-key` 与 `--master-key-file` 二选一，`--max-agents` 必须是正整数。

主机的 `./init.sh` 和 `./init.sh --check` 使用同一顺序。检查模式只报告配置与当前服务状态，不写文件、不启动或重启业务服务。安装器提示使用简体中文，系统工具的原始诊断保留原文。

1. **公共依赖与数据库**：检查操作系统、APT 软件包、systemd、Podman、PostgreSQL、两个 Python 虚拟环境和数据库表结构。
2. **Multiusermgmt 用户端**：完成 Hermes、镜像、存储、证书、邮件、网络设置。将完整配置写入同目录的临时文件，用实际服务配置解析器验证，再原子替换 `Server/.env`（600）。保存加密密钥后再连续完成模型、默认模型、运行策略、从机和用户端 systemd 配置。
3. **ManagementConsole 管理端**：检查 8443 端口、初始化或检查 Admin 账号、配置管理端 systemd 单元。
4. **BackendService 前置服务**：检查已有系统级服务或创建新单元，配置凭据和代理上游。直连部署可跳过。
5. **启动与验证**：安装模式在所有配置阶段通过后，按用户端、管理端、前置服务顺序启用并重启，验证健康接口和代理路由。检查模式在各服务阶段验证当前运行状态，最后汇总。

首次写入或更新 systemd 配置时会提示确认目标文件；拒绝写入将停止安装。后续步骤失败不会撤销已验证并保存的 `Server/.env`，再次运行时可沿用已有密钥和数据库连接。

各项检查说明：

| 步骤 | 内容 |
|---|---|
| 系统 | Ubuntu 24.04 及以上、systemd 为 1 号进程且版本 ≥ 249、cgroup v2 |
| Multiusermgmt 和 ManagementConsole 依赖 | 两个服务共用 `Server/.venv` 和 `Server/requirements.txt`，管理端不另建虚拟环境。Master 初始化时检查 Python、pip、清单版本、依赖冲突和 `server:create_management_app` 入口；缺少 pip 时先尝试在原环境内修复。`./init.sh --check` 只检查，不安装。 |
| BackendService 依赖 | 使用独立的 `~/BackendService/.venv`，按 `~/BackendService/requirements-tanggou.txt` 安装和验证网站、上传和 HTTP/WebSocket 代理依赖。需要前置服务自带的 AI、行情和数据分析功能时，另行运行 `~/BackendService/.venv/bin/python -m pip install -r ~/BackendService/requirements.txt` 并重启 BackendService。缺少这些可选模块不影响唐狗代理。Slave 初始化不安装上述 Web 服务。 |
| 软件包 | 缺少时用 apt 安装：podman、uidmap、slirp4netns、passt、catatonit、dbus-user-session、python3、curl，Master 另装 postgresql、python3-venv、python3-pip、git、openssh-client、acl、openssl（Slave 另装 openssh-server）；并检查 Python ≥ 3.11、Podman ≥ 4.4、PostgreSQL ≥ 13。本服务只用到 PostgreSQL 核心功能（`gen_random_uuid`、advisory lock），不需要 `postgresql-contrib` |
| Agent 基础镜像 | 在本机构建 `localhost/hermes-agent-base:24.04`（见第 3a 节），不从任何镜像仓库拉取，并写入 `AGENT_BASE_IMAGE` |
| 无 root 用户 | subuid/subgid（不足时分配 65536 个）、linger、用户级 systemd 可用、cgroup 控制器委派（以当前生效的控制器为准，见第 3 节） |
| Podman | 无 root 模式、cgroup 管理器为 systemd、启用 `podman.socket` 和 `podman-restart.service`、API socket 响应 `/_ping`；用与 Agent 相同的选项（keep-id、资源限制）运行一个测试容器。版本、`info`、镜像存在性和测试容器探测各限时 10 秒，超时后最多再等 2 秒强制结束探测，报告失败并退出（码 1）。`/_ping` 正常不代表容器操作正常；可用 `timeout -k 2s 10s podman --log-level=debug info` 排查。 |
| Hermes | 使用宿主机安装模式：`Server/.env` 中的 `HERMES_INSTALL_DIR`，未设置时为 `~/.hermes/hermes-agent`（用 `./init.sh --set-hermes-dir DIR` 改为其他位置），并检查其依赖环境（`installs/<key>/facts.json`）。`init.sh` 不再配置镜像模式 |
| 权限 | 开头报告当前用户能否使用 sudo，以及哪些步骤需要 root（apt、subuid/subgid、linger、cgroup 委派、端口 sysctl、ufw、PostgreSQL 角色与库）。不能使用 sudo 时照常检查，结尾列出管理员需要执行的步骤 |
| Agent 数据目录 | 默认 `AGENT_DATA_ROOT=/srv/tanggou-agents/data`（权限 700）。未挂载时不在系统盘创建该目录；首次 `--check` 提示独立存储配置命令 |
| HTTPS 证书 | 优先使用 `.env` 指定的路径，否则识别 BackendService 的证书和私钥，最后使用 Let's Encrypt 默认路径。支持 PEM 编码的 `.crt`、`.pem`（输入 `off` 关闭 HTTPS）。检查有效期和密钥匹配，配置读取权限；仅对 Certbot 证书配置续期。默认访问地址使用证书中的域名或 IP，详见第 5 节 |
| 注册邮件（SMTP） | 询问发送注册验证码的邮箱：服务器（默认 `smtpdm.aliyun.com`）、端口（默认 465，SSL；587 为 STARTTLS）、用户（默认 `root@cloudtools.ltd`）、密码（以 `*` 显示，回车保留已保存的密码）和发件人（默认与用户相同），并实际登录一次验证（输入 `off` 则不发邮件，验证码只写入服务日志）。`SMTP_STARTTLS`、`VERIFICATION_CODE_TTL_MINUTES`、`VERIFICATION_RESEND_SECONDS` 使用默认值 `true`、`15`、`60` 直接写入 `.env`。密码只保存在 `Server/.env`（权限 600） |
| 端口与防火墙 | Master 默认只允许 SSH（通常 22/tcp）、80/tcp 和 443/tcp。用户端和管理端应监听回环地址，由 BackendService 转发；脚本不再自动放行额外的直连端口。两种角色均检查 sshd、当前 SSH 会话端口、非回环 TCP/UDP 监听及 UFW 入站规则。发现额外监听会提醒管理员核对进程，不停止服务。Master 上额外放行规则只提醒，不删除。云安全组、其他防火墙及实际外部可达性需另行核实 |
| 数据库 | 询问数据库名（默认 `multiusermgmt`）、数据库用户（默认 `hermes_mum`）和密码（留空则随机生成），创建或更新角色和库，执行 `sql/01_schema.sql` 并检查全部表。已有数据库可选择保留；仅在确认清空并沿用库名时删除库中所有数据及本机智能体容器 |
| 后端 | `Server/.venv` 与依赖（venv 缺少可用的 pip 时重建；服务模块无法导入时安装 `requirements.txt`，安装失败时给出 pip 的原因） |
| 用户端 TCP 端口 | 分别显示配置的协议、监听 IP 和端口、当前实际监听地址及服务归属。用户端、管理端和前置服务按监听地址逐条核对主进程 PID 或 systemd 控制组；`ss` 未显示 PID 不代表没有 sudo 权限。仅当端口低于系统的 `net.ipv4.ip_unprivileged_port_start` 时才需要降低全机普通用户的端口限制。前置服务的 HTTPS 443 与用户端内部端口分开检查 |
| 服务 | 分别检查用户级 `hermes-mum.service`、`management-console.service` 和系统级 `backend-service.service` 的配置、开机启动、运行状态和健康接口。普通安装配置并依次启动或重启服务；使用前置代理时还检查 `/AgentService/api/health` 和 `/ManagementConsole/api/health` |
| Slave 主机 | 生成 Master 连接 Slave 的密钥 `~/.ssh/hermes_nodes`，并打印加入 Slave 的命令；已有 Slave 时，用与 `--add-slave` 相同的方式重新检查每台主机（`hosts.py --probe-hosts`：无 root Podman、基础镜像、数据目录、Hermes 能否启动，以及版本是否与 Master 相同）；`--role slave` 与 `--add-slave` 见第 7 节 |

输出标记：✓ 正常、! 提醒、✗ 问题、↻ 待配置或等待前置条件。遇到问题请按“→ 处理方法”操作。下文第 1–5 步是手动部署说明，供排查问题或在其他发行版上参考。

### 管理控制台

首次交互运行 `./init.sh` 时，先在用户端阶段添加 OpenAI 兼容模型、选择默认模型并初始化容器和全局策略，之后在管理端阶段为 `Admin` 设置 10–256 个字符的初始密码。模型 API 密钥和两次 Admin 密码输入均以 `*` 显示，数据库仅保存带随机盐的管理员密码哈希。微信和 QQ 按需手动配置。

Master 已有配置时，再次交互运行 `./init.sh` 或 `./init.sh --role master` 会列出模型和默认项。选择 `0`（直接回车）保留配置，`1` 添加模型，`2` 修改已有模型及 API 密钥，`3` 从启用的模型中选择默认模型。修改时回车保留原值，更换 API 地址必须输入新密钥。操作不改变原有模型的内部 ID、运行策略或管理员账号。保存后继续发布受管配置。非交互运行保留现有配置；`--check` 不显示菜单，只检查，不创建账号或发布。

模型配置的普通输入框支持用退格键逐字删除中文、用左右方向键移动光标，或按 `Ctrl+U` 清除光标前的内容。方括号内是默认值，不属于已输入的文字；直接回车采用默认值。

Master 初始化时，`init.sh` 在 `MODEL_CONFIG_KEY` 未配置时生成 32 字节安全随机数，经 URL 安全 Base64 编码后保存到 Master 的 `Server/.env`，无需管理员输入。它是 AES-256-GCM 主密钥，用于加解密模型 API 密钥和连接器凭据，不是 TLS 私钥或智能体 Token。请单独安全备份，重新生成不能恢复旧密文。`relay.crt` 则是发布策略时从 Master 已有的自签名 HTTPS 证书中提取的公开证书，存放在各节点 `<数据目录>/managed/relay.crt`，只读挂载至容器 `/etc/hermes/managed/relay.crt`。初始化脚本不生成这对 TLS 密钥，也不发布私钥。

用户端和管理端分别运行在独立进程中，共用 `Server/.env` 和 PostgreSQL，各自维护连接池。只有用户端启动终端管理和容器后台任务。管理端仅监听 `http://127.0.0.1:8443`，不在防火墙开放。访问 `https://<域名或 IP>/ManagementConsole/` 时，由 BackendService 终止 TLS、去除前缀并转发，域名与 `PUBLIC_BASE_URL` 同源。

首次部署先运行 `./init.sh` 创建单元。之后按需选择一个服务重启（名称不区分大小写，也接受下列 systemd 单元名）：

```bash
./init.sh --restart-service Multiusermgmt     # hermes-mum.service：按 TLS_MODE、PORT 检查 /api/health
./init.sh --restart-service ManagementConsole # management-console.service：HTTP 8443 /api/health
./init.sh --restart-service BackendService    # backend-service.service：HTTPS 443 首页返回 200
```

重启前置服务会短暂中断两个入口的代理连接，但不会重启后端进程。查看日志：`journalctl --user -u hermes-mum.service -u management-console.service`，前置服务用 `journalctl -u backend-service.service`。

前置服务新装时先把源码和 `requirements.txt` 放在 `~/BackendService/`，选择共享证书模式。安装器创建独立 `.venv`，用当前用户运行系统级服务，仅授予绑定低端口的能力。若 `/etc/backend-service/backend.env` 不存在则生成私有文件及随机 `VALID_TOKEN`，其他业务凭据由管理员填写。已有自定义单元、环境文件和证书配置不覆盖；使用 `/AgentService` 时通过 `backend-service.service.d/50-multiusermgmt.conf` 设置 `AGENT_SERVICE_UPSTREAM`，不要在环境文件内重复覆盖该值。未部署前置服务且选择直连时不安装它。

管理 PWA 位于 `ManagementConsole/`，接口在 `Server/management.py`。与用户端共用 PostgreSQL，但使用独立的 `admin_users`、`admin_sessions` 和 `platform_defaults` 表。登录会话 8 小时有效，连续 5 次密码错误锁定 15 分钟。退出使服务器端会话失效。离线只缓存静态界面，不缓存接口数据。

“模型接入管理”按模型独立保存。“保存此项”只发布当前卡片，不提交其他模型或设置页的草稿。“取消”丢弃新增项或还原已有模型。首个启用的模型保存后自动成为默认模型，之后需在顶部选择已保存且启用的模型，点击“保存默认模型”切换。只有已保存的模型可以确认删除；平台默认模型需先切换，仍被智能体引用的模型不能删除。

仅使用可信的 HTTPS Chat Completions 服务；地址填写到 `/v1` 等 API 根路径，不含 `/chat/completions`。同地址留空保留密钥，换地址必须重新输入。停用后不再接受新请求；显式选中该模型的智能体需重新选择。

安装向导和管理台新增模型时预填通义千问 Qwen4-Max（`qwen4-max`）。API 地址填写 OpenAI 兼容根地址（如 `https://api.example.com/v1`），中继自动追加 `/chat/completions`。无需填写上下文窗口，平台不设置 `model.context_length`。Hermes 自行解析窗口；使用中继别名时可能无法识别真实模型，当前 Hermes 最终回退到 256,000 tokens，这不是上游保证的容量。若超限，请缩短输入、减少附件或开始新话题。用 `journalctl --user -u hermes-mum.service --since "10 minutes ago" | grep "Model relay"` 检查转发：`request_bytes` 是请求字节数，不是 token 数；`context_overflow=True` 表示上游明确返回了已识别的上下文错误码。没有转发记录时先核查 Hermes 日志和容器到平台的连接。不要在排障时分享凭据或原始请求。

“智能体运行环境配置”设置同一用户的智能体共用的 CPU、内存和进程上限。默认保存只让新建安全运行环境采用这些上限。勾选“同时部署到已有安全运行环境”并确认后，保存和同步成功才会部署该版本的资源限制。降低上限可能中断任务；同步失败时先修复并重试，再重新勾选部署。命令超时针对后续单次执行，不是交互式 PTY 的寿命。

“智能体全局配置”设置默认时区、审批、轮数上限、禁用工具集和 Skills。默认时区从管理服务的 IANA 时区库中选择，常用时区置顶，其余按地区分组。北京时间请选择 `Asia/Shanghai`。安全运行环境内 `/etc/hermes/managed` 是受平台管理的只读挂载，`config.yaml` 固定自定义模型提供商、平台转发地址、审批、终端后端等；`.env` 只记录可用模型别名及版本，不下发真实上游密钥。用户可缩小任务轮数、额外禁用工具；这两项由服务端合并进 Profile，属于 API 和同步约束，不是文件系统强制限制。

管理页在各节点的断网临时容器中创建标准 Profile，通过 `hermes gateway attach --start --json` 连接容器内的临时网关，读取 `session.create` 返回的工具及不可用工具分组，与 CLI 欢迎页使用同一数据源。按组汇总各节点成员、去重排序，不截短。`browser-use` 保存为配置键 `browser`；`other` 是未归类工具，仅展示。实际会话会受 Profile 和依赖影响。

工具查询后仅在临时 Profile 中启用 `kanban`，用 `hermes skills list` 一并发现 `devops` 下的 `sdlc-review` 等条件技能。结果合并后缓存 60 秒。另列出启用连接后才安装的 `tanggou-connectors`。不读取用户私有技能。勾选 `skills` 禁用整个工具集；单项禁用通过 `hermes config set skills.disabled` 同步到各 Profile（Hermes 技能发现读取原始 Profile，不读取受管覆盖层）。`hermes-agent` 为必需技能。保存后请启动新的 Hermes 进程查看效果，现有会话不强制中断。

PostgreSQL 中的版本化策略是唯一配置来源。`./init.sh` 在第 2 阶段把这两个文件发布到每台主机的 `<AGENT_DATA_ROOT>/managed/`，无需先创建用户。重复初始化保留已保存策略并重新生成文件；`--check` 用只读挂载核对文件内容，不写配置。添加从机时先发布当前策略，成功后才登记主机。无需写入宿主机的 `/etc/hermes`。

ManagementConsole 保存后先更新全部主机（包括没有用户的主机），再同步运行中的 Profile。主机失败时页面列出主机名；修复后在“智能体配置同步及状态”重试，无需增加策略版本。用户创建智能体、恢复安全运行环境、启动 Console 均不会写入全局配置。所有用户的安全运行环境共享本机同一目录，`HERMES_MANAGED_DIR=/etc/hermes/managed`。文件替换后现有挂载即可读取新内容，但已运行的 Hermes 进程可能缓存配置，不能视为已热加载。

Hermes 按字段合并，受管的 `model.provider` 优先，但同级的 `model.default` 仍来自各自 Profile；受管 `.env` 中的同名变量也优先。只读挂载保护的是受管文件，不是整个 Profile。

首次发布前为 V0，首次发布为 V1，此后每次保存平台配置版本加一。个人修改不增加平台版本。发布时在同一事务中保存默认值并将创建中、运行中和已暂停的智能体标为等待同步；提交后通过 Podman 和 `hermes -p <profile> config set/unset` 同步运行中的 profile。新建、恢复和重新启动控制台程序也会读取最新值。

“智能体配置同步及状态”（`GET /api/sync`）显示已同步、等待同步和同步失败的数量、各 Profile 上次成功版本、最近尝试时间和失败类别。刷新只读，不应用主机清单或调度设置。失败保留上次成功版本。“重新发布平台策略并重试未同步项”（`POST /api/sync/retry`）先向已加载主机重新发布平台策略，再重试运行中且等待或失败的智能体，不增加版本、不唤醒暂停的安全运行环境。已同步仅表示当次配置脚本执行成功，不监控文件后续变化，也不强制重载当前对话。这里只记录版本号，不保存历史配置快照。

### 1. 安装系统软件包

```bash
sudo apt update
sudo apt install -y postgresql podman uidmap slirp4netns dbus-user-session python3-venv
```

`uidmap`、`slirp4netns` 和 `dbus-user-session` 是无 root Podman 和 `systemctl --user` 需要的组件。

### 2. PostgreSQL

```bash
sudo -u postgres psql -v app_password='换成强密码' < Server/sql/00_create_database.sql   # 库名默认 multiusermgmt，可加 -v db_name=其他名字
psql "postgresql://hermes_mum:换成强密码@127.0.0.1:5432/multiusermgmt" -f Server/sql/01_schema.sql
```

建库脚本通过标准输入传入，而不是 `-f`。原因是 Ubuntu 的家目录权限默认为 750，`postgres` 用户读不到你家目录下的文件。Ubuntu 默认允许本机 `127.0.0.1` 用密码（`scram-sha-256`）连接，无需修改 `pg_hba.conf`。`01_schema.sql` 可以重复执行，已存在的表和索引会被跳过。

`--check` 中，若 Python 环境或数据库仍待初始化，模型和管理员账号检查分别显示 `↻ 未检查` 及原因，不重复计算待办项。尚未发布模型或创建账号显示 `↻ 待配置`，读取或验证出错显示 `✗`。

**表结构变化：** 系统尚在开发，没有升级脚本。`01_schema.sql` 变化后，运行 `./init.sh`，对“保留数据库”回答 n、对“清空”回答 y，沿用原库名重建空库。即使 `Server/.env` 尚未保存或无法连接，输入库名、角色和密码后，发现已有同名库且所有者匹配时也会询问。默认保留；确认清空会删除库内所有数据和本机托管的智能体容器，请先备份。

### 3. 运行用户、Podman 与镜像

```bash
sudo useradd -m -s /bin/bash hermesmgmt
grep hermesmgmt /etc/subuid /etc/subgid        # 应各有一行；没有则执行 sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 hermesmgmt
sudo loginctl enable-linger hermesmgmt         # 未登录时也保留该用户的 systemd 实例和容器

sudo -iu hermesmgmt
export XDG_RUNTIME_DIR=/run/user/$(id -u)       # 通过 sudo 切换的用户没有这个变量，systemctl --user 需要它
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
systemctl --user enable --now podman.socket     # 后端通过这个 socket 管理容器
systemctl --user enable podman-restart.service  # 主机重启后，自动拉起 restart=always 的容器
podman run --rm localhost/hermes-agent-base:24.04 echo ok   # 基础镜像由 init.sh 在本机构建（见第 3a 节）；确认无 root 容器能正常运行
```

**用户级 systemd 连接失败：** `linger=yes` 只说明已启用常驻，不代表用户管理器和 D-Bus 已就绪。脚本使用当前服务用户的 `/run/user/<UID>/bus`；正常安装时会尝试启动未运行或失败的 `user@<UID>.service`，`--check` 不启动服务。若连接失败，跳过依赖它的 Podman 套接字和镜像检查。先用 `systemctl status user@$(id -u).service`、`sudo journalctl -b -u user@$(id -u).service --no-pager` 排查，再用 `systemctl --user show -p Version` 验证。若刚安装 `dbus-user-session` 但总线仍不存在，请在维护窗口重启主机后重跑初始化。启用 linger 后，退出 SSH 再登录并不会重启已有用户管理器。

**检查 CPU 限制能否生效：** 每个 Agent 容器都设置了 CPU、内存和进程数上限。无 root 容器要使用这些限制，systemd 必须把对应的 cgroup 控制器委派给该用户。运行：

```bash
cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers
```

若文件可读但缺少 `cpu`、`memory` 或 `pids`，先用 `systemctl show user@$(id -u).service -p DelegateControllers` 核对已配置的委派。仅在配置缺失时执行以下命令。配置已写入但尚未生效时，请安排维护窗口重启主机并重跑初始化。脚本不会自动重启已有用户管理器，以免中断该用户的服务及容器。

```bash
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf
sudo systemctl daemon-reload
```

如果 `podman run` 报错与 user namespace 有关，检查 `sysctl kernel.apparmor_restrict_unprivileged_userns`。Ubuntu 24.04 默认限制非特权用户命名空间，`podman` 软件包自带的 AppArmor 配置文件会放行 Podman；只有在该配置文件缺失或被修改时，才会出现这个错误。

**镜像名必须带仓库地址**，例如 `docker.io/...` 或 `localhost/...`。Ubuntu 的 Podman 默认不配置短名称的搜索仓库，后端启动时会检查 `HERMES_AGENT_IMAGE` 和 `AGENT_BASE_IMAGE`。

**模型来源：** 智能体只能从平台已启用的模型中选择，或跟随默认模型。没有可用模型时交互窗口拒绝打开（关闭码 4412），避免进入 Hermes 设置向导。

**配置来源和权限边界：** `Server/.env` 用于平台服务，不挂载到用户容器。`user_containers.data_dir` 是实际 Podman 主机上的目录，整个目录挂载至 `/opt/data/`。其 `config.yaml` 属于默认 profile，平台在这里开启 `gateway.multiplex_profiles`；根 `.env` 可不存在。这不是所有智能体自动继承的模型模板。独立的 `auth.json` 用于认证，部分认证方式可能回退到根认证。不要在根目录配置上游账号。

第一个和后续智能体均新建独立 profile（`--no-credentials`，不克隆），路径为 `/opt/data/profiles/agent-<ID 前 12 位>/`。平台合并 `platform_defaults`、`agents.selected_model_id` 和 `agent_settings`，写入该 profile 的 `config.yaml`（行为及模型别名）和 `SOUL.md`（身份）。短期中继凭据由受管 `key_cmd` 从容器只读挂载读取，不写入 Profile。`agent_connectors` 单独同步到 `connectors.json`，不计入模型配置同步状态。

1. 网页原生 Console 将有输入权的窗口发送的内容直接交给 Hermes CLI，不过滤 `/` 命令或 `!` 模式。容器内的 Profile `config.yaml` 可由具备写权限的进程修改；禁用默认编辑器不等于文件只读。直接修改不会回写平台数据库。
2. 网页配置 API 限制可修改的参数。Hermes 文件工具禁止写入 `.env`，但 `config.yaml` 不在同一写入禁止列表中。
3. 每次实际启动控制台程序前重新同步数据库管理的字段；重新连接已有进程不等于重新启动。

限制：`/opt/data` 为读写挂载，同一用户的 profile 共用容器运行身份。网页操作限制和文件工具规则不等同于操作系统级写保护；有终端执行能力的进程仍可能修改其权限范围内的根配置和其他 profile 文件。平台不会自动还原未管理字段。

### 3a. Agent 容器的启动方式、运行身份与数据隔离

若 `crun` 报 `create directory .../libpod-*.scope/container: No such file or directory`，失败发生在创建容器 cgroup 时，不代表镜像缺少 `id`。请以服务用户运行 `systemd-run --user --scope --slice=user.slice -p Delegate=yes -p MemoryMax=64M -p CPUQuota=50% -p TasksMax=64 cat /proc/self/cgroup`，检查用户级 systemd 能否创建受限的临时 scope。结合 `journalctl --user -b --since '10 minutes ago' --no-pager` 和 Podman、crun 版本排查。正常安装在测试容器失败后停止，不会继续安装主机隔离服务；`--check` 仍独立检查隔离状态。

**容器由谁启动：** 后端不调用 `podman` 命令，而是通过服务用户的 Podman API socket（`systemctl --user enable --now podman.socket`）创建和启动容器。收到请求时，systemd 按需拉起 `podman.service`（即 `podman system service`），由它创建容器。启动每个容器时，Podman 会先启动一个 `conmon` 进程：

- **conmon 是什么：** Podman 自带的容器监控程序（container monitor，软件包 `conmon`），每个运行中的容器各有一个。它由 Podman 以 fork 方式启动，随即脱离 Podman 独立运行；再由它调用 OCI 运行时（`crun`）创建容器的 1 号进程，之后 `crun` 退出，conmon 留下来作为容器进程的父进程。它负责：保存容器的标准输出和日志、为 `podman exec` 和 attach 转接输入输出、在容器退出时记录退出码，并按 `restart=always` 重新拉起容器。正因为有 conmon，容器不依赖 Podman API 服务或后端进程持续运行。可以用 `ps -ef | grep conmon` 看到它们。

- **容器归服务用户的 systemd 实例（`user@<uid>.service`）管理，不属于后端进程，也不属于 `podman.service`。** 后端重启、`podman.service` 空闲退出，都不影响容器（`podman.service` 的 `KillMode=process` 只结束 API 进程本身）。
- **linger 正是为此需要：** 开启 linger 后，用户的 systemd 实例在开机时启动，退出登录后也不停止，它下面的 socket、后端服务和所有容器 scope 都保留。没有 linger，最后一个 SSH 会话退出时，这些都会被结束。
- **systemd 中的位置：** Podman 使用 systemd cgroup 管理器时，conmon 和容器各自放在服务用户 systemd 实例下的 `libpod-conmon-<id>.scope` 和 `libpod-<id>.scope` 中。
- **重启策略：** 容器创建时设为 `restart=always`，进程退出后由 `conmon` 重新拉起。主机重启后，由 `podman-restart.service` 启动这些容器，因此必须启用它。已暂停的 Agent 例外，见“暂停与删除”。
- **自检：** `loginctl show-user $USER -p Linger`（应为 `yes`）；`podman info --format '{{.Host.CgroupManager}}'`（应为 `systemd`，否则检查 `dbus-user-session` 和用户级 systemd）；`systemctl --user list-units 'libpod-*'` 可以看到每个容器的 scope。

**Hermes 从哪里来（两种模式）：** 后端支持两种模式，`init.sh` 只配置宿主机安装模式（写入 `HERMES_INSTALL_DIR`，镜像在本机构建）；镜像模式仅在手动删除 `HERMES_INSTALL_DIR` 时使用。

| | 镜像模式（未设置 `HERMES_INSTALL_DIR` 时） | 宿主机安装模式（`init.sh` 的配置） |
|---|---|---|
| 容器内的 Hermes | 镜像 `HERMES_AGENT_IMAGE` 自带 | 服务用户已安装的 Hermes，只读挂载进容器 |
| 镜像 | `docker.io/nousresearch/hermes-agent` | 在本机构建的基础镜像 `localhost/hermes-agent-base:24.04`（`AGENT_BASE_IMAGE`） |
| 容器内运行身份 | 镜像的 `hermes` 用户（容器内 uid 10000，宿主机上为 subuid 中的一个） | `--userns=keep-id`：与服务用户相同的 uid，数据卷中的文件在宿主机上也属于服务用户 |
| 升级 | 拉取新镜像后重建容器 | 在宿主机上 `hermes update`，然后 `python hosts.py --restart-agents` |

两种模式都是无 root 容器：容器里的任何进程在宿主机上最多拥有服务用户的权限；容器都设置 `no-new-privileges`，宿主机安装模式还丢弃了所有 capabilities。

**`no-new-privileges` 与降权：** 这是 Linux 内核的进程标志（`PR_SET_NO_NEW_PRIVS`）。设置后，进程及其子进程在执行程序时，**无法再获得比当前更多的权限**：setuid/setgid 程序（如 `sudo`、`su`、`passwd`）不会切换身份，文件 capabilities 不生效。它只阻止“权限变多”，不阻止“权限变少”：

- **镜像模式：** 容器以容器内 root 启动，镜像的初始化程序随后用 `s6-setuidgid` 切换到 `hermes` 用户。`s6-setuidgid` 是由 root 主动调用 `setgid()`/`setuid()` 放弃权限，并不是执行 setuid 程序，所以不受该标志影响；`podman exec` 运行的 `hermes chat` 也经由同样的方式降到 `hermes`。降权之后，即使容器里有人运行 `sudo` 或某个 setuid 程序，也无法重新变回 root。
- **宿主机安装模式：** 进程从一开始就以服务用户的 uid 运行（keep-id），没有降权步骤，该标志同样阻止任何提升。

**宿主机安装模式的原理：** Hermes 的源码安装由三部分组成：源码目录（如 `~/.hermes/hermes-agent`）、依赖环境（`~/.hermes/installs/<key>/`，其中 `facts.json` 记录当前使用的 venv）和 Hermes 管理的 Python（`~/.hermes/tools/`）。这三个目录按原路径只读挂载进每个容器；**Hermes 主目录 `~/.hermes` 本身不挂载**，它里面有服务用户自己的配置、`.env` 和凭据。容器内按安装程序为沙箱准备的方式启动 Hermes：直接使用已提交的 venv 的 Python，并把 `HERMES_INSTALL_STATE_DIR` 指向 Agent 自己的数据目录。实测：只设置 `HERMES_HOME` 而不这样做时，Hermes 会为每个主目录重新构建一套依赖（约 700 MB，且需要联网）；这样做之后，每个 Agent 的主目录启动时约 40 KB，也不会向共享的安装写入任何内容。venv 的路径在每次容器启动和每条命令执行时从 `facts.json` 读取，所以 `hermes update` 后重启容器即可使用新版本。

配置示例（`.env`），之后服务启动时会检查安装是否完整：

```ini
HERMES_INSTALL_DIR=/home/zhengc/.hermes/hermes-agent
AGENT_BASE_IMAGE=localhost/hermes-agent-base:24.04
```

**基础镜像从哪里来：** 宿主机安装模式下，Hermes 的代码、Python 和依赖都来自只读挂载的宿主机安装，基础镜像只需提供 glibc、`/bin/sh`、`awk` 和 Agent 终端里常用的工具。`init.sh` 在每台主机上自行构建它，**不需要访问任何镜像仓库**，只用本机 apt 已配置的软件源（例如国内镜像站）。镜像不存在时，`init.sh` 自动构建：
1. 用 `debootstrap`（缺少时自动安装）从 `/etc/apt/sources.list.d/ubuntu.sources` 中的软件源，下载与本机相同版本（noble）和架构的最小 Ubuntu 系统到 `/var/tmp` 下的临时目录。同时安装 `ca-certificates`、`curl`、`git`、`less`、`procps`、`ripgrep`、`tzdata`、`unzip`、`xz-utils`。
2. 清理 apt 缓存，把容器内的软件源设为同一镜像站。
3. 用 `sudo tar | podman import` 导入为当前用户（无 root）的镜像 `localhost/hermes-agent-base:24.04`。
4. 删除临时目录，并在 `.env` 中设置 `AGENT_BASE_IMAGE=localhost/hermes-agent-base:24.04`。

`debootstrap` 需要 root，所以这一步会使用 sudo；整个过程需要几分钟，镜像约 200 MB。**多台主机时，每台 Slave 也要有同名镜像**：`./init.sh --role slave ...` 会在 Slave 上同样构建它；`--add-slave` 会检查这一点。

**重新构建：** 镜像已存在时 `init.sh` 不会重建。要更新镜像里的软件包，或更换软件源、`BASE_IMAGE_PACKAGES` 后，运行 `./init.sh --build-base-image`（Master 和每台 Slave 都各自运行同一条命令）。构建失败时保留原镜像。已有的用户容器继续使用旧镜像，直到容器被重建（例如删除用户的全部 Agent 后再创建）；`hosts.py --restart-agents` 只重启容器，不会换镜像。

**模式只在创建容器时生效，请在创建 Agent 之前选定：** 两种模式下数据卷中文件的属主不同（镜像模式为容器内 uid 10000，宿主机安装模式为服务用户），已在一种模式下创建的用户容器不要切换到另一种模式。

**升级宿主机上的 Hermes：** `hermes update` 之后，正在运行的 Agent 仍在使用旧代码，而且旧的依赖环境可能被 Hermes 清理掉，因此要接着运行 `.venv/bin/python hosts.py --restart-agents`。在多台主机上使用这个模式时，每台主机都要在**相同路径**装好**同一版本**的 Hermes。

**运行期数据与隔离：** Hermes 的全部运行期数据都写在 `HERMES_HOME` 下：`config.yaml`、`.env`、`state.db`（会话与消息）、`sessions/`、`memories/`、`skills/`、`cron/`、`logs/`、`kanban.db`、缓存，以及网关的锁和 socket；另外还在 `$HOME/.local/state/hermes/` 下写网关锁。两种模式都把 `HERMES_HOME` 和 `HOME` 设为容器内的 `/opt/data`，它挂载的是**宿主机上这个用户容器自己的目录**；每个 Agent 是其中的一个 profile（`/opt/data/profiles/agent-*`），有自己的一套上述文件。

**文件系统映射（每个网页用户一个容器，每个 Agent 一个 profile）：**

```text
<AGENT_DATA_ROOT>                                   默认 /srv/tanggou-agents/data，权限 700，属于服务用户
└── users/
    └── <网页用户 ID>/                              一个注册用户一个目录（700）
        └── containers/
            └── <容器 ID>/                          用户容器（user_containers.id）的目录（700）
                ├── container.json                  清单：用户 ID、容器记录 ID、主机、容器名、创建时间
                ├── relay/                          → 容器内 /etc/tanggou-relay（只读，每个 Profile 一个短期凭据文件）
                └── hermes-home/                    → 容器内 /opt/data = HERMES_HOME 和 HOME
                    ├── config.yaml                 容器级配置（gateway.multiplex_profiles: true）
                    ├── profiles/
                    │   └── agent-<Agent ID 前 12 位>/   一个 Agent 一个 profile
                    │       ├── config.yaml、.env    这个 Agent 的 Hermes 配置（不含平台中继 Token）
                    │       ├── SOUL.md、state.db    身份设定；会话与消息
                    │       ├── sessions/ memories/ skills/ cron/ logs/ …
                    │       └── gateway.parked      仅在 Agent 暂停时存在：网关不服务这个 profile
                    └── .multiusermgmt/             宿主机安装模式的启动器与安装状态（平台使用）
```

- **对应关系：** 网页用户、容器记录和 Agent 的 ID 都是数据库中的 UUID；容器目录保存在 `user_containers.data_dir`，profile 名保存在 `agents.profile`。容器带有 `io.hermes.multiusermgmt.owner`（用户 ID）标签。`python hosts.py --list-agents [--user 邮箱]` 列出每个用户的每个 Agent 对应的 profile、容器、主机和目录。
- **隔离：** 每个容器只挂载自己用户的 `hermes-home`，看不到其他用户的目录。同一用户的 Agent 在同一个容器里，profile 之间隔离的是配置、密钥、记忆和会话，不是文件访问。目录权限为 700，宿主机上的其他用户无法进入。
- **文件属主：** 宿主机安装模式下，`hermes-home` 中的文件属于服务用户，可以直接查看、备份。镜像模式下属于镜像的 `hermes` 用户，在宿主机上显示为某个 subuid（如 109999），需要用 `podman unshare ls -l <目录>` 查看，或用 `podman unshare` 执行备份命令。
- **谁来创建和删除目录：** 后端通过 Podman API 运行一个短暂的辅助容器（无网络、`no-new-privileges`），由它在数据根目录下创建或删除一个用户容器的目录 `users/<用户>/containers/<容器>`（用户的所有 Agent 都是其中 `hermes-home/profiles/` 下的 profile）。这样远程主机也不需要额外的访问方式，镜像模式下属于 subuid 的文件也能删除。本机的数据根目录由后端自动创建；**远程主机需要事先创建好**，可在 `hosts.json` 中用 `data_root` 为每台主机单独指定（绝对路径）。
- **持久化：** 暂停时容器会停止，目录保留，记忆和会话不受影响。删除 Agent 只删除它的 profile；删除用户的最后一个 Agent 时才删除整个目录。备份：`tar -C <AGENT_DATA_ROOT>/users/<用户>/containers -czf user.tgz <容器 ID>`（镜像模式下在命令前加 `podman unshare`）。

**容器之间的网络：** 宿主机安装模式的受隔离容器默认禁止访问局域网、宿主机回环和元数据地址。若 `PUBLIC_BASE_URL` 使用明确的 RFC1918 IPv4 地址和 HTTPS，初始化时仅为该地址和 TCP 端口添加例外；该例外按网络地址和端口而非 URL 路径生效。PostgreSQL 仍应只监听宿主机的 `127.0.0.1`。

### 3b. 每台主机的 ext4 用户配额与原生 Console

Master 和每台 Slave 都必须配置隔离。每台机器独立对同一用户的智能体、附件和工作区合计限额，不含容器日志或 tmpfs。各节点的 `AGENT_PROJECT_QUOTA_GIB` 必须一致。只改 `.env` 不能开启内核配额。Slave 在下列命令后加 `--role slave`，例如 `./init.sh --enable-loop-quota 40 2 --role slave`，然后按第 7 节完成 SSH 配置。

#### 方式 A：Loop 镜像（系统分区未启用 project 时推荐）

交互安装检查挂载，缺少受保护存储时建议镜像容量并要求确认；不确认或隔离检查失败不能完成安装。`--check` 只检查。默认每用户 5 GiB，给宿主机保留至少 10 GiB，建议镜像最大 50 GiB。例如空闲 32 GiB 时建议 22 GiB。

```bash
df -h /var/lib
./init.sh --enable-loop-quota 50 5
```

第一个数字是共享镜像容量，第二个是每用户硬限额，单位 GiB。首次默认 50 和 5。输入 `ENABLE` 确认后，脚本预分配 `/var/lib/tanggou-storage/agents.ext4`，要求分配后至少还剩 10 GiB。仅格式化新文件，不重分区、不修改根文件系统特性，无需重启主机。文件系统元数据及保留空间占用部分容量，不能保证十个用户都写满 5 GiB。

脚本挂载到 `/srv/tanggou-agents`，核对 Loop 后端文件和 `prjquota,noexec,nosuid,nodev`，备份并更新 `/etc/fstab` 供开机挂载。验证后设置 `AGENT_DATA_ROOT=/srv/tanggou-agents/data` 和所选额度。原目录 `users/` 非空时拒绝切换，不迁移、不删除已有数据。先完成各节点的存储设置再加入集群。

容器的 `/opt/data` 和只读的 `/etc/hermes/managed` 绑定挂载也显式设置 `noexec,nosuid,nodev`。分别禁止直接执行该挂载上的程序、忽略 setuid/setgid 及文件 capabilities、不把该挂载上的设备节点当作设备使用。原生 Console 的 `protect` 步骤检查容器内实际数据挂载。`noexec` **不能阻止解释器读取脚本**，也不限制其他挂载；不能替代容器、网络和权限隔离。不要把这三个选项施加到系统根目录。

宿主机安装模式的网关和 PTY 通过只读运行环境启动，不在用户数据中创建可执行文件。基础镜像内的 `/usr/local/bin/hermes` 提供交互式 CLI 入口；已有本地基础镜像时，先执行 `./init.sh --build-base-image` 再创建测试容器。

```bash
findmnt --mountpoint /srv/tanggou-agents
df -h /srv/tanggou-agents/data
./init.sh --check
# 创建测试用户的第一个智能体后：
sudo repquota -P /srv/tanggou-agents
```

重复执行 `./init.sh --enable-loop-quota` 时，通过 sudo 读取已有镜像容量并沿用已配置的用户额度（首次默认 50/5 GiB）。显式指定容量必须与原镜像一致，例如 `./init.sh --enable-loop-quota 40 8` 将 40 GiB 镜像的每用户额度调为 8 GiB，下次确保容器运行时应用，不批量调整正在运行的容器。不会重建已有镜像或自动扩容。启动时挂载失败不会阻止系统启动；恢复镜像并重新挂载后再启动服务。备份时要保证文件系统一致性，不要直接复制使用中的镜像作为唯一备份。

`findmnt --verify` 可能提示镜像是普通文件；对于 Loop 挂载，`0 parse errors, 0 errors` 且仅有该警告不影响安装。`--enable-loop-quota` 和 `--enable-quota` 只配置存储、隔离服务和相关配置，不启停业务服务或检查健康接口。Master 上用户端或管理端正在运行时，先执行 `systemctl --user stop hermes-mum.service management-console.service`。服务处于 `auto-restart` 时只提示，不接管重试。首次部署完成配额设置后运行 `./init.sh`，由完整初始化写入服务单元并启动。

#### 方式 B：直接使用现有 ext4 分区

首次运行 `./init.sh --enable-quota` 时，如果没有传 `--data-root` 且没有保存独立数据目录，脚本列出本机**已挂载**的 ext4 文件系统、设备、挂载点、总量、可用容量和状态。根分区、回环存储、非独立挂载以及缺少 `rw,noexec,nosuid,nodev` 的分区不可选。没有合适的分区时停止，不会自动格式化或改用系统盘。

即使只有一个候选也需要输入编号。选择后填写单层目录名（默认 `tanggou-agents`），未指定额度时再确认每用户 GiB 数。核对设备、挂载点、目录和额度，输入 `ENABLE` 后才继续；如需修改 fstab 会再次确认。通过挂载和配额检查后才创建缺失的目录。已有配置或明确指定 `--data-root` 时，直接检查该目录，不进入选择流程。

```bash
# Master 上
./init.sh --enable-quota 5 --data-root /mnt/master/data
./init.sh --data-root /mnt/master/data

# Slave 上（两个目录不必相同）
./init.sh --enable-quota 5 --slave --data-root /mnt/slave/data
./init.sh --slave --data-root /mnt/slave/data
```

`--data-root` 始终指定执行命令的机器上的绝对目录。初始化或 `--enable-quota` 成功后保存为本机 `Server/.env` 的 `AGENT_DATA_ROOT`，以后可省略。`--check --data-root DIR` 只核对，不写入。已有用户数据时拒绝直接切换目录。回环镜像的 `--enable-loop-quota` 使用固定目录，不接受该参数。自动登记时，Slave 路径通过 `--slave-data-root` 传给 Master，仅写入该节点的清单项。

使用已有分区时，目录须归本机服务用户所有，要求独立的 `noexec,nosuid,nodev` 挂载，不接受系统根分区。首次省略数字时用 5 GiB，之后省略沿用已设置的大小。

1. 脚本用 `findmnt` 确认数据目录所在的 ext4 设备、挂载点和选项，安装 `quota`、`nftables`、`e2fsprogs`。`rw,relatime` 没有显示 `prjquota`，不能据此认定已限额。
2. 缺 `project`、`quota` 特性或项目配额 inode 时会停下，打印维护提示。若是系统根分区，先备份并确认可用救援控制台，在维护窗口从救援系统启动，重新核实设备和卸载状态，按提示离线检查、启用特性。**不要在已挂载的根分区执行这些维护命令**。正常启动后重新运行上面的命令。
3. 特性就绪但 `/etc/fstab` 缺少 `prjquota` 时，脚本要求输入 `ENABLE`。只处理与当前设备匹配的单一 ext4 条目，先用 `findmnt --verify` 校验候选文件，备份原文件并打印备份路径，然后替换。不自动重挂载或重启。若当前挂载仍无 `prjquota`，安排重启后**再执行同一命令**。启动异常时在救援环境恢复备份。

#### 两种方式共用的配额与隔离检查

主机和从机分别安装隔离组件。`--enable-loop-quota` 完成回环挂载后、`--enable-quota` 确认独立 ext4 挂载和配额生效后，都会调用 `install_quota`。普通初始化在存储就绪但隔离未就绪时也会安装；检查通过时沿用现有服务。`--check` 不安装、不重启。

`--enable-quota 5` 只指定已有 ext4 分区上的每用户额度；`--enable-loop-quota 50 5` 依次指定镜像总量和每用户额度（GiB）。两者均在挂载和配额检查通过后，通过 sudo 将 `Server/isolation.py` 安装到 `/usr/local/libexec/tanggou-isolation.py`，调用 `Server/quota_setup.py policy` 生成 `/etc/tanggou-quota.json` 和 `/etc/systemd/system/` 下的 `tanggou-isolation.socket`、`tanggou-isolation.service`，再启用并重启这两个系统单元。

systemd 以 `User=root` 常驻运行 `/usr/bin/python3 -I /usr/local/libexec/tanggou-isolation.py serve`，开机自启，失败后 3 秒重启。隔离服务不监听 TCP，通过 `/run/tanggou-isolation.sock`（服务用户所有，0600）接收请求。安装器核对主进程有效 UID 为 0，并通过套接字验证配额策略。Web 服务无需 root。`/var/lib/tanggou-projects/` 持久保存用户和项目号的对应关系，应随数据备份。

创建本机容器前，服务提交用户 UUID，由 root 安装的助手为新空目录设置项目硬限额和继承标志，并复核内核报告的容量；失败则拒绝创建。重复使用同一项目号，改额度后在下次 `ensure_container` 时应用，不批量更新运行中的用户。**不接管已有非空数据目录**。用全新测试账号创建智能体后，可检查 `df -h "<AGENT_DATA_ROOT>/users/<用户UUID>"` 及 `sudo repquota -P <挂载点>`。使用 loop 镜像时分别替换为 `/srv/tanggou-agents/data` 和 `/srv/tanggou-agents`。

**网络隔离自动生效。** 网页终端要求宿主机安装模式、rootless Podman、keep-id、只读根文件系统、slirp4netns 和统一 cgroup v2。隔离服务核对进程身份、权限、资源上限、数据挂载和配额，在容器网络命名空间应用 nftables，限制内网及元数据地址。每容器上下行各 10 Mbps（超速丢包，回环除外）是 `Server/isolation.py` 的固定规则，不读取 `.env`。内网中继例外由安装器写入 root 管理的 `/etc/tanggou-quota.json`，容器不能通过隔离套接字修改。域名不自动解析为内网例外，`10.0.2.0/24` 为 slirp 保留。从机安装器根据输入的 Master IP 设置 `PUBLIC_BASE_URL`。网关等待与本次启动和网络命名空间匹配的就绪标记。创建、恢复和重启时自动检查，隔离服务定期复核；验证失败时拒绝终端连接。

```bash
systemctl status tanggou-isolation.socket tanggou-isolation.service --no-pager
sudo journalctl -u tanggou-isolation.service -n 50 --no-pager
```

切换失败时，按钮显示「切换失败，重试」，终端提示拒绝原因。管理员可用 `journalctl --user -u hermes-mum --since '5 minutes ago' --no-pager | grep 'Native isolation check failed'` 查看具体原因。若缺少 `/run/tanggou-isolation/` 下的记录或提示 `Container changed`，请核对容器信息并按上文重新执行 `protect`，成功后再点击重试。

### 4. 后端

以 `hermesmgmt` 用户执行：

```bash
cd ~/multiusermgmt/Server
python3 -m venv .venv                       # Ubuntu 24.04 的 python3 即 3.12
.venv/bin/pip install -r requirements.txt
cp .env.example .env    # 至少填写 DATABASE_URL、JWT_SECRET、MODEL_CONFIG_KEY、PUBLIC_BASE_URL
.venv/bin/python server.py
```

`JWT_SECRET` 可以用 `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'` 生成。`MODEL_CONFIG_KEY` 用于加密模型供应商和连接器凭据，用 `python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'` 生成。**这个密钥要妥善备份且不能更换**：换掉后，已保存的密文无法解密。`PODMAN_URL` 默认指向当前用户的 Podman socket（`unix:///run/user/<uid>/podman/podman.sock`），无需配置。不配置 SMTP 时，注册验证码会写入服务日志，只适合开发环境。

本项目支持 Hermes 相同的 Python 版本范围（3.11–3.14），已在 Python 3.12 上运行测试。

以 systemd 用户服务长期运行，写入 `~/.config/systemd/user/hermes-mum.service`：

```ini
[Unit]
Description=Hermes multi-user management
Wants=podman.socket
# After podman-restart: at boot the server re-stops containers of terminated agents that it revived.
After=podman.socket podman-restart.service

[Service]
WorkingDirectory=%h/multiusermgmt/Server
ExecStart=%h/multiusermgmt/Server/.venv/bin/python server.py
Restart=on-failure

[Install]
WantedBy=default.target
```

然后运行 `systemctl --user daemon-reload && systemctl --user enable --now hermes-mum`，用 `journalctl --user -u hermes-mum -f` 查看日志。

### 5. HTTPS（服务内置，无需 nginx）

微信、QQ 登录和 PWA 安装都要求 HTTPS（`localhost` 调试除外）。后端自己提供 HTTPS，`python server.py` 启动后即可直接对外服务，不需要 nginx 等反向代理。在 `.env` 中设置：

```ini
PUBLIC_BASE_URL=https://agents.example.com
TLS_MODE=acme
ACME_EMAIL=ops@example.com      # 可选，证书相关通知
HOST=0.0.0.0
```

- **`TLS_MODE=acme`（推荐）：** 首次启动时，服务自动向 Let's Encrypt 申请 `PUBLIC_BASE_URL` 域名的证书，用 80 端口完成 HTTP-01 验证。证书到期前 30 天自动续期，新证书立即生效，无需重启。证书和 ACME 账户密钥保存在 `Server/tls/`（权限 600，可用 `TLS_STATE_DIR` 修改），请备份并勿提交到代码仓库。使用此模式即表示接受 Let's Encrypt 的服务条款。首次部署可先设置 `ACME_DIRECTORY_URL=https://acme-staging-v02.api.letsencrypt.org/directory` 试运行，以免触发正式环境的频率限制；试运行证书不受浏览器信任，确认流程正常后删除这一行和 `Server/tls/certificate.pem`，再重启。
- **`TLS_MODE=files`：** 使用自己管理的证书，设置 `TLS_CERT_FILE`（完整证书链）和 `TLS_KEY_FILE`；不设置时为 certbot 的 `/etc/letsencrypt/live/<PUBLIC_BASE_URL 的域名>/fullchain.pem` 和 `privkey.pem`。服务每小时检查一次文件，文件更新后先在临时上下文中验证新证书和私钥是否成对，再换上；续期只完成一半（证书已换、私钥未换或尚不可读）时继续使用旧证书，不会中断服务。
- **端口：** 开启 TLS 后，HTTPS 默认监听 443（`PORT`），同时在 80（`HTTP_PORT`）把所有 HTTP 请求 308 重定向到 `PUBLIC_BASE_URL`。在 `files` 模式下，设置 `HTTP_PORT=0` 可以关闭 80 端口。所有响应都带 `Strict-Transport-Security` 头。
- **对话流式输出：** 没有代理缓冲，命令输出逐行到达浏览器，无需额外配置。

**允许非 root 用户监听 80 和 443：** 服务以普通用户 `hermesmgmt` 的 systemd 用户服务运行，默认无权绑定 1024 以下的端口。用有 sudo 权限的账户执行一次：

```bash
echo 'net.ipv4.ip_unprivileged_port_start=80' | sudo tee /etc/sysctl.d/50-hermes-mum-ports.conf
sudo sysctl --system
```

这项设置对本机所有用户生效，包括无 root 的 Agent 容器；本服务创建的容器不发布任何端口，不受影响。防火墙需放行 80 和 443。

**中国大陆服务器：** 云厂商通常要求域名完成 ICP 备案后才放行 80 和 443 端口，微信开放平台也要求回调域名已备案。

#### 与 BackendService 共用一份证书（`/AgentService`）

BackendService（`backend-service.service`，监听 443）去掉 `/AgentService` 前缀后流式转发到本服务的 8080 端口（`AGENT_SERVICE_UPSTREAM` 默认 `https://127.0.0.1:8080`）。`./init.sh` 优先保留 `Server/.env` 中的路径；未指定时读取前置服务的 systemd `Environment=` 中的 `TLS_CERT_FILE` 和 `TLS_KEY_FILE`，对 `%d/文件名` 通过 `LoadCredential=文件名:源路径` 查找持久文件。其他部署方式可手动指定。

例如内网自签名证书 `/etc/backend-service/server.crt` 或 `server.pem` 均可配合 `server.key`。脚本按 PEM 内容检查，私钥单独保存；手动更换后须确保服务用户仍可读。默认网址选用证书 SAN 中第一个非回环、非通配符的域名或 IP，如 `https://10.79.17.47/AgentService`。`TLS_MODE=files` 使用自签名证书时，平台从 `TLS_CERT_FILE` 提取公开证书，发布到共享目录的 `relay.crt`，通过 Hermes 的 `providers.tanggou-relay.ssl_ca_cert` 仅用于中继 URL，保持证书校验开启。更换证书后重新发布全局策略并重新启动使用旧配置的 Hermes 进程。浏览器仍需另行信任自签名证书。

未检测到前置服务证书时默认使用以下 Let's Encrypt 路径，`fullchain.pem` 配对同目录下的 `privkey.pem`：

```ini
PUBLIC_BASE_URL=https://cloudtools.ltd/AgentService   # 带路径：Cookie 路径和登录回跳都加上 /AgentService
TLS_MODE=files
TLS_CERT_FILE=/etc/letsencrypt/live/cloudtools.ltd/fullchain.pem
TLS_KEY_FILE=/etc/letsencrypt/live/cloudtools.ltd/privkey.pem
HTTP_PORT=0     # 443 归 BackendService；80 留给 certbot --standalone 续期
PORT=8080
HOST=127.0.0.1  # 只监听本机：外部只能经 BackendService 的 443 访问
```

- **读取权限：** `live/`、`archive/` 和私钥只有 root 可读。`init.sh`（sudo）用 ACL（`setfacl -m u:<服务用户>:…`）只给服务用户开放这两个文件及其所在目录，不改动属主和其他用户的权限。
- **自动续期：** certbot 续期时在 `archive/` 写入新文件（权限 600，没有 ACL）。`init.sh` 安装的 deploy hook `/etc/letsencrypt/renewal-hooks/deploy/50-hermes-mum-tls.sh` 在每次续期后重新授权，并重启 `backend-service.service`（它只在启动时加载证书）；本服务一小时内自动换上新证书，无需重启。没有 `certbot.timer` 等续期任务时，`init.sh` 添加 `/etc/cron.d/hermes-mum-certbot-renew`（每天两次 `certbot renew -q`，未临近到期时什么也不做）。
- **前端代码：** 页面、Service Worker 和 PWA 清单都使用相对路径，同一份代码既能部署在站点根路径，也能部署在 `/AgentService/` 下。
- **网络：** 服务器对外只开放 SSH、80 和 443。本服务只监听 `127.0.0.1:8080`；BackendService 在 443 上把 `/AgentService/*` 的 HTTP 请求和 WebSocket 连接（交互窗口）双向转发到这里，WebSocket 的文本帧、二进制帧和关闭码原样传递。BackendService 需要 `websockets` 库（它的 `requirements.txt` 已包含）。

**仍想用自己的反向代理：** 保持 `TLS_MODE=off`，设置 `HOST=127.0.0.1`，由代理转发到 `PORT`（默认 8080）。代理必须转发 WebSocket（nginx 为 `proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection upgrade;`），对 `/api/agents/` 关闭响应缓冲（`proxy_buffering off;`），并传递 `X-Forwarded-For`、`X-Forwarded-Proto` 和 `Origin`。

### 6. 微信与 QQ 登录

如需启用，手工填写 `Server/.env` 中相应的 AppID 和密钥后重启服务。以下以 `PUBLIC_BASE_URL=https://cloudtools.ltd/AgentService` 为例：

| 登录方式 | 在平台上的配置 | `.env` |
|---|---|---|
| 微信扫码（电脑浏览器） | 微信开放平台（open.weixin.qq.com）“网站应用”，授权回调域填写 `cloudtools.ltd` | `WECHAT_APP_ID`、`WECHAT_APP_SECRET` |
| 微信内打开页面（可选） | 已认证服务号（mp.weixin.qq.com）“网页授权域名”填写同一域名 | `WECHAT_MP_APP_ID`、`WECHAT_MP_APP_SECRET` |
| QQ | QQ 互联（connect.qq.com）网站应用，回调地址 `https://cloudtools.ltd/AgentService/api/auth/sso/qq/callback` | `QQ_APP_ID`、`QQ_APP_KEY` |

微信只校验回调的域名，实际回调地址是 `https://cloudtools.ltd/AgentService/api/auth/sso/wechat/callback`，服务号网页授权使用同一个地址。域名需已完成 ICP 备案，网站应用和 QQ 互联应用都要先通过腾讯的审核才能使用。

未配置的登录方式，在登录页显示为不可点击。服务端在回调中用第三方访问令牌换取用户的 openid、unionid、昵称和头像，然后签发本系统自己的登录状态。**第三方访问令牌不会写入数据库**，用户在本系统中的权限只由本系统的会话决定。

- **注册：** 第一次用微信或 QQ 登录时，系统自动创建账户，并发放注册赠送额度，无需填写邮箱。
- **同一个人只有一个账户：** 网站应用与服务号绑定在同一个微信开放平台账号下时，系统按 unionid 识别同一个微信用户：电脑扫码和微信内打开，进入的是同一个账户。如果开放平台是后来才绑定的，以前按 openid 登录的用户在下次登录时自动转为按 unionid 识别，仍进入原来的账户。QQ 互联申请了 unionid 权限时，处理方式相同。
- **账号绑定（在“账户信息”页面）：**
  - 邮箱账户可以绑定微信和 QQ，之后用任一方式登录，进入的都是同一个账户。
  - 用微信或 QQ 注册的账户可以绑定邮箱并设置密码，需要输入发到该邮箱的验证码。如果该邮箱只有一个未完成验证的注册，验证成功后该注册被取消，邮箱归当前账户。
  - 可以解绑微信或 QQ，但必须保留至少一种登录方式：没有绑定邮箱密码时，不能解绑最后一个第三方账号。
  - 一个微信或 QQ 账号只能属于一个账户。如果它已经登录过另一个账户，绑定会被拒绝，页面提示先在那个账户里解绑。系统不自动合并两个已有的账户，因为两边可能都有 Agent 和余额。

### 7. 多台主机：Master 与 Slave（可选）

一台主机放不下所有 Agent 时，可以加入更多主机。

| | Master（主节点） | Slave（从节点） |
|---|---|---|
| 运行什么 | Web 服务（`server.py`）、PostgreSQL，并作为主机 `local` 运行 Agent | 只运行 Agent 容器 |
| 需要 `server.py` 吗 | 需要，只有这一份 | **不需要**，也没有单独的 Slave 模式 |
| 对外提供 | 网页与 API（8080 或 443/80） | 只有 SSH，供 Master 连入 |
| 准备方式 | `./init.sh` | `./init.sh --slave` |

**Slave 不运行 Web 后端。** Master 通过同一条 SSH 隧道转发两个 Unix socket：无 root Podman API 和 `/run/tanggou-isolation.sock`。后者由节点本机的系统服务处理，不新增公网端口。加入时检查该节点的数据根目录及额度与 Master 配置是否匹配。

**长期保留的是授权，不是连接。** Master 服务用户保管 `~/.ssh/hermes_nodes` 私钥，并在 `known_hosts` 中记录从机主机密钥。Slave 同名用户的 `~/.ssh/authorized_keys` 保存对应公钥及仅允许转发的限制。登记时的连接关闭或机器重启后，这些文件仍然有效。删除节点只修改清单，不撤销这份公钥授权；退役时需另行在从机撤销对应授权。

ManagementConsole 和 Multiusermgmt 各自按节点建立并复用 SSH 隧道，不共享登记进程的连接。访问时若 SSH 子进程已退出或本地转发套接字缺失，服务会重新建立隧道。连接使用非交互密钥认证并严格核对从机主机密钥；授权失效或指纹不匹配时报告连接失败，不回退到密码登录。

**SSH 隧道是什么时候建立的：** 不是 `init.sh` 建立的。`init.sh` 只准备好两端：Slave 上的 `podman.socket`、Master 的公钥（只允许端口转发），以及 Master 的 `known_hosts` 和 `hosts.json`。隧道由**运行中的后端**按需建立：第一次访问某台 Slave 时（服务启动后第一次健康检查就会触发），`agent_runtime.SshTunnel` 启动 `ssh -N -L <本地 socket>:<Slave 的 podman.sock> 用户@Slave`。本地 socket 位于 `$TMPDIR/hermes-mum-<uid>/<主机名>.sock`（目录权限 700）。每台 Slave 一个长期运行的 `ssh` 进程，断开后在下一次访问时自动重连；服务停止时关闭。

**主机信息记录在哪里：** 主机清单在 `AGENT_HOSTS_FILE`（默认 `Server/hosts.json`）中，服务启动时加载；数据库在 `user_containers.host` 中记录每位用户的节点。`placement.watch_hosts` 每 30 秒检查 Podman 连通性；分配时跳过不可达、已移除、暂停分配或已满的节点。`python hosts.py` 查看状态，`python hosts.py --probe-hosts` 完整检查各节点和 Hermes 版本。

**管理控制台 → 服务器运行主机配置：** 主节点的主机名和 IP 由系统读取，内部标识为 `local`。从节点显示登记时的短主机名和 IP。网页不提供新增入口，只能调整各节点的活跃安全运行环境上限、暂停新用户分配，以及删除从节点。首次添加从机时，未设上限的 Master 按内存估算容量。

点击“删除从节点”时，尚未暂停的节点可先确认“暂停并保存”，配置待应用时会提示先应用。暂停生效后再次点击删除并确认，Master 执行 `./init.sh --remove-slave IP --defer-restart`，仅在没有关联用户记录（含暂停用户）和托管环境时移出清单，不删除从机文件。保存调度设置和删除后均须点击“应用配置并重启服务”，重启 `hermes-mum.service` 和 `management-console.service`，会断开 Console。页面通过管理进程实例和 PostgreSQL 用户服务连接的配置标记核对加载结果。

**服务器主机及智能体：** 进入页面只展示主节点（Master）主机信息。点选主机后，标题区分主机（Master）和从机（Slave）。展开主机，按 Podman 名称选择安全运行环境。“部署的安全运行环境及智能体”依次显示环境详情（含完整 Podman ID）、目录挂载和关联智能体。关联智能体表展示智能体名称、运行状态、归属用户及该智能体的创建时间（浏览器本地时间）。磁盘数字是 Podman 存储所在分区，不等同于用户数据盘。最近活动取环境和智能体记录的最近更新时间，包含成功的 Console 输入和附件提交（每个连接最多每 15 秒记录一次），不是精确的最后按键时间或后台任务心跳。

“刷新运行信息”只刷新当前主机或环境，保留树的展开状态。主机和从机的“关联的智能体安全运行环境/容器”表列出名称、状态、完整 Podman ID、所属用户 ID 和创建时间。点名称查看详情。Podman 返回全部平台托管容器（含已停止的容器），关联智能体来自数据库。管理员可在详情底部确认“删除此安全运行环境”。平台在用户锁内复核所有状态的智能体和部署记录；没有环境记录时仍须核对托管标签、完整容器 ID、名称和数据挂载。身份冲突或用户还有智能体时禁止删除。确认后将永久删除容器、该环境的专属目录（含历史文件及中继凭据）和对应的 `user_containers` 记录，保留用户和账单。清理失败时请核查节点后再试。

重置数据库不会清空磁盘。管理端在各节点通过断网临时容器只读核对 `users/<用户 UUID>/containers/<环境 UUID>/container.json`，将没有对应托管容器的目录标为“残留数据”，创建时间取自清单。缺少平台清单的普通目录不会列入。先备份需要保留的数据，再点“删除此残留数据”。仅在清单未变、没有关联环境记录或智能体、没有容器占用目录时才清理该环境目录，不清空整个用户数据根目录。

**隔离服务：** 普通服务用户执行 `init.sh`，安装系统组件时由脚本按需调用 sudo。系统级 `tanggou-isolation.service` 通过仅服务用户可访问的 Unix 套接字接收受限请求，按 root 策略实施 ext4 用户项目配额和网络限制，核验 Podman 设置的 CPU、内存和进程上限。管理页更改资源或附件限制无需重启它；已有安全运行环境单独部署资源。主机配额、数据目录和内网中继由安装器管理，不是附件限额。

**没有自动扩容：** 加入主机是运维操作，登记之后，新 Agent 自动分配到负载最低的可用主机。

**加入一台 Slave（以 `node-2`、地址 10.0.0.12 为例）：**

1. **Master 上**以服务用户在 `~/multiusermgmt` 运行一次 `./init.sh`，生成 `~/.ssh/hermes_nodes`。自动登记要求 Master 已允许 root 通过 SSH 密码登录；脚本不会修改这项策略。若不允许，使用下方手动方式。
2. **Slave 上**（全新的 Ubuntu 24.04，用户名与 Master 相同，例如 zhengc；宿主机安装模式下，把 Hermes 装在**相同路径**、**相同版本**）：

   ```bash
   git clone -b multiusermgmt https://github.com/29217321/hermes-agent.git ~/hermes-mum
   cd ~/hermes-mum/multiusermgmt
   ./init.sh --slave
   ```

   脚本完成以下工作：
   - 安装 Podman 及无 root 所需组件，配置 subuid/subgid、linger 和 cgroup 委派，启用 `podman.socket` 和 `podman-restart.service`，并用与 Agent 相同的选项运行一个测试容器。
   - 检查独立挂载上的数据根目录 `/srv/tanggou-agents/data`（700）。
   - 确认 sshd 已运行，且允许该用户转发 Unix socket（必要时写入 `/etc/ssh/sshd_config.d/50-hermes-mum.conf`）。Slave 仅需 SSH 入站，Master 经 SSH 转发 Podman 和隔离服务的 Unix 套接字，不开放 Podman TCP 端口。保留管理员 SSH 访问，不新增来源限制。
   - 两端安装 UFW，未启用或缺少必要规则时，交互确认后先放行管理端口，再设置默认拒绝入站并启用 UFW，不改变出站策略。请先核对已有的拒绝规则、来源限制和备用管理入口；未启用时已有规则也会随之生效。Slave 额外的入站允许或限流规则逐条列出，确认另一个 SSH 会话能连接后输入 `DELETE` 才删除，回车保留。不会重置规则集或删除出站、转发规则。`--check` 只检查，不启用或修改 UFW。
   - 把 Master 的公钥写入 `~/.ssh/authorized_keys`，前面加上 `restrict,port-forwarding,command="/bin/false"`：这把钥匙只能转发，不能登录 shell，也不能执行命令。

   输入 Master IP，待从机检查通过后确认管理员用户名 `root`。首次连接请通过可信渠道核对 Master 指纹，再在 SSH 提示中输入密码。脚本不保存密码。Master 上由与 Slave 同名的服务用户读取公钥、核对从机 Ed25519 指纹并写入自己的 `~/.ssh/known_hosts`。已信任的密钥不符时停止，不自动替换。脚本使用从机主机名及到 Master 的路由源地址执行 `--add-slave`，重启运行中的用户端和管理端。无需在网页再次添加。Slave 上不安装 PostgreSQL，也不运行 Web 服务。

   这不是双向免密登录。Slave 复用本次密码认证的 SSH 连接在 Master 上完成登记，结束时关闭连接，不向 Master 安装 Slave 的登录公钥。日常由 Master 使用自己的私钥向 Slave 建立 SSH 转发，访问 Podman 套接字；该授权不允许交互式 Shell。`--add-slave` 是登记步骤，不负责初始化从机，自动加入成功后不需再次执行。

   `--slave` 输出中，Master 远程输出开始和结束之间是主机服务用户执行 `./init.sh --add-slave ...` 的结果。该命令不需要 sudo，也不检查 sudo 授权。Master 通过 `Server/hosts.py` 验证并登记从机，然后用 `systemctl --user restart` 重启已运行的用户端和管理端。SSH 不分配远程终端；成功标记在 Slave 终端显示绿色，重定向到文件时不带颜色。
3. **仅手动登记时**：从机改用 `./init.sh --role slave --master-key 'ssh-ed25519 AAAA… hermes-mum@master'`（或 `--master-key-file FILE`），不登录 Master。然后在 Master 上执行 Slave 打印的命令：

   ```bash
   ./init.sh --add-slave 10.0.0.12 --slave-hostname node-2 --slave-data-root /srv/tanggou-agents/data
   ```

   最简命令是 `./init.sh --add-slave 10.0.0.12`。使用 Master 当前服务用户名和 UID、SSH 端口 22，自动构造 `ssh://用户名@10.0.0.12/run/user/UID/podman/podman.sock`。从机 UID 或 SSH 端口不同可指定 `--slave-uid 1001 --ssh-port 2222`。首次省略主机名时以 `slave-10-0-0-12` 作为内部标识。重复运行 `--slave` 或 `--add-slave` 按 IP 更新连接和显式提供的目录、容量，保留原节点标识、暂停分配状态和未指定的目录及容量。验证通过并发布策略后才替换清单；同名不同 IP 仍拒绝覆盖。移除时只需 `./init.sh --remove-slave 10.0.0.12`，无需知道内部标识。

   脚本依次：
   - 获取 Slave 的主机指纹并请你与第 2 步打印的指纹核对，确认后写入 `known_hosts`。
   - **通过与服务完全相同的 SSH 隧道**检查 Slave：Podman 是否为无 root 模式、能否拉取 Agent 镜像、数据根目录是否存在且可写；宿主机安装模式下，还会用 keep-id 和只读挂载在 Slave 上实际启动一次 `hermes --version`，确认 Hermes 安装可用。
   - 根据 Slave 的内存计算 `max_agents`（(内存 − 2 GiB) ÷ 管理后台配置的容器内存，可用 `--max-agents` 指定）。之后修改内存限制需复核主机容量。
   - 写入 `Server/hosts.json`。第一次写入时，先把 Master 本机作为主机 `local` 加入：已有的 Agent 都在 `local` 上。
   - 设置 `AGENT_HOSTS_FILE`，重启服务，最后显示各主机状态。

   任何一项检查失败，`hosts.json` 都不会改动。

`hosts.json` 的字段：

| 字段 | 说明 |
|---|---|
| `name` | 主机名，小写字母、数字和 `-`。Master 本机固定为 `local` |
| `podman_url` | 本机为 `unix:///run/user/<uid>/podman/podman.sock`；Slave 为 `ssh://用户@地址[:端口]/run/user/<uid>/podman/podman.sock` |
| `max_agents` | 这台主机最多放多少个运行中的**用户容器**（每个容器装着一个用户的全部 Agent，共用资源限制）。有多台主机时必填。只想让 Master 提供 Web 服务、不运行 Agent，可把 `local` 设为 `0` |
| `identity` | SSH 私钥路径（`--add-slave` 使用 `~/.ssh/hermes_nodes`） |
| `data_root` | 这台主机上的数据根目录（绝对路径）；不写则使用 Master 的 `AGENT_DATA_ROOT` |
| `draining` | 设为 `true` 后，该主机不再接收新 Agent，已有 Agent 照常运行。用于准备下线或维护；修改后重启服务 |

**选择主机的规则：** 用户创建第一个 Agent（还没有容器）时，服务在同一个数据库事务中选择主机：跳过“排空”的主机、最近一次检查不可达的主机和已满的主机，在其余主机中选负载比例（运行中的容器数 ÷ `max_agents`）最低的一台；负载相同时按配置文件中的顺序。选择过程持有全局锁，多个服务进程同时创建也不会超额。所有主机都不可用时，接口返回 503 且不扣费。用户的容器和数据在所在主机上，**之后一直留在该主机**，用户以后的 Agent 也都在这个容器里，不再占用新的名额。一台主机不可达时，只影响它上面的用户。

**目前没有自动迁移：** 一台主机永久下线时，它上面的用户需要手动迁移：把 `users/<用户>/containers/<容器>` 目录复制到新主机的数据根目录下，再修改数据库 `user_containers` 表中该行的 `host` 和 `data_dir`，下次恢复 Agent 时会在新主机上创建容器。没有共享存储，一台主机故障时，这台主机上的 Agent 要等主机恢复后才能继续使用。

## 功能与接口

| 页面功能 | 接口 |
|---|---|
| 邮箱注册 → 输入验证码 → 自动登录 | `POST /api/auth/register`，`POST /api/auth/verify-email`，`POST /api/auth/resend-code` |
| 邮箱密码登录 | `POST /api/auth/login`（连续 5 次密码错误后锁定 15 分钟） |
| 微信 / QQ 登录（首次登录即注册） | `GET /api/auth/sso/{wechat\|qq}/start` → 第三方授权 → `GET /api/auth/sso/{provider}/callback` |
| 绑定微信 / QQ、解绑 | `POST /api/account/identities/{wechat\|qq}/link` 返回授权地址 → 第三方授权 → 回调后返回账户页；`DELETE /api/account/identities/{id}` |
| 微信 / QQ 账户绑定邮箱和密码 | `POST /api/account/email` 发送验证码，`POST /api/account/email/verify` 确认 |
| 刷新页面后保持登录、退出 | `POST /api/auth/refresh`，`POST /api/auth/logout` |
| 桌面客户端登录 | `POST /api/auth/login` 带 `"client": "desktop"`：刷新令牌放在响应体的 `refresh_token`（不设 Cookie）；`POST /api/auth/refresh`、`/logout` 的请求体 `{"refresh_token": "…"}`（不需要 `X-Requested-With` 头）。网页端不变 |
| 创建新 Agent | `POST /api/agents` 返回 202，页面轮询 `GET /api/agents/{id}` 直到状态为 `running` |
| 我的 Agent 列表 | `GET /api/agents`：数据库中的 Agent，加上 Podman 中按所有者标签查询到的实时容器状态 |
| 与智能体对话（交互窗口） | `POST /api/agents/{id}/console/ticket` 取一次性凭证，再连接 WebSocket `/api/agents/{id}/console/terminal?ticket=…&cols=…&rows=…`（见下文） |
| 旧版单条执行接口（保留给脚本使用，页面不再使用） | `GET /api/agents/{id}/messages` 读取历史；`POST /api/agents/{id}/messages` 以 NDJSON 流式返回输出 |
| 暂停、恢复 Agent（详情页右上角“暂停”/“恢复”） | `POST /api/agents/{id}/pause`，`POST /api/agents/{id}/resume` |
| 删除 Agent（详情页右上角“删除”，需两次确认，第二次输入 Agent 名称） | `DELETE /api/agents/{id}`，请求体 `{"confirm_name": "<Agent 名称>"}` |
| 选择平台模型或跟随默认 | `GET /api/models`；`POST /api/agents` 的 `selected_model_id` 字段；`PUT /api/agents/{id}/model`（UUID 或 null） |
| 连接器（配置智能体 → 连接器） | `GET /api/agents/connectors-schema`；`GET /api/agents/{id}/connectors`；`PUT`、`DELETE /api/agents/{id}/connectors/{kind}`（`kind`：`local_pc`、`baidu_netdisk`、`qq_mail`） |
| 调整 Hermes 运行参数与身份设定（SOUL.md） | 可设置项及其类型、范围：`GET /api/agents/settings-schema`；`POST /api/agents` 的 `settings`、`soul` 字段；`GET`、`PUT`、`DELETE /api/agents/{id}/settings` |
| 开始新话题（让新的身份设定立即生效） | `POST /api/agents/{id}/console/new-session`；或 `PUT .../settings` 时带 `"new_session": true` |
| 平台容量 | 所有主机都已满、排空或不可达时，`POST /api/agents` 返回 503（`no_capacity`），不扣费 |
| 账户信息 | `GET /api/account`（用户 ID、邮箱、余额、登录方式），`GET /api/account/billing`（账单分页） |

服务启动后，可在 `/api/docs` 查看自动生成的接口文档。

**交互窗口：服务端保持的伪终端 + 浏览器里的 xterm.js。** 终端输出按原始字节传输和缓存，包括启动横幅、欢迎语、提示、会话标题、状态栏和 ANSI 控制序列。网页不解析或改写 Hermes 输出。同步 Profile 时仍通过 Hermes CLI 关闭共享指标的采集和发送。

浏览器直接显示 Hermes 原生输入区、提示和状态栏。键盘输入由 xterm.js 通过 WebSocket 的 `input` 消息发送到 PTY。

手机和桌面端均可点击“上传与下载”右侧的键盘图标，展开或收起默认隐藏的终端快捷键。左侧为 `Esc` 和 `Tab`，中间为倒 T 形方向键及 `Home`（行首）、`End`（行尾），右侧为 `⌫ 退格` 和 `↵ 回车`。宽而矮的窗口改用单排，留出更多终端空间。回车与实体键盘 Enter 相同，由终端当前程序决定是提交输入、选择选项还是执行其他操作。只读或断线时快捷键不可用。

**历史记录与配额。** Hermes 在剩余空间不足 2 GiB 时会询问是否自动清理历史。2 GiB 配额下少量写入即可触发，显示值可能仍为 2.0 GB。新建 Profile 时通过 Hermes CLI 设置 `sessions.auto_prune=false`，保留历史、不再询问，后续同步不覆盖用户选择。已有 Profile 在提示处输入 `n` 即可。此设置不会增加可用空间，真正接近配额时仍需清理文件。

**上传与下载。** 弹窗和选取控件预置在 `Client/index.html`，打开即可选择图片、音视频或文档，手机也可以拍照。上传限制和历史记录异步读取。先处理终端中未提交的文字，上传完成后点「发送附件」。历史附件显示大小、上传时间和过期时间，窄屏按文件分组；支持下载、删除和重新加入本次对话未发送的附件，超过 5 行滚动。删除不会撤回已发给模型的内容。

支持系统文件选择器 API 的安全页面提供图片、文件、音频、视频四类过滤，不显示“所有文件”。其他浏览器使用原生文件输入框，系统可能仍提供“所有文件”，上传时仍会校验格式。

每次打开「下载」自动扫描当前智能体的 `/opt/data/profiles/<profile>/exports/` 及子目录，超过 3 行滚动。可直接下载普通文件（单文件最多 100 MiB，不跟随符号链接，不读取多重硬链接），不另存附件副本。原生 Console 从此目录启动，新 Profile 的 `/opt/data/profiles/<profile>/config.yaml` 中 `terminal.cwd` 也设为此目录。这是默认工作目录，不是写入限制；下载范围由 `Server/profile_files.py` 限定。工具或用户指定其他路径时，需让智能体将交付文件另存到此目录。点击状态旁的「属性」可查看模型、运行环境和配置方案。

- **上传格式：** PNG、JPG、JPEG（静态、最多 2000 万像素，仅支持图像理解的模型可发送）；UTF-8 的 TXT、MD、CSV、JSON、LOG；有文字层的 PDF、DOCX、XLSX、PPTX。使用常规文件名（字母、汉字、数字、空格、下划线、短横线、括号、点）。不做 OCR，不运行宏，不支持加密文件、旧式 Office 二进制文件。文档解析在独立进程运行，Linux 限制为 512 MiB 地址空间、8 秒 CPU、12 秒总时长。
- **存储：** 按新版 `Server/sql/01_schema.sql` 初始化，`init.sh` 安装 `Server/requirements.txt`。数据库 `agent_attachments` 只保存元数据，通过 `agents` 确定归属。原件在 Profile 的 `attachments/` 下使用 UUID 命名。通过相应主机的 Podman API 和无网络的临时容器传输，无需 Master 挂载 Slave 文件系统；使用预装模式的只读 Python 环境，独立镜像须有 `python3`。拒绝符号链接，读取时限制普通文件、单一硬链接，复核托管附件 SHA-256。同一用户的多个 Profile 仍共享容器身份。
- **音视频：** 支持 AVI、MP3、MKV、MP4、WebM、MOV、M4A、WAV、FLAC、OGG、AAC、M4V、FLV、MPG、MPEG。校验扩展名和文件头，不做完整解码或自动转写。发送时提供智能体内的原件路径，不把二进制当成文档或图片；实际分析能力取决于可用的媒体工具。
- **管理后台 → 智能体附件与存储管理：** 默认开启，每条最多 5 个。图片、文件（文档）、音频、视频分别默认小于 10、10、20、100 MiB，等于上限也会被拒绝。图片可设 1–30 MiB，其他三类各可设 1–100 MiB。保存后重新打开上传面板即获取最新限制，服务端对上传和导入按同一规则校验。智能体 500 MiB、用户 2048 MiB。单次发送图片合计最多 30 MiB，每用户最多 2000 个托管文件。未发送默认 24 小时、已发送及已导入 30 天。每 15 分钟回收过期文件及中断上传的预留；主机不可用时重试。仅统计托管文件，不是工作区磁盘配额。
- **网页 / 桌面 API：** 在站点服务前缀下用 Bearer 访问 `/api/agents/{id}/attachments`：`GET` 返回 `items`、`limits`、`vision`、`extensions` 和生成目录；`POST` 用 multipart 字段 `file` 一次上传一个文件，返回含 `id` 的元数据；`GET /exports` 列出生成文件，`GET /exports/download?name=<编码后的相对路径>` 直接下载，`POST ?export=<编码后的文件名>` 导入顶层附件；`GET /{file_id}` 下载、`DELETE /{file_id}` 删除。
- **提交与推理：** WebSocket 发送 `{"type":"attachments","attachment_ids":["UUID1","UUID2"]}`，`submitted` 只表示已交给终端，不代表模型已回答。仅同智能体、当前话题、就绪且未过期的文件可提交一次。Hermes 看到文件名及 `[TG:…]` 引用；平台 Relay 在最新用户消息中校验并展开引用，多图按顺序发送为独立 `image_url`，每份文档最多提取 12000 字符，附原件路径供工具读取。历史消息不反复展开。展开内容占用真实上游上下文和流量，终端本地预估可能偏低。请勿上传敏感信息。

每个智能体最多一个终端会话：服务端检查 rootless Podman，显式以非 root 用户执行 `podman exec -t`，固定启动脚本核对实际 UID 后按参数列表启动 `hermes -p <配置方案> chat --cli --continue=web-console[-n] --create-if-missing`。终端属于服务端，而不属于某个浏览器窗口。浏览器经 WebSocket 附着上去，可以随时离开、再附着：

```text
浏览器 xterm.js ◀──WebSocket（二进制：终端输出；JSON：控制消息）──▶ 本服务 terminal_sessions.py
                                                                 │ 一个 TerminalSession / 智能体：PTY、1 MB 输出缓存、附着的窗口
                                                                 └─podman exec -t──▶ hermes -p <配置方案> chat --cli ──▶ hermes gateway run
```

- **关闭页面、刷新、断网都不影响任务：** 断开的只是浏览器到本服务的 WebSocket，终端里的程序继续运行，已提交的任务一直执行到结束。服务端缓存最近 1 MB 的终端输出；重新附着时先收到 `attached`，再收到这段缓存（页面先清屏再回放，所以不会重复），然后是实时输出。同一个智能体最多同时打开 3 个窗口，它们看到同一个终端；跟不上输出（积压超过 4 MB）的窗口会被断开，重连后重新回放。
- **终端何时结束：** 暂停、删除智能体时；修改模型配置、点击"开始新话题"或保存设置时带 `"new_session": true` 时（结束后立即在新的会话标题 `web-console-<n>` 上重新启动，已附着的窗口收到 `reset` 并清屏）；没有窗口附着且 6 小时没有输出时；本服务停止时。程序自己退出时，窗口收到 `exited`，下一次输入会重新启动它。重新启动的程序按标题继续同一个 Hermes 会话。
- **终端尺寸和输入：** 点击顶部用户名可进入账户信息。点击侧栏分界处的小三角可收起或展开菜单（手机在顶部操作），终端随可用空间重新适配。第一个窗口可输入、提交附件及通过 FitAddon 发送 `resize`。其他已连接窗口可上传和暂存附件，但不能向终端发送。输入窗口断开后由下一窗口自动接管，已暂存的附件保留。
- **控制台窗口：** 配色和自动跟随按智能体保存在本地浏览器。深色（默认）和浅色切换立即更新 xterm.js，不重启任务。共享的 Hermes CLI 在启动时采用输入窗口的配色（`HERMES_LIGHT=0` 或 `1`），原生强调色在下次启动进程时更新，例如开始新话题；刷新或重连不会重启已有进程。两种模式均跳过背景色探测，回放时不应答历史 OSC 11 查询。
- **权限边界：** Hermes 的 `/` 命令和 `!` Shell 可操作该用户的整个容器。不同用户由容器隔离，同一用户的多个 Profile 不是安全边界。每 15 秒复核登录会话和容器隔离。
- **暂停智能体**关闭控制台并暂停该智能体和定时任务，保留历史和配置。若该用户没有其他运行中的智能体，容器也会停止。网页不提供 Ctrl+C 按钮，因为 Hermes 会根据终端状态执行不同操作。
  - 终端里的 `EDITOR`、`VISUAL` 为 `/bin/false`，编辑器（可以执行 shell 命令）打不开。程序退出后不会留下 shell。
- **鉴权：** 浏览器不能在 WebSocket 上发送 `Authorization` 请求头，所以先用登录令牌换取一个 30 秒内有效、只能用一次、只对这个智能体有效的凭证；连接时还检查 `Origin` 必须是 `PUBLIC_BASE_URL` 的来源。关闭码：4401 凭证无效、4403 来源不对、4409 智能体未在运行、4412 没有模型（自己的和平台默认的都没有）、4429 窗口过多、4503 运行环境不可用。
- **计费：** 终端无法区分"一条指令"，交互窗口不按条计费（`AGENT_MESSAGE_FEE_CENTS` 只用于下面的单条执行接口）。
- **限制：** 终端会话保存在服务进程的内存中（本服务以单进程运行）。本服务重启时终端程序结束，正在执行的任务可能被中断；重新打开窗口时程序重新启动并继续同一个会话。

**旧版单条执行接口：** `POST /api/agents/{id}/messages` 仍然保留，每条输入通过 `podman exec` 运行一次：

```text
hermes -p <profile> chat -Q --continue=web-console --create-if-missing --query=<用户输入>
```

容器中常驻的 `hermes gateway run` 负责保持会话，所有输入都进入同一个 Hermes 会话（`web-console`；开始新对话后为 `web-console-<n>`，`n` 即 `console_session`），所以 Agent 记得之前的对话。参数以列表形式传递，不经过 shell 解析；用户输入即使以 `-` 开头，也不会被当成命令行选项。同一个 Agent 同时只执行一条命令，即使部署了多个服务进程也是如此。

**Hermes 运行参数与身份设定：** Hermes 启动前从 `HERMES_HOME`（容器内 `/opt/data`）读取 `config.yaml`（各项设置）、`.env`（密钥）和 `SOUL.md`（身份设定），也读取环境变量。每个 profile 有自己的一套（`/opt/data/profiles/<profile>/`）。本平台不修改 Hermes 的代码，而是把每个 Agent 的设置保存在 `agent_settings` 表中，用 `hermes -p <profile> config set` 写入该 Agent 自己的 profile：

- **静态配置页面。** 六个面板预置在 PWA 的 `Client/index.html`，打开时并行读取连接器、模型列表和已保存设置，切换面板无需请求页面或表单定义。API 响应不进入 PWA 缓存。
- **设置 API 只开放白名单。** `Server/agent_settings.py` 的 `SETTINGS` 定义路径、类型和范围；`GET /api/agents/settings-schema` 提供元数据。更改字段时同步更新静态表单。目前包括：

  | 键 | 类型 | 说明 |
  |---|---|---|
  | `agent.max_turns` | 整数 1–平台上限 | 单次任务最多调用工具的轮数 |
  | `agent.reasoning_effort` | `minimal`/`low`/`medium`/`high`/`xhigh` | 推理强度 |
  | `agent.disabled_toolsets` | 列表 | 禁用的工具集，如 `web`、`browser`、`terminal`。选项取自 Hermes `tools/toolsets.py` 中可见且已注册的可配置工具集；不表示平台已启用 |
  | `agent.gateway_timeout` | 整数（秒） | 空闲超时，0 为不限制 |
  | `display.personality` | 名称 | 回答风格，如 `concise`（简洁）、`teacher`（耐心讲解）；角色和职责写在 `SOUL.md` |
  | `memory.memory_enabled`、`memory.user_profile_enabled` | 布尔 | 长期记忆、用户画像 |
  | `compression.enabled`、`compression.threshold` | 布尔、0.1–0.95 | 上下文压缩 |
  | `timezone` | IANA 时区 | 如 `Asia/Shanghai` |

- **`PUT /api/agents/{id}/settings` 是整体替换：** 请求体 `{"settings": {...}, "soul": "...", "new_session": false}`。未出现的键恢复为 Hermes 默认值；`soul` 为 `null` 时使用 Hermes 默认的身份设定。不支持的键或取值返回 422（`invalid_setting`，`fields` 给出出错的键）。
- **如何交给 Hermes：** 保存时，服务用 `podman exec` 在用户的容器里运行配置脚本（`agent_runtime.PROFILE_SCRIPT`），设置作为环境变量传入（`MUM_CONFIG_SET` 每行一个 `键=值`，`MUM_SOUL` 为身份设定文本）。脚本逐项运行 `hermes -p <profile> config set`，对以前设置过、现在已删除的键运行 `config unset`，并写入该 profile 的 `SOUL.md`（Hermes 原来的 `SOUL.md` 先备份，清除身份设定时恢复）。用户输入只作为数据传递，不会成为脚本的一部分。恢复 Agent 时服务会重新应用一次，所以 Agent 自己改动这些键会被平台的设置覆盖；平台未管理的其他配置保持不变。
- **何时生效：** 不重启容器，同一用户的其他 Agent 不受影响。Hermes 在一个会话中保持同一份系统提示词（便于提示词缓存），所以新的身份设定和性格要从**下一个会话**开始生效：点击"开始新话题"（`POST /api/agents/{id}/console/new-session`），或保存时带 `"new_session": true`。浏览器中的对话记录保留，之前的会话仍在 Agent 自己的历史中。

**Agent 数据如何持久保存：** 每个用户容器的数据目录 `<AGENT_DATA_ROOT>/users/<用户>/containers/<容器>/hermes-home` 以**读写**方式绑定挂载到容器的 `/opt/data`，它就是 Hermes 的 `HERMES_HOME`（宿主机安装模式下也是 `HOME`）。主机共享的 `<AGENT_DATA_ROOT>/managed` 目录以**只读**方式挂载到 `/etc/hermes/managed`。宿主安装模式还只读挂载 Hermes 安装目录、依赖环境和 Python。容器启动时打开 `gateway.multiplex_profiles`，一个 `hermes gateway run` 同时服务 `/opt/data/profiles/` 下的所有 profile。每个 Agent 的配置、记忆、技能、会话、定时任务和日志写在独立的 `/opt/data/profiles/agent-<ID 前 12 位>/` 中，所以：

| 操作 | 用户容器 | 该 Agent 的 profile | 容器内其他位置（如 `/tmp`、容器里装的软件） |
|---|---|---|---|
| 暂停 / 恢复、主机重启 | 用户的 Agent 全部暂停后停止，恢复时再启动同一个容器 | 保留 | 保留 |
| 修改模型配置或运行参数 | 不变 | 只改动相关配置 | 保留 |
| 删除 Agent | 删除最后一个 Agent 时删除 | 删除 | 删除最后一个 Agent 时删除 |

**同一用户的 Agent 之间不是安全边界。** profile 隔离的是配置、密钥、记忆和会话，但它们运行在同一个容器、同一个文件系统里：一个 Agent 用终端工具可以读到同一用户其他 Agent 的文件。不同用户之间仍由容器隔离。

数据目录在宿主机上，不会随容器消失；平台不做自动备份，需要时请备份 `AGENT_DATA_ROOT`。

**连接器（配置智能体 → 连接器）：** 前置服务的 `GET /AgentService/AgentConnectorDownload` 从该服务运行用户的 `~/clientdownload/AgentConnector.zip` 提供云狗连接器安装包，文件未发布时返回 404。部署时只放置可公开下载的安装包，确保服务用户可读。下载入口不改变现有 SSH 连接方式。每种连接器是一个表单（`Server/connectors.py` 的 `KINDS`）：

| 连接器 | 填写 | 智能体如何使用 |
|---|---|---|
| 连接本地电脑 | 地址、SSH 端口、用户名、登录方式（私钥或密码）、默认工作目录、系统 | 容器里的 `ssh`/`scp`（私钥写入临时文件）或 `sshpass`。电脑需开启 SSH 并能从服务器访问（公网地址、端口映射或内网穿透） |
| 连接百度网盘 | AppKey、SecretKey、Refresh Token、应用目录（`/apps/<应用名>`） | 百度网盘开放平台 xpan 接口；刷新令牌时新令牌写入 profile 中的 `baidu_netdisk_token.json`（重新填写 Refresh Token 时平台删除它） |
| 连接QQ邮箱 | 邮箱地址、授权码（不是 QQ 密码）、发件人名称、是否允许发信 | Python `imaplib`（`imap.qq.com:993`，只读打开）和 `smtplib`（`smtp.qq.com:465`），发信前向用户确认 |

- **保存：** 普通字段存为 JSON，密码、授权码、私钥、令牌等用 `MODEL_CONFIG_KEY` 加密（AES-256-GCM，与智能体和连接器种类绑定），接口只返回“已保存”，不返回内容；留空表示不修改。可以停用或删除。
- **交给智能体：** 保存后立即写入智能体的 profile（不重启）：`connectors.json`（权限 600，含凭据）和技能 `skills/tanggou/tanggou-connectors/SKILL.md`。技能说明有哪些连接器、怎样用容器里的工具使用它们，以及规则：只在用户要求时使用，改变外部数据前先确认，不显示凭据。技能不含任何凭据。新话题开始时智能体会自动看到它；当前话题中也可以直接告诉它使用哪个连接器。暂停期间保存的连接器在恢复时写入。
- **工具：** 宿主机安装模式的基础镜像包含 `openssh-client` 和 `sshpass`（`BASE_IMAGE_PACKAGES`）；已有的基础镜像需要 `./init.sh --build-base-image` 重建。

**后端模型转发：** 每台运行容器的主机必须能通过 HTTPS 访问 `PUBLIC_BASE_URL`（含 `/AgentService` 前缀）。Hermes 使用 `POST /api/relay/v1/chat/completions`，支持 JSON 和 SSE。平台验证智能体专属凭据、活跃用户、运行状态及当前模型别名，然后从数据库读取并解密该模型的密钥，替换模型 ID，向受信任的上游发送请求。上游错误正文、重定向、Cookie 不向用户转发。模型列表不包含上游地址、实际 ID 或密钥。

支持推理不代表支持 OpenAI 的推理强度参数。当上游 HTTP 400/422 明确指向已提交的 `reasoning_effort` 时，中继移除该字段重试一次，推理强度由上游决定。已识别的上下文超限、鉴权错误、网络错误和已开始的响应流不重试。

上游拒绝请求（HTTP 400/422）时，Relay 返回 400。管理员可查看 `journalctl --user -u hermes-mum --since '10 minutes ago' --no-pager | grep 'upstream_status='`。`field_hint` 仅提示上游错误中提及的已知字段，`-` 表示未识别；不记录原始错误正文。

若 `journalctl --user -u hermes-mum --since '10 minutes ago' --no-pager | grep 'Model relay'` 显示 `upstream_ip_denied=True`，供应商明确拒绝了该 API Key 的来源 IP。请在供应商控制台核对中继服务器经 NAT 或代理后的公网出口 IP 白名单，而非浏览器或容器的内网 IP。其他 `upstream_status=403` 不能据此判断为 IP 问题。

- **签发和续期：** 需要支持 `key_cmd` 的 Hermes。Master 在创建、恢复或应用配置时为有模型的智能体准备 30 分钟随机凭据，`agent_relay_tokens` 仅保存摘要、智能体、签发节点及时间。用户端每 60 秒检查，剩余不超过 5 分钟时通过 Podman（远端经 SSH）原子替换对应 Profile 的凭据文件。旧凭据可用至自然到期；发布失败记日志并在下轮重试，不延长旧凭据。暂停撤销，恢复重新签发，删除级联清除。各节点应同步系统时钟。
- **读取：** 受管 `custom:tanggou-relay` 的 `key_cmd` 根据当前 `HERMES_HOME` 的 Profile 名只读获取凭据，按实际剩余秒数交给 Hermes 缓存。临期后下一次请求重新读取；缺失或过期时拒绝，不回退到固定密钥。无需 Slave 登录 Master 或新增常驻服务。
- **来源校验：** 每次请求校验签发 Host 与 `user_containers.host`、节点清单。Slave 的请求源 IPv4 必须与登记的 SSH IPv4 一致；Master 本机 `local` Unix 套接字节点不做 Slave IP 比对。BackendService 须直接接入客户端，覆盖入站转发头；用户端仅信任 `127.0.0.1` 代理。不要在其前面增加地址转换或改写来源的负载均衡器。多网卡时确保 Slave 到中继的实际出口地址与登记地址一致，否则返回 403。IP 检查不是节点证书认证。
- **信任边界：** 真实密钥由 `MODEL_CONFIG_KEY` 按模型 ID 加密，不下发容器。容器内的转发凭据可被同一运行身份读取，只能用于对应运行中智能体的当前模型；暂停、删除或禁用模型后新请求会被拒绝。它不是用户登录令牌。仅配置可信上游；本阶段不包含按用户限额、计费或完整网关能力。
- **修改配置不重启容器。** 配置直接写入运行中的容器里该 Agent 的 profile，同一用户的其他 Agent 继续工作。修改模型后，交互窗口的终端在新的会话上重新启动（会话启动时确定模型）。如果连不上 Podman，配置照样保存，接口返回 `applied: false`，页面提示稍后重新保存（恢复 Agent 时也会重新应用）。已暂停的 Agent 需要先恢复才能修改配置。

**暂停与删除：**

| | 暂停 | 恢复 | 删除 |
|---|---|---|---|
| 用户容器 | 该用户没有其他运行中的 Agent 时停止，否则不动 | 容器已停止时重新启动 | 删除最后一个 Agent 时删除容器和整个 `users/<用户>/containers/<容器>` 目录 |
| Agent 的 profile | 保留，停放（网关不服务它，定时任务停止） | 取消停放，原样使用 | 删除（`hermes profile delete`） |
| 对话记录、模型配置 | 保留 | 保留 | 删除（账单记录保留，与 Agent 解除关联） |
| 数量上限 | 仍占用名额 | — | 释放名额 |
| 主机容量 | 用户的 Agent 全部暂停后不占用 | 容器已停止时需要所在主机有空位，否则返回 503 | 删除最后一个 Agent 时释放 |
| 适用状态 | 运行中 | 已暂停 | 运行中、已暂停、创建失败 |

- **暂停：** 状态改为 `paused`，此后不能再开始新命令；同时用 Hermes 自己的机制“停放”这个 profile（写入 `gateway.parked` 并执行 `hermes -p <profile> gateway stop --yes`）：网关立即停止服务它，正在执行的任务被中断，它的定时任务和消息平台机器人也不再运行，容器重启后依然如此。如果这是用户最后一个运行中的 Agent，再停止容器（否则容器继续为其他 Agent 运行）。页面的对话窗口变为只读。连不上 Podman 时返回 503，状态恢复为运行中。
- **恢复：** 删除停放标记并重新写入设置，网关在下次扫描（最长 30 秒）时重新服务这个 profile。Agent 只能回到原来的主机（数据在那里）。恢复后，记忆、会话和配置与暂停前完全相同。容器被人为删除时，恢复会用原来的数据目录重新创建容器。
- **同一用户的操作依次执行：** 创建、暂停、恢复、删除在整个 Podman 操作期间持有该用户的数据库锁（多个服务进程之间也有效），所以“容器还需不需要”的判断和停止、删除容器是一步完成的：不会在另一个 Agent 正在恢复或创建时停掉或删掉容器。用户的容器记录在 Podman 删除成功之后才删除，中途失败或服务重启时，下次启动会继续完成删除。
- **删除需两次确认：** 第一次说明后果并建议改用暂停；第二次必须输入 Agent 名称，按钮才可点击。服务端也会核对请求中的名称，名称不符返回 400。删除期间状态为 `deleting`；连不上 Podman 时返回 503，Agent 恢复原状态，不会丢数据。服务在删除中途重启时，下次启动会继续完成删除。已扣除的费用不退还。

**主机重启后，Agent 全部暂停的用户容器不会自动运行。** 容器创建时的重启策略是 `always`。暂停时，后端先尝试把它改为 `no`，恢复时改回 `always`，Podman 5 支持这一操作。Ubuntu 24.04 的 Podman 4.9 不能修改已有容器的重启策略，所以开机时 `podman-restart.service` 仍会拉起这些容器；后端每次启动都会查出没有运行中 Agent、却又在运行的用户容器，再停止一次。因此，systemd 单元要排在 `podman-restart.service` 之后启动。

**默认收费规则：** 注册赠送 10.00 元，每创建一个 Agent 扣 2.00 元；创建失败会自动退款。每条命令默认不收费。金额以分为单位配置（`SIGNUP_BONUS_CENTS`、`AGENT_CREATE_FEE_CENTS`、`AGENT_MESSAGE_FEE_CENTS`）。目前没有充值页面，管理员可以在一个事务中手动充值：

```sql
BEGIN;
UPDATE accounts SET balance_cents = balance_cents + 5000, updated_at = now() WHERE user_id = '<用户 ID>';
INSERT INTO billing_records (user_id, kind, amount_cents, balance_after_cents, description)
SELECT user_id, 'top_up', 5000, balance_cents, '管理员充值' FROM accounts WHERE user_id = '<用户 ID>';
COMMIT;
```

## 安全设计

- **登录状态：** 访问令牌有效期 15 分钟，只保存在页面内存中。刷新令牌保存在 `HttpOnly`、`SameSite=Strict` 的 Cookie 中，数据库里只存它的 SHA-256 摘要；刷新和退出接口还要求请求带有跨站表单无法设置的请求头。
- **网页启动：** 登录状态刷新超过 10 秒会中止并显示「重新加载」。网络异常或服务临时错误不视为退出登录；刷新接口明确返回 401 时才按未登录处理。
- **密码与验证码：** 密码使用 scrypt 加盐哈希。验证码使用带服务端密钥的 HMAC 存储，最多允许 5 次尝试。注册时设置的密码与验证码绑定：别人用同一个邮箱重复注册，**不能**把账户密码替换成自己的。
- **第三方登录：** 一次性 `state` 同时存入数据库和浏览器 Cookie，回调时双重比对，防止攻击者把受害者登录到攻击者的账户。QQ 回调还会校验令牌确实签发给本应用。绑定用的 `state` 记录发起绑定的用户，且只能在发起绑定的浏览器中完成：绑定链接泄露给别人，也无法借此登录该账户。
- **HTTPS：** 内置 HTTPS 只允许 TLS 1.2 及以上版本。80 端口的重定向目标固定为 `PUBLIC_BASE_URL`，不使用请求中的 Host 头，不会被利用为开放重定向。
- **用户隔离：** 每个 Agent 接口都先确认该 Agent 属于当前用户，否则返回 404，不暴露别人的 Agent 是否存在。每个用户有自己的容器，用户之间不共享容器和数据目录；同一用户的 Agent 共用一个容器（profile 之间不是安全边界）。容器带有 `io.hermes.multiusermgmt.owner` 标签，并限制内存、CPU 和进程数，同时设置 `no-new-privileges`。
- **模型 Token：** 数据库中只存密文，加密方式为 AES-256-GCM；密钥 `MODEL_CONFIG_KEY` 只存在服务端配置中，接口不返回 Token 原文。
- **页面：** 内容安全策略只允许加载同源脚本；所有用户数据都以文本节点插入页面，不使用 `innerHTML`。所有前端文件都带 `Cache-Control: no-cache`，每次打开都会向服务器校验，部署后不会出现新旧脚本混用。

## 测试

```bash
cd Server
python3 -m venv .venv-test && .venv-test/bin/pip install -r requirements-dev.txt   # 需要 Python 3.11 或 3.12
.venv-test/bin/python -m pytest -q tests
```

测试用 `pgserver` 在临时目录启动 PostgreSQL，并加载 `sql/01_schema.sql`。它的预编译包只支持 Python 3.11 和 3.12。测试覆盖：加入 Slave（经隧道检查无 root Podman、数据根目录和 Hermes 安装，按内存计算 `max_agents`，首次写入时先加入本机 `local`，名称或地址重复、`data_root` 不是绝对路径、URL 格式错误时不连网就拒绝且不改文件）；一个用户的多个 Agent 是同一容器中的不同 profile、其他用户有自己的容器；暂停与恢复（暂停时停放 profile、恢复时取消停放，只有用户的全部 Agent 暂停后才停止容器，保留数据和对话记录，暂停期间拒绝命令和修改配置，Podman 不可用时回滚，开机后再次停止被拉起的已暂停容器）；删除（名称不符或缺少确认时拒绝，删除 profile，最后一个 Agent 删除容器和数据目录，删除对话记录，保留账单，Podman 不可用时回滚，重启后完成中断的删除）；已暂停的 Agent 占用数量上限、全部暂停的用户不占主机容量、主机满时不能恢复；数据目录按用户和容器划分、ID 必须是 UUID；辅助容器脚本用真实 `sh` 创建和删除单个容器的目录；profile 配置脚本与删除脚本（用真实 `sh` 和替身 `hermes` 运行：创建 profile、写入与撤销模型、运行设置和 SOUL.md、只删除指定 profile）；启动脚本先打开多 profile 模式再启动 gateway；宿主机安装模式（三个目录只读挂载、Hermes 主目录不挂载、keep-id 与丢弃 capabilities、平台变量优先于 `AGENT_ENV_FILE`、容器内启动脚本用真实 `sh` 解析格式化和紧凑两种 `facts.json`、命令参数不经 shell 解析、环境缺失时给出修复提示、启动时检查安装是否完整）；邮箱注册、登录、刷新和退出；重复注册不能篡改密码；登录锁定；Agent 创建、列表、流式对话、历史记录和扣费；暂停时先取消重启策略再停止、Podman 拒绝修改策略时仍停止、恢复时改回 always；镜像名必须带仓库地址；模型配置（创建时写入 profile、Token 不出现在任何接口响应和数据库明文中、修改时只改写该 profile 且不重启容器、不填 Token 时保留原值、其他用户无权访问、地址校验、Podman 不可用时配置仍保存、已终止的 Agent 拒绝修改）；加密密文与 Agent 和密钥绑定；配置脚本中模型名和身份设定里的 shell 语法不会被执行；创建失败退款；数量上限和余额不足时整笔回滚；跨用户访问；QQ 登录与伪造 state；微信扫码与微信内登录按 unionid 进入同一账户、unionid 首次出现时保留原账户、授权码被拒；绑定与解绑 QQ、已被其他账户使用时拒绝绑定、泄露的绑定链接不能用于登录、不能解绑唯一登录方式、QQ 账户绑定邮箱后用邮箱登录；HTTPS 配置校验、80 端口的 ACME 应答与重定向、证书续期只完成一半时继续提供旧证书、部署在路径前缀（`/AgentService`）下时 Cookie 路径与登录回跳带上前缀；多主机（新用户容器放到负载最低的主机、平局按配置顺序、用户的后续 Agent 进入已有容器、全满时 503 且不扣费、全部暂停后释放名额、跳过排空和不可达的主机、一台主机不可达只影响它上面的用户、主机配置文件校验，以及经 SSH 隧道访问远程 Podman：用一个真正转发 Unix socket 的替身 `ssh` 验证参数、复用连接、隧道断开后重连、主机指纹验证失败时立即报错）；Podman 输出流的拆分和退出码读取。

内置 HTTPS 的 ACME 流程另外用 Let's Encrypt 的测试 CA [Pebble](https://github.com/letsencrypt/pebble) 在本机完整运行过：申请证书、HTTP-01 验证、以 TLS 1.3 提供服务、80 端口重定向、续期后不重启即换上新证书、Ctrl+C 后两个端口都正常关闭。这项验证需要下载 Pebble，不在 pytest 测试中。

## 尚未在真实环境验证

- **Podman：** 测试使用了替身，未在 Ubuntu 上实际创建过容器。代码按 podman-py 5.8 的接口编写；Podman 4.9 服务端接受 podman-py 5.x 请求路径中的 API 版本号，但个别接口参数（如拉取镜像时的 `policy`）没有在 4.9 上实际验证。
- **微信与 QQ：** 按官方 OAuth 接口实现，微信和 QQ 的流程（含账号绑定）都用模拟接口测试过；尚未用真实的 AppID 走完整个流程。
- **内置 HTTPS：** 已用 Pebble 验证 ACME 流程，尚未向正式的 Let's Encrypt 申请过证书。
- **Agent 数据目录：** 目录布局、辅助容器的参数和脚本已测试（脚本用 `sh` 在本机运行），尚未在 Ubuntu 的 Podman 中实际运行辅助容器。暂停、恢复和两次确认删除已在浏览器中用替身容器运行时验证。
- **部署验收：** 在每台 Ubuntu 主机执行 `--check`（Slave 加 `--role slave`），确认隔离服务和挂载正常。用新建测试容器验证配额、网络规则、重启后的自动保护及终端重连。
- **宿主机安装模式：** 启动脚本已在本机对真实的 Hermes 安装运行（不经容器）：能启动 Hermes、Agent 主目录约 40 KB、不写入共享安装；尚未在 Ubuntu 的 Podman 容器中实际运行。
- **Slave 的 SSH 限制：** 已用真实的 OpenSSH 服务端验证：带 `restrict,port-forwarding,command="/bin/false"` 的钥匙可以转发 Unix socket，但不能执行 shell 命令。`init.sh --role slave` 和 `--add-slave` 尚未在 Ubuntu 上实际运行。
- **多主机：** 调度和 SSH 隧道已测试（隧道测试使用替身 `ssh`；`hosts.py` 已用真实的 OpenSSH 客户端确认连接失败时的报错），尚未连接过真实的远程 Podman 主机。
- **模型配置在官方镜像中的实际效果：** 启动脚本已在本机 `sh` 上验证过调用的命令和参数，但 `hermes config set model.provider custom` 等命令尚未在官方镜像中实际运行，也未确认 Hermes 网关会用它们请求你的模型服务。部署后，建议创建一个配置了模型的 Agent，确认它能正常回答。
- **交互窗口（终端）：** 用替身程序测试了：多个窗口共用一个终端、窗口离开后程序继续运行、重连回放缓存、输入检查（命令白名单、控制字符、按键白名单）、尺寸调整、凭证与来源检查、开始新话题、程序退出后由下一次输入重新启动、暂停时断开窗口。`podman exec -t` 的连接接管与 `exec/{id}/resize`、真实的 `hermes chat --cli` 在网页终端中的显示，以及 xterm.js 在各浏览器和 PWA 中的效果，尚未在服务器上实际运行过。
- **Hermes 命令：** `hermes chat -Q --continue=<名称> --create-if-missing` 依据 Hermes 源码中的参数定义编写，未在官方镜像内实际执行。如果新会话需要先完成模型配置（`hermes setup`），第一条消息会返回相应提示。
- **未实现：** 充值，合并两个都已存在的账户（可以改用账号绑定），修改已绑定的邮箱，在主机之间迁移 Agent。
- **中断执行：** 用户关闭页面时，容器中正在执行的命令不会被终止，会一直运行到结束或超时（管理台中的执行超时）。
