# Hermes 多用户 Agent 平台（multiusermgmt）

用户用邮箱注册，或用微信、QQ 登录。每个用户可以创建自己的 Hermes Agent：系统为每个 Agent 启动一个常驻的 Podman 容器，用户在浏览器里的命令行窗口与它对话，并查看账户余额和账单。

```text
浏览器 / 手机 PWA (Client/)
  │  同源 HTTPS：页面、/api、SSO 回调
  ▼
FastAPI + uvicorn (Server/server.py)，内置 HTTPS 与 Let's Encrypt 自动证书 (Server/tls.py)
  ├─ 注册与登录：邮箱验证码、微信、QQ ──→ 腾讯开放平台接口（仅在登录回调中调用）
  ├─ Agent 管理与对话 ──→ 本机 Podman socket，或经 SSH 隧道连到其他主机的 Podman socket（podman-py）
  │                         └─ 每个 Agent 一个容器：hermes gateway run + 数据卷 /opt/data
  │                            新 Agent 放到负载最低的可用主机上，之后一直留在该主机
  └─ 用户、会话、Agent、消息、余额与账单 ──→ PostgreSQL
```

## 目录

| 路径 | 内容 |
|---|---|
| `Server/server.py` | 应用入口：组装 API 路由、静态页面、安全响应头，启动 uvicorn |
| `Server/tls.py` | 内置 HTTPS：自动申请和续期 Let's Encrypt 证书（或加载自备证书），80 端口重定向与 ACME 验证 |
| `Server/auth_routes.py` | 邮箱注册、验证码确认、密码登录、刷新登录状态、退出 |
| `Server/sso.py` | 微信（网站扫码和公众号网页授权）与 QQ 互联的 OAuth 2.0 授权码流程，用于登录和账号绑定 |
| `Server/agents_routes.py` | 创建 Agent、列出当前用户的容器、对话历史、流式执行命令 |
| `Server/agent_runtime.py` | Podman 操作：拉取镜像、创建容器和数据卷、启动、按标签查询、流式 `exec`；到远程主机的 SSH 隧道 |
| `Server/placement.py`、`hosts.py` | 多主机：为新 Agent 选择主机、定时检查各主机是否可达；`python hosts.py` 查看各主机状态 |
| `Server/account_routes.py`、`billing.py` | 账户信息、登录方式的绑定与解绑、余额、账单流水（余额变动与账单记录在同一事务中写入） |
| `Server/model_config.py`、`secretbox.py` | 每个 Agent 的后端大模型配置：读写数据库，访问 Token 用 AES-256-GCM 加密保存 |
| `Server/sql/` | 建库脚本 `00_create_database.sql`，表结构 `01_schema.sql`，旧版本数据库的升级脚本 `02_agent_stop.sql`、`03_agent_model_config.sql`、`04_account_linking.sql`、`05_agent_hosts.sql` |
| `Server/tests/` | 后端测试：使用真实 PostgreSQL，Podman、SMTP、微信和 QQ 接口用替身代替 |
| `Client/` | 无需构建的 HTML5 + JavaScript 模块、样式、PWA 清单、Service Worker 和图标 |

## 部署到 Ubuntu

**支持 Ubuntu 24.04 LTS 及更新版本。** 24.04 自带 Python 3.12、PostgreSQL 16 和 Podman 4.9.3，满足全部依赖。Ubuntu 22.04 自带的 Python 3.10 和 Podman 3.4 版本过低，不受支持。

以下示例用专门的系统用户 `hermesmgmt` 运行服务，并使用**无 root 权限的 Podman**，用户在 Agent 中执行的命令不会以宿主机 root 身份运行。示例假设项目位于 `/home/hermesmgmt/multiusermgmt`。

### 1. 安装系统软件包

```bash
sudo apt update
sudo apt install -y postgresql podman uidmap slirp4netns dbus-user-session python3-venv
```

`uidmap`、`slirp4netns` 和 `dbus-user-session` 是无 root Podman 和 `systemctl --user` 需要的组件。

### 2. PostgreSQL

```bash
sudo -u postgres psql -v app_password='换成强密码' < Server/sql/00_create_database.sql
psql "postgresql://hermes_mum:换成强密码@127.0.0.1:5432/hermes_multiuser" -f Server/sql/01_schema.sql
```

