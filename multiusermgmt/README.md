# Hermes 多用户 Agent 平台（multiusermgmt）

用户用邮箱注册，或用微信、QQ 登录。每个用户可以创建自己的 Hermes Agent：系统为每个 Agent 启动一个常驻的 Podman 容器，用户在浏览器里的命令行窗口与它对话，并查看账户余额和账单。

```text
浏览器 / 手机 PWA (Client/)
  │  同源 HTTPS：页面、/api、SSO 回调
  ▼
FastAPI + uvicorn (Server/server.py)
  ├─ 注册与登录：邮箱验证码、微信、QQ ──→ 腾讯开放平台接口（仅在登录回调中调用）
  ├─ Agent 管理与对话 ──→ Podman API socket（podman-py）
  │                         └─ 每个 Agent 一个容器：hermes gateway run + 数据卷 /opt/data
  └─ 用户、会话、Agent、消息、余额与账单 ──→ PostgreSQL
```

## 目录

| 路径 | 内容 |
|---|---|
| `Server/server.py` | 应用入口：组装 API 路由、静态页面、安全响应头，启动 uvicorn |
| `Server/auth_routes.py` | 邮箱注册、验证码确认、密码登录、刷新登录状态、退出 |
| `Server/sso.py` | 微信（网站扫码和公众号网页授权）与 QQ 互联的 OAuth 2.0 授权码流程 |
| `Server/agents_routes.py` | 创建 Agent、列出当前用户的容器、对话历史、流式执行命令 |
| `Server/agent_runtime.py` | Podman 操作：拉取镜像、创建容器和数据卷、启动、按标签查询、流式 `exec` |
| `Server/account_routes.py`、`billing.py` | 账户信息、余额、账单流水（余额变动与账单记录在同一事务中写入） |
| `Server/model_config.py`、`secretbox.py` | 每个 Agent 的后端大模型配置：读写数据库，访问 Token 用 AES-256-GCM 加密保存 |
| `Server/sql/` | 建库脚本 `00_create_database.sql`，表结构 `01_schema.sql`，旧版本数据库的升级脚本 `02_agent_stop.sql`、`03_agent_model_config.sql` |
| `Server/tests/` | 后端测试：使用真实 PostgreSQL，Podman、SMTP 和 QQ 接口用替身代替 |
| `Client/` | 无需构建的 HTML5 + JavaScript 模块、样式、PWA 清单、Service Worker 和图标 |

## 部署到 Ubuntu

**支持 Ubuntu 24.04 LTS 及更新版本。** 24.04 自带 Python 3.12、PostgreSQL 16 和 Podman 4.9.3，满足全部依赖。Ubuntu 22.04 自带的 Python 3.10 和 Podman 3.4 版本过低，不受支持。

以下示例用专门的系统用户 `hermesmgmt` 运行服务，并使用**无 root 权限的 Podman**，用户在 Agent 中执行的命令不会以宿主机 root 身份运行。示例假设项目位于 `/home/hermesmgmt/multiusermgmt`。

### 1. 安装系统软件包

```bash
sudo apt update
sudo apt install -y postgresql podman uidmap slirp4netns dbus-user-session python3-venv nginx
```

`uidmap`、`slirp4netns` 和 `dbus-user-session` 是无 root Podman 和 `systemctl --user` 需要的组件。

### 2. PostgreSQL

```bash
sudo -u postgres psql -v app_password='换成强密码' < Server/sql/00_create_database.sql
psql "postgresql://hermes_mum:换成强密码@127.0.0.1:5432/hermes_multiuser" -f Server/sql/01_schema.sql
```

建库脚本通过标准输入传入，而不是 `-f`。原因是 Ubuntu 的家目录权限默认为 750，`postgres` 用户读不到你家目录下的文件。Ubuntu 默认允许本机 `127.0.0.1` 用密码（`scram-sha-256`）连接，无需修改 `pg_hba.conf`。`01_schema.sql` 可以重复执行，已存在的表和索引会被跳过。

**升级已有数据库：** 用旧版本 `01_schema.sql` 建的库，按顺序执行 `sql/02_agent_stop.sql`（终止 Agent）和 `sql/03_agent_model_config.sql`（模型配置）。两个脚本都可以重复执行。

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

### 5. HTTPS 反向代理

微信、QQ 登录和 PWA 安装都要求 HTTPS（`localhost` 调试除外）。下面是 nginx 示例，放在 `/etc/nginx/sites-available/hermes-mum`，再链接到 `sites-enabled/`，执行 `sudo nginx -t && sudo systemctl reload nginx`。证书可以用 `certbot --nginx` 申请。**对话接口逐行流式返回，必须关闭代理缓冲**，否则用户要等命令全部结束才能看到输出：

```nginx
server {
    listen 443 ssl http2;
    server_name agents.example.com;
    # ssl_certificate / ssl_certificate_key ...

    location /api/agents/ {
        proxy_pass http://127.0.0.1:8080;
        proxy_buffering off;
        proxy_read_timeout 1000s;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }
}
```

同时将 `.env` 设置为 `PUBLIC_BASE_URL=https://agents.example.com`，并把服务绑定到本机：`HOST=127.0.0.1`。

### 6. 微信与 QQ 登录

| 登录方式 | 在平台上的配置 | `.env` |
|---|---|---|
| 微信扫码（电脑浏览器） | 微信开放平台“网站应用”，授权回调域填写 `agents.example.com` | `WECHAT_APP_ID`、`WECHAT_APP_SECRET` |
| 微信内打开页面（可选） | 已认证服务号的“网页授权域名”填写同一域名 | `WECHAT_MP_APP_ID`、`WECHAT_MP_APP_SECRET` |
| QQ | QQ 互联网站应用，回调地址 `https://agents.example.com/api/auth/sso/qq/callback` | `QQ_APP_ID`、`QQ_APP_KEY` |