建库脚本通过标准输入传入，而不是 `-f`。原因是 Ubuntu 的家目录权限默认为 750，`postgres` 用户读不到你家目录下的文件。Ubuntu 默认允许本机 `127.0.0.1` 用密码（`scram-sha-256`）连接，无需修改 `pg_hba.conf`。`01_schema.sql` 可以重复执行，已存在的表和索引会被跳过。

**升级已有数据库：** 用旧版本 `01_schema.sql` 建的库，按顺序执行 `sql/02_agent_stop.sql`（终止 Agent）、`sql/03_agent_model_config.sql`（模型配置）、`sql/04_account_linking.sql`（账号绑定）和 `sql/05_agent_hosts.sql`（多主机，已有 Agent 归入主机 `local`）。这些脚本都可以重复执行。

### 3. 运行用户、Podman 与镜像

```bash
sudo useradd -m -s /bin/bash hermesmgmt
grep hermesmgmt /etc/subuid /etc/subgid        # 应各有一行；没有则执行 sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 hermesmgmt
sudo loginctl enable-linger hermesmgmt         # 未登录时也保留该用户的 systemd 实例和容器

sudo -iu hermesmgmt
export XDG_RUNTIME_DIR=/run/user/$(id -u)       # 通过 sudo 切换的用户没有这个变量，systemctl --user 需要它
systemctl --user enable --now podman.socket     # 后端通过这个 socket 管理容器
systemctl --user enable podman-restart.service  # 主机重启后，自动拉起 restart=always 的容器
podman pull docker.io/nousresearch/hermes-agent:latest
podman run --rm docker.io/library/alpine:latest echo ok   # 确认无 root 容器能正常运行
```

**检查 CPU 限制能否生效：** 每个 Agent 容器都设置了 CPU、内存和进程数上限。无 root 容器要使用这些限制，systemd 必须把对应的 cgroup 控制器委派给该用户。运行：

```bash
cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers
```

如果输出中没有 `cpu`，用有 sudo 权限的账户执行以下命令，然后重新登录 `hermesmgmt`：

```bash
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf
sudo systemctl daemon-reload
```

如果 `podman run` 报错与 user namespace 有关，检查 `sysctl kernel.apparmor_restrict_unprivileged_userns`。Ubuntu 24.04 默认限制非特权用户命名空间，`podman` 软件包自带的 AppArmor 配置文件会放行 Podman；只有在该配置文件缺失或被修改时，才会出现这个错误。

**镜像名必须带仓库地址**，例如 `docker.io/...` 或 `localhost/...`。Ubuntu 的 Podman 默认不配置短名称的搜索仓库，后端启动时会检查 `HERMES_AGENT_IMAGE`。也可以从本机源码构建镜像：`podman build -t localhost/hermes-agent:latest ~/.hermes/hermes-agent`，然后设置 `HERMES_AGENT_IMAGE=localhost/hermes-agent:latest`。

**Agent 需要模型凭据才能回答，有两种方式：**

- **每个 Agent 单独配置（推荐）：** 用户在创建 Agent 时，或在 Agent 页面右上角的“模型配置”中，填写兼容 OpenAI 接口的 API 地址、模型名称和访问 Token，见下文“后端大模型配置”。
- **平台统一配置：** 创建 `Server/agent.env`，写入模型服务的密钥，例如 `OPENROUTER_API_KEY=...`，再在 `.env` 中设置 `AGENT_ENV_FILE=agent.env`。所有 Agent 都会拿到这组变量；单独配置了模型的 Agent 以自己的配置为准。

注意：Agent 能在容器中执行命令，**用户可以读出注入其容器的任何密钥**。用户填写的是自己的 Token，这一点无妨；但不要把平台的总密钥放进 `agent.env`，应为每个用户分配独立且限额的密钥，或接入一个按用户计量的模型网关。

### 4. 后端

以 `hermesmgmt` 用户执行：

```bash
cd ~/multiusermgmt/Server
python3 -m venv .venv                       # Ubuntu 24.04 的 python3 即 3.12
.venv/bin/pip install -r requirements.txt
cp .env.example .env    # 至少填写 DATABASE_URL、JWT_SECRET、MODEL_CONFIG_KEY、PUBLIC_BASE_URL
.venv/bin/python server.py
```

`JWT_SECRET` 可以用 `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'` 生成。`MODEL_CONFIG_KEY` 用于加密 Agent 的模型访问 Token，用 `python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'` 生成。**这个密钥要妥善备份且不能更换**：换掉后，已保存的 Token 都无法解密，用户需要重新填写。`PODMAN_URL` 默认指向当前用户的 Podman socket（`unix:///run/user/<uid>/podman/podman.sock`），无需配置。不配置 SMTP 时，注册验证码会写入服务日志，只适合开发环境。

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
- **`TLS_MODE=files`：** 使用自己管理的证书，设置 `TLS_CERT_FILE`（完整证书链）和 `TLS_KEY_FILE`。服务每小时检查一次文件，文件更新后自动加载。
- **端口：** 开启 TLS 后，HTTPS 默认监听 443（`PORT`），同时在 80（`HTTP_PORT`）把所有 HTTP 请求 308 重定向到 `PUBLIC_BASE_URL`。在 `files` 模式下，设置 `HTTP_PORT=0` 可以关闭 80 端口。所有响应都带 `Strict-Transport-Security` 头。
- **对话流式输出：** 没有代理缓冲，命令输出逐行到达浏览器，无需额外配置。

**允许非 root 用户监听 80 和 443：** 服务以普通用户 `hermesmgmt` 的 systemd 用户服务运行，默认无权绑定 1024 以下的端口。用有 sudo 权限的账户执行一次：

```bash
echo 'net.ipv4.ip_unprivileged_port_start=80' | sudo tee /etc/sysctl.d/50-hermes-mum-ports.conf
sudo sysctl --system
```

这项设置对本机所有用户生效，包括无 root 的 Agent 容器；本服务创建的容器不发布任何端口，不受影响。防火墙需放行 80 和 443。

**中国大陆服务器：** 云厂商通常要求域名完成 ICP 备案后才放行 80 和 443 端口，微信开放平台也要求回调域名已备案。

**仍想用自己的反向代理：** 保持 `TLS_MODE=off`，设置 `HOST=127.0.0.1`，由代理转发到 `PORT`（默认 8080）。代理必须对 `/api/agents/` 关闭响应缓冲（nginx 为 `proxy_buffering off;`），并传递 `X-Forwarded-For` 和 `X-Forwarded-Proto`。

### 6. 微信与 QQ 登录

| 登录方式 | 在平台上的配置 | `.env` |
|---|---|---|
| 微信扫码（电脑浏览器） | 微信开放平台“网站应用”，授权回调域填写 `agents.example.com` | `WECHAT_APP_ID`、`WECHAT_APP_SECRET` |
| 微信内打开页面（可选） | 已认证服务号的“网页授权域名”填写同一域名 | `WECHAT_MP_APP_ID`、`WECHAT_MP_APP_SECRET` |
| QQ | QQ 互联网站应用，回调地址 `https://agents.example.com/api/auth/sso/qq/callback` | `QQ_APP_ID`、`QQ_APP_KEY` |

微信网站应用的回调地址是 `https://agents.example.com/api/auth/sso/wechat/callback`，服务号网页授权使用同一个地址。

未配置的登录方式，在登录页显示为不可点击。服务端在回调中用第三方访问令牌换取用户的 openid、unionid、昵称和头像，然后签发本系统自己的登录状态。**第三方访问令牌不会写入数据库**，用户在本系统中的权限只由本系统的会话决定。