未配置的登录方式，在登录页显示为不可点击。服务端在回调中用第三方访问令牌换取用户的 openid、unionid、昵称和头像，然后签发本系统自己的登录状态。**第三方访问令牌不会写入数据库**，用户在本系统中的权限只由本系统的会话决定。网站应用与服务号属于同一开放平台主体时，系统按 unionid 识别同一个微信用户。

## 功能与接口

| 页面功能 | 接口 |
|---|---|
| 邮箱注册 → 输入验证码 → 自动登录 | `POST /api/auth/register`，`POST /api/auth/verify-email`，`POST /api/auth/resend-code` |
| 邮箱密码登录 | `POST /api/auth/login`（连续 5 次密码错误后锁定 15 分钟） |
| 微信 / QQ 登录 | `GET /api/auth/sso/{wechat\|qq}/start` → 第三方授权 → `GET /api/auth/sso/{provider}/callback` |
| 刷新页面后保持登录、退出 | `POST /api/auth/refresh`，`POST /api/auth/logout` |
| 创建新 Agent | `POST /api/agents` 返回 202，页面轮询 `GET /api/agents/{id}` 直到状态为 `running` |
| 我的 Agent 列表 | `GET /api/agents`：数据库中的 Agent，加上 Podman 中按所有者标签查询到的实时容器状态 |
| 与 Agent 对话 | `GET /api/agents/{id}/messages` 读取历史；`POST /api/agents/{id}/messages` 以 NDJSON 流式返回输出 |
| 终止 Agent（详情页右上角，需确认） | `POST /api/agents/{id}/stop` |
| 配置后端大模型（创建页可选；详情页右上角“模型配置”） | `POST /api/agents` 的 `model_config` 字段；`GET`、`PUT`、`DELETE /api/agents/{id}/model-config` |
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
- **第三方登录：** 一次性 `state` 同时存入数据库和浏览器 Cookie，回调时双重比对，防止攻击者把受害者登录到攻击者的账户。QQ 回调还会校验令牌确实签发给本应用。
- **用户隔离：** 每个 Agent 接口都先确认该 Agent 属于当前用户，否则返回 404，不暴露别人的 Agent 是否存在。容器带有 `io.hermes.multiusermgmt.owner` 标签，并限制内存、CPU 和进程数，同时设置 `no-new-privileges`。
- **模型 Token：** 数据库中只存密文，加密方式为 AES-256-GCM；密钥 `MODEL_CONFIG_KEY` 只存在服务端配置中，接口不返回 Token 原文。
- **页面：** 内容安全策略只允许加载同源脚本；所有用户数据都以文本节点插入页面，不使用 `innerHTML`。所有前端文件都带 `Cache-Control: no-cache`，每次打开都会向服务器校验，部署后不会出现新旧脚本混用。

## 测试

```bash
cd Server
python3 -m venv .venv-test && .venv-test/bin/pip install -r requirements-dev.txt   # 需要 Python 3.11 或 3.12
.venv-test/bin/python -m pytest -q tests
```

测试用 `pgserver` 在临时目录启动 PostgreSQL，并加载 `sql/01_schema.sql`。它的预编译包只支持 Python 3.11 和 3.12。测试覆盖：邮箱注册、登录、刷新和退出；重复注册不能篡改密码；登录锁定；Agent 创建、列表、流式对话、历史记录和扣费；终止 Agent（拒绝新命令、保留记录、释放数量上限、运行时不可用时回滚、先取消重启策略再停止、Podman 拒绝修改策略时仍停止、服务重启后再次停止复活的容器）；镜像名必须带仓库地址；模型配置（创建时传入容器、Token 不出现在任何接口响应和数据库明文中、修改时替换容器、不填 Token 时保留原值、其他用户无权访问、地址校验、Podman 不可用时配置仍保存、已终止的 Agent 拒绝修改）；加密密文与 Agent 和密钥绑定；容器启动脚本（用真实 `sh` 运行：写入与恢复 Hermes 配置、模型名中的 shell 语法不会被执行）；容器替换先建新再删旧、建新失败时不动旧容器；创建失败退款；数量上限和余额不足时整笔回滚；跨用户访问；QQ 登录与伪造 state；Podman 输出流的拆分和退出码读取。

## 尚未在真实环境验证

- **Podman：** 测试使用了替身，未在 Ubuntu 上实际创建过容器。代码按 podman-py 5.8 的接口编写；Podman 4.9 服务端接受 podman-py 5.x 请求路径中的 API 版本号，但个别接口参数（如拉取镜像时的 `policy`）没有在 4.9 上实际验证。
- **微信与 QQ：** 按官方 OAuth 接口实现，QQ 流程用模拟接口测试过；尚未用真实的 AppID 走完整个流程。
- **模型配置在官方镜像中的实际效果：** 启动脚本已在本机 `sh` 上验证过调用的命令和参数，但 `hermes config set model.provider custom` 等命令尚未在官方镜像中实际运行，也未确认 Hermes 网关会用它们请求你的模型服务。部署后，建议创建一个配置了模型的 Agent，确认它能正常回答。
- **Hermes 命令：** `hermes chat -Q --continue=<名称> --create-if-missing` 依据 Hermes 源码中的参数定义编写，未在官方镜像内实际执行。如果新会话需要先完成模型配置（`hermes setup`），第一条消息会返回相应提示。
- **未实现：** 重新启动已终止的 Agent，删除 Agent 及其数据卷，充值，第三方账号与邮箱账号的合并，管理后台。
- **中断执行：** 用户关闭页面时，容器中正在执行的命令不会被终止，会一直运行到结束或超时（`AGENT_EXEC_TIMEOUT_SECONDS`）。