- **注册：** 第一次用微信或 QQ 登录时，系统自动创建账户，并发放注册赠送额度，无需填写邮箱。
- **同一个人只有一个账户：** 网站应用与服务号绑定在同一个微信开放平台账号下时，系统按 unionid 识别同一个微信用户：电脑扫码和微信内打开，进入的是同一个账户。如果开放平台是后来才绑定的，以前按 openid 登录的用户在下次登录时自动转为按 unionid 识别，仍进入原来的账户。QQ 互联申请了 unionid 权限时，处理方式相同。
- **账号绑定（在“账户信息”页面）：**
  - 邮箱账户可以绑定微信和 QQ，之后用任一方式登录，进入的都是同一个账户。
  - 用微信或 QQ 注册的账户可以绑定邮箱并设置密码，需要输入发到该邮箱的验证码。如果该邮箱只有一个未完成验证的注册，验证成功后该注册被取消，邮箱归当前账户。
  - 可以解绑微信或 QQ，但必须保留至少一种登录方式：没有绑定邮箱密码时，不能解绑最后一个第三方账号。
  - 一个微信或 QQ 账号只能属于一个账户。如果它已经登录过另一个账户，绑定会被拒绝，页面提示先在那个账户里解绑。系统不自动合并两个已有的账户，因为两边可能都有 Agent 和余额。

### 7. 多台主机（可选）

一台主机放不下所有 Agent 时，可以加入更多主机。服务只部署在一台机器上，其他主机只需要运行 Podman；服务通过 SSH 隧道使用它们的无 root Podman socket，**不在网络上开放 Podman 接口**。

**原理：** 创建 Agent 时，服务在同一个数据库事务中为它选择主机：跳过“排空”状态的主机、最近一次检查不可达的主机和已满的主机，在其余主机中选负载比例（运行中的 Agent 数 ÷ `max_agents`）最低的一台；负载相同时按配置文件中的顺序。选择过程持有全局锁，多个服务进程同时创建也不会超额。所有主机都不可用时，接口返回 503 且不扣费。Agent 的数据卷在所在主机上，**之后一直留在该主机**。服务每 30 秒检查一次各主机能否连通；一台主机不可达时，只影响该主机上的 Agent：列表中它们的容器状态显示为未知，对话返回“运行时暂时不可用”，其他主机上的 Agent 照常工作。同一用户的多个 Agent 可能分布在不同主机上，一台主机故障不会让该用户的所有 Agent 同时停止。

**加入一台新主机（以 `node-2` 为例）：**

1. 在新主机上完成第 1 步（只需 `podman uidmap slirp4netns dbus-user-session`）和第 3 步：创建 `hermesmgmt` 用户、开启 linger、启用 `podman.socket` 和 `podman-restart.service`、拉取镜像、检查 cgroup 委派。记下该用户的 uid（`id -u hermesmgmt`）。
2. 在运行服务的机器上，以 `hermesmgmt` 用户生成专用密钥，并信任新主机：

   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/hermes_nodes -N ''
   ssh-copy-id -i ~/.ssh/hermes_nodes.pub hermesmgmt@10.0.0.12
   ssh -i ~/.ssh/hermes_nodes hermesmgmt@10.0.0.12 true   # 核对并接受主机指纹，写入 known_hosts
   ```

   服务连接时要求主机指纹已在 `known_hosts` 中，未知或变化的指纹会被拒绝，以防中间人攻击。可选加固：在新主机 `authorized_keys` 中这把公钥的行首加上 `restrict,port-forwarding`，只允许转发；修改后用下面的 `python hosts.py` 确认仍能连通。
3. 把 `Server/hosts.example.json` 复制为 `Server/hosts.json` 并修改，然后在 `.env` 中设置 `AGENT_HOSTS_FILE=hosts.json`：

   | 字段 | 说明 |
   |---|---|
   | `name` | 主机名，小写字母、数字和 `-`。**原来那台主机必须命名为 `local`**：升级前创建的 Agent 都记在 `local` 下 |
   | `podman_url` | 本机为 `unix:///run/user/<uid>/podman/podman.sock`；其他主机为 `ssh://hermesmgmt@<地址>[:端口]/run/user/<uid>/podman/podman.sock` |
   | `max_agents` | 这台主机最多放多少个运行中的 Agent。可按 (内存 − 2 GB) ÷ `AGENT_MEMORY_LIMIT` 估算，并参考 CPU 核数与 `AGENT_CPUS`。有多台主机时必填 |
   | `identity` | SSH 私钥路径（可选；默认使用 `~/.ssh` 中的密钥） |
   | `draining` | 设为 `true` 后，该主机不再接收新 Agent，已有 Agent 照常运行。用于准备下线或维护 |

4. 重启服务，然后运行 `.venv/bin/python hosts.py`，确认每台主机显示 `ok`，并查看各主机上运行中的 Agent 数和上限。

**目前没有自动迁移：** 一台主机永久下线时，它上面的 Agent 需要手动迁移：用 `podman volume export` / `podman volume import` 搬运数据卷，再修改数据库中该 Agent 的 `host`，并在新主机上创建容器。没有共享存储，一台主机故障时，这台主机上的 Agent 要等主机恢复后才能继续使用。

## 功能与接口

| 页面功能 | 接口 |
|---|---|
| 邮箱注册 → 输入验证码 → 自动登录 | `POST /api/auth/register`，`POST /api/auth/verify-email`，`POST /api/auth/resend-code` |
| 邮箱密码登录 | `POST /api/auth/login`（连续 5 次密码错误后锁定 15 分钟） |
| 微信 / QQ 登录（首次登录即注册） | `GET /api/auth/sso/{wechat\|qq}/start` → 第三方授权 → `GET /api/auth/sso/{provider}/callback` |
| 绑定微信 / QQ、解绑 | `POST /api/account/identities/{wechat\|qq}/link` 返回授权地址 → 第三方授权 → 回调后返回账户页；`DELETE /api/account/identities/{id}` |
| 微信 / QQ 账户绑定邮箱和密码 | `POST /api/account/email` 发送验证码，`POST /api/account/email/verify` 确认 |
| 刷新页面后保持登录、退出 | `POST /api/auth/refresh`，`POST /api/auth/logout` |
| 创建新 Agent | `POST /api/agents` 返回 202，页面轮询 `GET /api/agents/{id}` 直到状态为 `running` |
| 我的 Agent 列表 | `GET /api/agents`：数据库中的 Agent，加上 Podman 中按所有者标签查询到的实时容器状态 |
| 与 Agent 对话 | `GET /api/agents/{id}/messages` 读取历史；`POST /api/agents/{id}/messages` 以 NDJSON 流式返回输出 |
| 终止 Agent（详情页右上角，需确认） | `POST /api/agents/{id}/stop` |
| 配置后端大模型（创建页可选；详情页右上角“模型配置”） | `POST /api/agents` 的 `model_config` 字段；`GET`、`PUT`、`DELETE /api/agents/{id}/model-config` |
| 平台容量 | 所有主机都已满、排空或不可达时，`POST /api/agents` 返回 503（`no_capacity`），不扣费 |
| 账户信息 | `GET /api/account`（用户 ID、邮箱、余额、登录方式），`GET /api/account/billing`（账单分页） |

服务启动后，可在 `/api/docs` 查看自动生成的接口文档。

**对话的执行方式：** 每条输入通过 `podman exec` 在该 Agent 的容器里运行：

```text
hermes chat -Q --continue=web-console --create-if-missing --query=<用户输入>
```

容器中常驻的 `hermes gateway run` 负责保持会话，所有输入都进入名为 `web-console` 的同一个 Hermes 会话，所以 Agent 记得之前的对话。参数以列表形式传递，不经过 shell 解析；用户输入即使以 `-` 开头，也不会被当成命令行选项。同一个 Agent 同时只执行一条命令，即使部署了多个服务进程也是如此。

**后端大模型配置：** 每个 Agent 可以单独指定一个兼容 OpenAI 接口的模型服务，例如 `https://api.example.com/v1`，加上模型名称和访问 Token，保存在 `agent_model_configs` 表中。

- **模型名称必填。** Hermes 镜像默认的模型名是 `anthropic/claude-opus-4.6`，发给其他服务通常会报错。本地模型服务不需要鉴权时，Token 可以留空。
- **Token 只写不读。** Token 用 `MODEL_CONFIG_KEY` 加密，并与所属 Agent 的 ID 绑定：密文复制到别的 Agent 上无法解密。所有接口和页面只返回 Token 的末四位；修改配置时 Token 留空，会保留原来的 Token。
- **如何交给 Hermes：** 容器启动时，配置以环境变量的形式传入（`MUM_MODEL_BASE_URL`、`MUM_MODEL_NAME`、`CUSTOM_BASE_URL`，以及配对的 `OPENAI_BASE_URL` 与 `OPENAI_API_KEY`）。容器的启动脚本先运行 `hermes config set`，把 `model.provider` 设为 `custom`，写入 `model.base_url` 和 `model.default`，再启动 `hermes gateway run`。之所以不能只设置环境变量：镜像首次启动生成的 `config.yaml` 自带 `provider: auto` 和 OpenRouter 的地址，Hermes 以配置文件为准。Token 与 `OPENAI_BASE_URL` 配对后，Hermes 只会把它发往这个地址的同一个协议、主机和端口。清除配置后，启动脚本把这三项恢复为 Hermes 的默认值；用户自己在容器里手动改过的模型配置不受影响。
- **修改配置会重建容器。** 容器的环境变量只能在创建时设定，所以保存配置时会用新的环境变量建一个容器，替换旧容器。数据卷保留，记忆和对话记录不受影响。顺序是：先建好新容器，再停止并删除旧容器，最后把新容器改成原来的名字并启动；新容器创建失败时，原来的 Agent 不受影响。替换期间这个 Agent 不接受新命令。如果连不上 Podman，配置照样保存，接口返回 `applied: false`，页面提示稍后重新保存。已终止的 Agent 不能修改配置。

**终止 Agent：** 先把数据库中的状态改为 `stopped`，此后不能再开始新命令；再停止容器。正在执行的命令会被中断。容器、数据卷和对话记录都会保留，页面上的对话窗口变为只读。已终止的 Agent 不占用数量上限，但也不能重新启动，已扣除的创建费用不退还。如果当时连不上 Podman，接口返回 503，状态恢复为运行中。

**主机重启后，已终止的 Agent 不会恢复运行。** 容器创建时的重启策略是 `always`。终止时，后端先尝试把它改为 `no`，Podman 5 支持这一操作。Ubuntu 24.04 的 Podman 4.9 不能修改已有容器的重启策略，所以开机时 `podman-restart.service` 仍会拉起这些容器；后端每次启动都会查出数据库中已终止、却又在运行的容器，再停止一次。因此，systemd 单元要排在 `podman-restart.service` 之后启动。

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
- **密码与验证码：** 密码使用 scrypt 加盐哈希。验证码使用带服务端密钥的 HMAC 存储，最多允许 5 次尝试。注册时设置的密码与验证码绑定：别人用同一个邮箱重复注册，**不能**把账户密码替换成自己的。
- **第三方登录：** 一次性 `state` 同时存入数据库和浏览器 Cookie，回调时双重比对，防止攻击者把受害者登录到攻击者的账户。QQ 回调还会校验令牌确实签发给本应用。绑定用的 `state` 记录发起绑定的用户，且只能在发起绑定的浏览器中完成：绑定链接泄露给别人，也无法借此登录该账户。
- **HTTPS：** 内置 HTTPS 只允许 TLS 1.2 及以上版本。80 端口的重定向目标固定为 `PUBLIC_BASE_URL`，不使用请求中的 Host 头，不会被利用为开放重定向。
- **用户隔离：** 每个 Agent 接口都先确认该 Agent 属于当前用户，否则返回 404，不暴露别人的 Agent 是否存在。容器带有 `io.hermes.multiusermgmt.owner` 标签，并限制内存、CPU 和进程数，同时设置 `no-new-privileges`。
- **模型 Token：** 数据库中只存密文，加密方式为 AES-256-GCM；密钥 `MODEL_CONFIG_KEY` 只存在服务端配置中，接口不返回 Token 原文。
- **页面：** 内容安全策略只允许加载同源脚本；所有用户数据都以文本节点插入页面，不使用 `innerHTML`。所有前端文件都带 `Cache-Control: no-cache`，每次打开都会向服务器校验，部署后不会出现新旧脚本混用。

## 测试

```bash
cd Server
python3 -m venv .venv-test && .venv-test/bin/pip install -r requirements-dev.txt   # 需要 Python 3.11 或 3.12
.venv-test/bin/python -m pytest -q tests
```

测试用 `pgserver` 在临时目录启动 PostgreSQL，并加载 `sql/01_schema.sql`。它的预编译包只支持 Python 3.11 和 3.12。测试覆盖：邮箱注册、登录、刷新和退出；重复注册不能篡改密码；登录锁定；Agent 创建、列表、流式对话、历史记录和扣费；终止 Agent（拒绝新命令、保留记录、释放数量上限、运行时不可用时回滚、先取消重启策略再停止、Podman 拒绝修改策略时仍停止、服务重启后再次停止复活的容器）；镜像名必须带仓库地址；模型配置（创建时传入容器、Token 不出现在任何接口响应和数据库明文中、修改时替换容器、不填 Token 时保留原值、其他用户无权访问、地址校验、Podman 不可用时配置仍保存、已终止的 Agent 拒绝修改）；加密密文与 Agent 和密钥绑定；容器启动脚本（用真实 `sh` 运行：写入与恢复 Hermes 配置、模型名中的 shell 语法不会被执行）；容器替换先建新再删旧、建新失败时不动旧容器；创建失败退款；数量上限和余额不足时整笔回滚；跨用户访问；QQ 登录与伪造 state；微信扫码与微信内登录按 unionid 进入同一账户、unionid 首次出现时保留原账户、授权码被拒；绑定与解绑 QQ、已被其他账户使用时拒绝绑定、泄露的绑定链接不能用于登录、不能解绑唯一登录方式、QQ 账户绑定邮箱后用邮箱登录；HTTPS 配置校验、80 端口的 ACME 应答与重定向；多主机（新 Agent 放到负载最低的主机、平局按配置顺序、全满时 503 且不扣费、终止后释放名额、跳过排空和不可达的主机、一台主机不可达只影响它上面的 Agent、主机配置文件校验，以及经 SSH 隧道访问远程 Podman：用一个真正转发 Unix socket 的替身 `ssh` 验证参数、复用连接、隧道断开后重连、主机指纹验证失败时立即报错）；Podman 输出流的拆分和退出码读取。

内置 HTTPS 的 ACME 流程另外用 Let's Encrypt 的测试 CA [Pebble](https://github.com/letsencrypt/pebble) 在本机完整运行过：申请证书、HTTP-01 验证、以 TLS 1.3 提供服务、80 端口重定向、续期后不重启即换上新证书、Ctrl+C 后两个端口都正常关闭。这项验证需要下载 Pebble，不在 pytest 测试中。

## 尚未在真实环境验证

- **Podman：** 测试使用了替身，未在 Ubuntu 上实际创建过容器。代码按 podman-py 5.8 的接口编写；Podman 4.9 服务端接受 podman-py 5.x 请求路径中的 API 版本号，但个别接口参数（如拉取镜像时的 `policy`）没有在 4.9 上实际验证。
- **微信与 QQ：** 按官方 OAuth 接口实现，微信和 QQ 的流程（含账号绑定）都用模拟接口测试过；尚未用真实的 AppID 走完整个流程。
- **内置 HTTPS：** 已用 Pebble 验证 ACME 流程，尚未向正式的 Let's Encrypt 申请过证书。
- **多主机：** 调度和 SSH 隧道已测试（隧道测试使用替身 `ssh`；`hosts.py` 已用真实的 OpenSSH 客户端确认连接失败时的报错），尚未连接过真实的远程 Podman 主机。
- **模型配置在官方镜像中的实际效果：** 启动脚本已在本机 `sh` 上验证过调用的命令和参数，但 `hermes config set model.provider custom` 等命令尚未在官方镜像中实际运行，也未确认 Hermes 网关会用它们请求你的模型服务。部署后，建议创建一个配置了模型的 Agent，确认它能正常回答。
- **Hermes 命令：** `hermes chat -Q --continue=<名称> --create-if-missing` 依据 Hermes 源码中的参数定义编写，未在官方镜像内实际执行。如果新会话需要先完成模型配置（`hermes setup`），第一条消息会返回相应提示。
- **未实现：** 重新启动已终止的 Agent，删除 Agent 及其数据卷，充值，合并两个都已存在的账户（可以改用账号绑定），修改已绑定的邮箱，在主机之间迁移 Agent，管理后台。
- **中断执行：** 用户关闭页面时，容器中正在执行的命令不会被终止，会一直运行到结束或超时（`AGENT_EXEC_TIMEOUT_SECONDS`）。
