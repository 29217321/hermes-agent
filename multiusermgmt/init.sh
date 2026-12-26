#!/usr/bin/env bash
# shellcheck disable=SC2329  # the step functions run through fix "$@"
# Sets up and checks the hosts of the multiusermgmt service: see ./init.sh --help (usage below). Each
# command runs only its own steps; every step checks first and changes only what is missing.
set -Eeuo pipefail

storage_usage() {
  cat <<'EOF'
  --data-root <DIR>：可选，仅限初始化、--check 或 --enable-quota。
    1. 本机规范绝对路径，不能为 /。默认读本机 AGENT_DATA_ROOT，首次为 /srv/tanggou-agents/data。
    2. 初始化和已有分区配额配置成功后保存目录；检查只核对。已有用户数据时不支持切换。
  --enable-quota [USER_GiB]：可选命令，使用已有 ext4 分区，不格式化，总容量由分区决定。
    1. 每用户额度为 1–65536 GiB 的整数，默认沿用配置，首次 5 GiB。
    2. 未指定或保存独立目录时，交互选择已挂载的安全分区、目录名（默认 tanggou-agents）
       和额度，输入 ENABLE 确认。非交互时请用 --data-root 指定服务用户拥有的已有目录。
    3. 可能更新 fstab，不自动重启机器；挂载就绪后安装下述隔离单元。
  --enable-loop-quota [TOTAL_GiB [USER_GiB]]：可选命令，预留 ext4 回环镜像并更新 fstab。
    1. 第一个值为总容量，第二个为每用户额度；默认沿用已有值，首次分别为 50、5 GiB。
    2. 均为整数，1 ≤ USER_GiB < TOTAL_GiB ≤ 65536。固定使用 /srv/tanggou-agents/data，
       不接受 --data-root，不迁移数据。挂载就绪后安装下述隔离单元。
  两种配额命令均通过 sudo 安装、启用并重启本机 tanggou-isolation.service 和 .socket，
    不启动网站。systemd 以 root 常驻执行配额和网络隔离，开机自启，失败后 3 秒重启。
    服务用户通过 /run/tanggou-isolation.sock（0600）访问，不监听 TCP。
EOF
}

usage() {
  cat <<'EOF'
用法：./init.sh [--role master|slave] [命令] [选项]    <值> 必填，[值] 可省略。
每次最多一条命令。--role 和 --slave 不能重复或混用，仅用于初始化、检查和两种配额命令。
Ubuntu 24.04 及以上版本。用普通服务用户运行，不要用 root 或 sudo 启动脚本。
-h, --help：显示全部帮助；--help hidden 或 --hidden：只看内部参数。帮助不修改系统。
两种角色初始化时，若默认安装目录不存在，自动安装 Hermes；检查和配额命令不安装 Hermes。

--role master（可选，默认角色）
  不带命令：初始化 Master。准备无 root Podman、镜像、存储、隔离、数据库和节点 SSH 密钥，
    保存配置，启动并验证用户端、管理端及已配置的 BackendService。示例：./init.sh --role master
    已有配置时，交互菜单可选：0 保留（默认）、1 添加模型、2 修改模型及 API 密钥、3 修改默认模型。
    检查 sshd、UFW 和非回环监听。默认仅放行 SSH、80/tcp、443/tcp，额外规则仅提醒，不自动删除。
  --check：可选，无参数。检查本机、数据库、SMTP 和已登记从机，可能请求 sudo 或运行临时容器。
    不写配置、不重启服务。示例：./init.sh --role master --check

  本机存储（两种配额命令任选其一，执行前先停止用户端和管理端）
EOF
  storage_usage
  cat <<'EOF'
  示例：./init.sh --role master --enable-quota 5 --data-root /mnt/data

  在 Master 上维护节点和网站（以下命令不带角色参数）
  --add-slave <IP>：可选命令，必须提供从机 IPv4，无默认值。相同 IP 更新原节点，不重复创建。
    1. 通常由 Slave 初始化自动调用。再次登记保留原节点标识、暂停状态和未指定的目录及容量。
    2. 核对从机指纹，通过临时 SSH 隧道检查 Podman、镜像、目录和 Hermes，保存节点清单，
       重启正在运行的用户端和管理端。示例：./init.sh --add-slave 10.79.17.6
    3. 两个服务各自使用已授权的密钥，按需建立并复用到从机的隧道，不依赖登记时的连接。
    以下选项仅用于 --add-slave：
    --slave-uid <UID>：可选，默认当前用户 UID。1–4294967294，定位从机同名用户的 Podman 套接字。
    --ssh-port <PORT>：可选，默认 22。1–65535，指定从机 SSH 端口。
    --slave-hostname <HOSTNAME>：可选，默认按 IP 生成，如 slave-10-79-17-6。用作节点标识，
      1–32 位英文字母、数字或连字符，首位为字母或数字，转小写，不得为 local。
    --slave-data-root <DIR>：可选，默认沿用 Master 的数据目录路径。登记从机规范绝对路径，
      不能为 /，不修改 Master 目录。自动登记时传入从机实际目录。
    --max-agents <N>：可选，默认按内存估算。正整数，限制该从机的活跃安全运行环境数。
  --remove-slave <IP>：可选命令，必须提供从机 IPv4，无默认值。
    1. 仅移除已暂停新用户分配且无关联用户和托管环境的从机，不删除从机文件或撤销 SSH 授权。
    2. 重启正在运行的用户端和管理端。示例：./init.sh --remove-slave 10.79.17.6
  --restart-service <NAME>：可选命令，服务名必填，无默认值。先检查受管环境依赖，再启动或重启并验证指定服务：
    1. Multiusermgmt / hermes-mum / hermes-mum.service：用户端。
    2. ManagementConsole / management-console / management-console.service：管理端。
    3. BackendService / backend-service / backend-service.service：HTTPS 前置服务，需 sudo。
  --set-hermes-dir <DIR>：可选命令，必须提供 Master 上已有的 Hermes 安装目录，无默认值。
    验证并保存本机安装路径，变更后重启运行中的用户端和管理端。已有环境重建前仍使用旧目录。
    不会更新从机；每台 Slave 都必须在相同路径安装相同版本。
  --build-base-image：可选，无参数。只重建并测试 Master 本机的 Podman 基础镜像，
    按需安装 debootstrap。已有环境重建前仍使用旧镜像，不向从机分发镜像。

--role slave（从机角色，可简写为 --slave）
  不带命令：初始化 Slave。准备无 root Podman、镜像、存储、隔离和 SSH，不安装数据库或网站。
    UFW 默认拒绝入站，仅保留 SSH；额外放行规则列出并确认后才删除。Podman 通过 SSH 转发，无需开放 TCP。
    1. 默认核对 Master 指纹，用 root 密码临时登录 Master，获取同名服务用户公钥。
    2. 从机将公钥持久写入服务用户的 authorized_keys，只允许转发，不允许 Shell 登录。
    3. Master 核对从机指纹，按 IP 新增或更新节点并重启运行中的用户端和管理端。登记结束关闭管理员连接，
       不撤销上述公钥授权。示例：./init.sh --role slave --master-ip 10.79.17.47
  --master-ip <IPv4>：每次必需，无默认值，省略时提示输入 Master 的 IPv4 地址。
    初始化和配额命令在从机 Server/.env 设置 PUBLIC_BASE_URL=https://<IPv4>/AgentService。
    --check 只核对。检查和两种配额命令均不登录 Master。
  --master-key <KEY>：可选，仅初始化。默认自动获取；指定时传入带引号的一行 Master 服务用户
    SSH 公钥（Ed25519、ECDSA 或 RSA），只配置从机并打印需在 Master 执行的登记命令。
  --master-key-file <FILE>：可选，仅初始化。读取含上述公钥的本机文件，效果同 --master-key。
    两者互斥，均省略时自动登记。不要提供私钥。
  --check：可选，无参数。检查从机本地 Podman、镜像、存储、隔离、SSH 和 Master 地址，
    可能请求 sudo 或运行临时容器，不写配置、不重启服务。

  本机存储（两种配额命令任选其一）
EOF
  storage_usage
  cat <<'EOF'
  示例：./init.sh --role slave --master-ip 10.79.17.47 --enable-loop-quota 50 5

  在 Slave 上维护本机运行环境（以下命令不带 --role 或 --slave，无需 Master IP）
  --set-hermes-dir <DIR>：可选命令，必须提供从机已有的 Hermes 安装目录，无默认值。
    验证并保存到从机 Server/.env，供从机初始化检查。路径和版本须与 Master 一致。
    不修改 Master 的配置，也不重启 Master 服务。示例：./init.sh --set-hermes-dir /opt/hermes
  --build-base-image：可选，无参数。只重建并测试这台 Slave 的 Podman 基础镜像，
    按需安装 debootstrap。已有环境重建前仍使用旧镜像。示例：./init.sh --build-base-image
  从机不运行网站；节点增删和网站服务重启只能在 Master 上执行。

EOF
  hidden_usage
  echo
  echo "退出码：0 成功，1 失败，2 参数错误，3 待配置（仅 --check）。"
}

hidden_usage() {
  cat <<'EOF'
--hidden（仅显示以下帮助，不是角色。ManagementConsole 在 Master 上直接调用以下参数）
  --configure-node <NAME>：内部命令，节点标识必填，无默认值。local 为主机，其他为已登记从机。
    从标准输入读取 JSON，例如 {"max_agents":5,"draining":false}，两项均必填：
    1. max_agents：1–1000000 的整数，设置活跃环境上限。只有单机时可用 null 表示不限。
    2. draining：true 暂停分配新用户，false 恢复分配；不迁移已有用户。
  --remove-slave <IP> --defer-restart：从机 IPv4 必填，无默认值。按主机删除条件移除清单记录，
    不删除从机文件，不立即重启服务。
  --defer-restart：可选，无参数。仅配合 --configure-node、--remove-slave 或 --add-slave。
    默认保存后重启运行中的用户端和管理端；指定时只保存，待管理员点击“应用配置并重启服务”。
    示例：./init.sh --configure-node local --defer-restart
EOF
}

# ---------------------------------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------------------------------
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVER_DIR="$APP_DIR/Server"
ENV_FILE="$SERVER_DIR/.env"
VENV="$SERVER_DIR/.venv"
UNIT_NAME="hermes-mum.service"
ADMIN_UNIT="management-console.service"
RESTART_UNIT=""
FRONT_DIR="$HOME/BackendService"

MIN_SYSTEMD=249          # cgroup v2 controller delegation to user managers
MIN_PYTHON="3.11"
MIN_PODMAN="4.4"         # --userns=keep-id with ids, restart policies over the API, podman-restart.service
MIN_POSTGRES=13          # gen_random_uuid() without the pgcrypto extension
SUBID_COUNT=65536
DB_NAME_DEFAULT="multiusermgmt"
DB_ROLE_DEFAULT="hermes_mum"
LOOP_ROOT=/srv/tanggou-agents/data
HERMES_DIR_DEFAULT="$HOME/.hermes/hermes-agent"
BASE_IMAGE="localhost/hermes-agent-base:24.04"   # the agents' image, built on every host (no registry needed)
# Everyday tools for the agent's terminal; Hermes itself comes from the mounted host install.
# openssh-client, sshpass: the "连接本地电脑" connector (connectors.py).
BASE_IMAGE_PACKAGES="ca-certificates,curl,git,less,openssh-client,procps,ripgrep,sshpass,tzdata,unzip,xz-utils"

APT_PACKAGES=(
  systemd dbus-user-session                       # user systemd instance + user D-Bus (systemctl --user)
  podman uidmap slirp4netns passt catatonit       # rootless Podman, its user namespaces, networking, --init
  python3 curl ca-certificates quota nftables e2fsprogs util-linux iproute2 openssh-server ufw
)
MASTER_PACKAGES=(postgresql python3-venv python3-pip git openssh-client
                 acl openssl)                     # setfacl and checks for the shared HTTPS certificate
SLAVE_PACKAGES=(openssh-client)
SLAVE_KEY_DEFAULT="$HOME/.ssh/hermes_nodes"       # the master's key for its slaves

# HTTPS: one shared certificate, optionally managed by certbot. BackendService (FRONT_UNIT, a system
# service) serves it on 443 and forwards https://<host>/AgentService/... to this service's PORT, which serves the
# same files (TLS_MODE=files). Port 80 stays free for `certbot renew --standalone`.
TLS_CERT_DEFAULT="/etc/letsencrypt/live/cloudtools.ltd/fullchain.pem"
FRONT_UNIT="backend-service.service"
FRONT_PREFIX="/AgentService"
TLS_HOOK="/etc/letsencrypt/renewal-hooks/deploy/50-hermes-mum-tls.sh"
CERTBOT_CRON="/etc/cron.d/hermes-mum-certbot-renew"

# ---------------------------------------------------------------------------------------------------
# Command line: one command, and only the options that belong to it
# ---------------------------------------------------------------------------------------------------
COMMAND=""
ROLE=""
MASTER_KEY=""
MASTER_KEY_FILE=""
MASTER_IP=""
DATA_ROOT_ARG=""
SLAVE_DATA_ROOT=""
ADD_SLAVE_NAME=""
SL_HOST=""
SL_PORT=""
SL_UID=""
DEFER_RESTART=0
MAX_AGENTS_ARG=""
HERMES_DIR_ARG=""
QUOTA_GIB=""
LOOP_GIB=""
QUOTA_HELPER=/usr/local/libexec/tanggou-isolation.py

usage_error() { echo "init.sh：$1（详见 ./init.sh --help）" >&2; exit 2; }
set_command() {
  [ -z "$COMMAND" ] || usage_error "--$COMMAND 与 --$1 不能同时使用"
  COMMAND="$1"
}

require_value() {
  [[ -n "${2:-}" && "$2" != -* ]] || usage_error "$1 缺少参数值"
}

valid_gib() { [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && (( $1 <= 65536 )); }

valid_host_ip() {
  python3 -I -c 'import ipaddress, sys
try:
    ip = ipaddress.IPv4Address(sys.argv[1])
except ValueError:
    sys.exit(1)
sys.exit(int(ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved))' "$1"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --role|--master-ip|--master-key|--master-key-file|--data-root|--slave-data-root|--max-agents|--set-hermes-dir|--add-slave|--remove-slave|--configure-node|--slave-uid|--ssh-port|--slave-hostname)
      require_value "$1" "${2:-}" ;;
  esac
  case "$1" in
    --check) set_command check ;;
    --restart-service)
      set_command restart-service
      require_value "$1" "${2:-}"
      case "${2,,}" in
        multiusermgmt|hermes-mum|"$UNIT_NAME") RESTART_UNIT="$UNIT_NAME" ;;
        managementconsole|management-console|"$ADMIN_UNIT") RESTART_UNIT="$ADMIN_UNIT" ;;
        backendservice|backend-service|"$FRONT_UNIT") RESTART_UNIT="$FRONT_UNIT" ;;
        *) usage_error "服务名必须是 Multiusermgmt、ManagementConsole 或 BackendService" ;;
      esac
      shift ;;
    --add-slave|--remove-slave)
      set_command "${1#--}"
      valid_host_ip "$2" || usage_error "$1 需要从机 IPv4 地址，例如 10.79.17.6"
      SL_HOST="$2"; shift ;;
    --slave-uid)
      [ -z "$SL_UID" ] || usage_error "--slave-uid 不能重复指定"
      [[ "$2" =~ ^[1-9][0-9]{0,9}$ && "$2" -le 4294967294 ]] || usage_error "从机 UID 无效"
      SL_UID="$2"; shift ;;
    --ssh-port)
      [ -z "$SL_PORT" ] || usage_error "--ssh-port 不能重复指定"
      [[ "$2" =~ ^[1-9][0-9]{0,4}$ && "$2" -le 65535 ]] || usage_error "SSH 端口必须为 1–65535"
      SL_PORT="$2"; shift ;;
    --slave-hostname)
      [ -z "$ADD_SLAVE_NAME" ] || usage_error "--slave-hostname 不能重复指定"
      [[ "${2,,}" =~ ^[a-z0-9][a-z0-9-]{0,31}$ && "${2,,}" != local ]] || usage_error "请提供有效的从机短主机名（1–32 位字母、数字或连字符）"
      ADD_SLAVE_NAME="${2,,}"; shift ;;
    --configure-node)
      set_command "${1#--}"
      [[ "$2" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || usage_error "节点名称无效"
      NODE_NAME="$2"; shift ;;
    --defer-restart)
      [ "$DEFER_RESTART" = 0 ] || usage_error "--defer-restart 不能重复指定"
      DEFER_RESTART=1 ;;
    --set-hermes-dir)
      set_command set-hermes-dir
      HERMES_DIR_ARG="$2"; shift ;;
    --build-base-image) set_command build-base-image ;;
    --enable-quota)
      set_command enable-quota
      if [[ ${2:-} =~ ^[0-9]+$ ]]; then QUOTA_GIB="$2"; shift; fi
      if [[ ${2:-} =~ ^[0-9]+$ ]]; then
        usage_error "--enable-quota 只接受每用户额度；指定镜像总量和每用户额度请用 --enable-loop-quota $QUOTA_GIB $2"
      fi ;;
    --enable-loop-quota)
      set_command enable-loop-quota
      if [[ ${2:-} =~ ^[0-9]+$ ]]; then LOOP_GIB="$2"; shift; fi
      if [[ ${2:-} =~ ^[0-9]+$ ]]; then QUOTA_GIB="$2"; shift; fi ;;
    --role|--slave)
      [ -z "$ROLE" ] || usage_error "--role 或 --slave 不能重复指定"
      if [ "$1" = --slave ]; then ROLE=slave; else ROLE="$2"; shift; fi ;;
    --master-ip)
      [ -z "$MASTER_IP" ] || usage_error "--master-ip 不能重复指定"
      MASTER_IP="$2"; shift ;;
    --master-key|--master-key-file)
      [ -z "$MASTER_KEY$MASTER_KEY_FILE" ] || usage_error "只能提供一份主机公钥"
      if [ "$1" = --master-key ]; then MASTER_KEY="$2"; else MASTER_KEY_FILE="$2"; fi
      shift ;;
    --data-root|--slave-data-root)
      [[ "$2" = /* && "$2" != / && "$2" != *[[:cntrl:]]* && "$2" = "$(realpath -ms -- "$2")" ]] ||
        usage_error "$1 必须使用规范的绝对目录路径，不能为 /"
      if [ "$1" = --data-root ]; then
        [ -z "$DATA_ROOT_ARG" ] || usage_error "--data-root 不能重复指定"
        DATA_ROOT_ARG="$2"
      else
        [ -z "$SLAVE_DATA_ROOT" ] || usage_error "--slave-data-root 不能重复指定"
        SLAVE_DATA_ROOT="$2"
      fi
      shift ;;
    --max-agents)
      [ -z "$MAX_AGENTS_ARG" ] || usage_error "--max-agents 不能重复指定"
      [[ "$2" =~ ^[1-9][0-9]*$ ]] || usage_error "--max-agents 必须为正整数"
      MAX_AGENTS_ARG="$2"; shift ;;
    --hidden) set_command hidden-help ;;
    -h|--help)
      if [ "${2:-}" = hidden ]; then set_command hidden-help; shift; else set_command help; fi ;;
    *) usage_error "未知选项：$1" ;;
  esac
  shift
done
COMMAND="${COMMAND:-setup}"
if [ "$DEFER_RESTART" = 1 ] && [[ ! "$COMMAND" =~ ^(add-slave|configure-node|remove-slave)$ ]]; then
  usage_error "--defer-restart 仅限节点命令"
fi
if [ -n "$ROLE" ] && [[ ! "$COMMAND" =~ ^(setup|check|enable-quota|enable-loop-quota)$ ]]; then
  usage_error "--role 和 --slave 仅用于初始化、--check、--enable-quota 或 --enable-loop-quota"
fi
ROLE="${ROLE:-master}"
case "$ROLE" in master|slave) ;; *) usage_error "--role 必须是 master 或 slave" ;; esac
if [ -n "$MASTER_IP" ] && [ "$ROLE" != slave ]; then usage_error "--master-ip 只能用于从机"; fi
if [ -n "$DATA_ROOT_ARG" ] && [[ ! "$COMMAND" =~ ^(setup|check|enable-quota)$ ]]; then
  usage_error "--data-root 仅用于本机初始化、--check 或 --enable-quota；登记远程目录请用 --slave-data-root"
fi
if [ -n "$SLAVE_DATA_ROOT" ] && [ "$COMMAND" != add-slave ]; then usage_error "--slave-data-root 仅用于 --add-slave"; fi
if [ -n "$MAX_AGENTS_ARG" ] && [ "$COMMAND" != add-slave ]; then usage_error "--max-agents 只能与 --add-slave 配合使用"; fi
if [ -n "$SL_UID$SL_PORT$ADD_SLAVE_NAME" ] && [ "$COMMAND" != add-slave ]; then
  usage_error "--slave-uid、--ssh-port、--slave-hostname 仅用于 --add-slave"
fi
valid_master_key() {
  [[ "$1" != *$'\n'* && "$1" != *$'\r'* && "$1" =~ ^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa)[[:space:]] ]] &&
    ssh-keygen -lf - <<<"$1" >/dev/null 2>&1
}
if [ -n "$MASTER_KEY$MASTER_KEY_FILE" ]; then
  [ "$COMMAND:$ROLE" = setup:slave ] || usage_error "主机公钥只能用于从机安装"
  if [ -n "$MASTER_KEY_FILE" ]; then
    [ -f "$MASTER_KEY_FILE" ] && MASTER_KEY="$(cat -- "$MASTER_KEY_FILE")" ||
      usage_error "无法读取 --master-key-file 指定的文件"
  fi
  valid_master_key "$MASTER_KEY" || usage_error "请提供一行有效的 SSH 公钥"
fi
if [ -n "$QUOTA_GIB" ]; then valid_gib "$QUOTA_GIB" || usage_error "每用户配额必须为 1–65536 GiB"; fi
if [ -n "$LOOP_GIB" ]; then
  valid_gib "$LOOP_GIB" && (( LOOP_GIB > ${QUOTA_GIB:-1} )) ||
    usage_error "容量必须满足 USER_GiB < TOTAL_GiB <= 65536"
fi
if [ "$COMMAND" = help ]; then usage; exit 0; fi
if [ "$COMMAND" = hidden-help ]; then hidden_usage; exit 0; fi

CHECK_ONLY=0
if [ "$COMMAND" = check ]; then CHECK_ONLY=1; fi
# The command that repairs what --check reports for this role.
SETUP_CMD="./init.sh"
if [ "$ROLE" = slave ]; then SETUP_CMD+=" --slave"; fi
if [ -n "$DATA_ROOT_ARG" ]; then SETUP_CMD+=" --data-root $(printf '%q' "$DATA_ROOT_ARG")"; fi
if [ "$ROLE" = slave ]; then APT_PACKAGES+=("${SLAVE_PACKAGES[@]}"); else APT_PACKAGES+=("${MASTER_PACKAGES[@]}"); fi
INTERACTIVE=0
if [ "$CHECK_ONLY" = 0 ] && [ -t 0 ] && { : </dev/tty; } 2>/dev/null; then INTERACTIVE=1; fi

# ---------------------------------------------------------------------------------------------------
# Output and helpers
# ---------------------------------------------------------------------------------------------------
if [ -t 1 ] || [ "${TANGGOU_SSH_COLOR:-0}" = 1 ]; then
  G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; B=$'\e[1m'; N=$'\e[0m'
else
  G='' Y='' R='' B='' N=''
fi
PROBLEMS=0
PROBLEM_LINES=()         # each ✗, repeated in the summary
WARNINGS=0
ADMIN_STEPS=()           # what an administrator must run when this user cannot use sudo
PENDING=()               # under --check: what the setup command sets up by itself, as this user
# Do not print empty headings for checks that only found first-run setup work.
CHECK_HEADING=""
show_heading() {
  if [ -n "$CHECK_HEADING" ]; then
    printf '\n%s== %s ==%s\n' "$B" "$CHECK_HEADING" "$N"
    CHECK_HEADING=""
  fi
}
section() {
  CHECK_HEADING="$1"
  if [ "$CHECK_ONLY" = 0 ]; then show_heading; fi
}
ok()      { show_heading; printf '  %s✓%s %s\n' "$G" "$N" "$1"; }
warn()    { show_heading; printf '  %s!%s %s\n' "$Y" "$N" "$1"; WARNINGS=$((WARNINGS + 1)); }
bad()     { show_heading; printf '  %s✗%s %s\n' "$R" "$N" "$1"; PROBLEMS=$((PROBLEMS + 1)); PROBLEM_LINES+=("$1"); }
info()    { show_heading; printf '    %s\n' "$1"; }
die()     { printf '\n%s✗ 失败：%s%s\n' "$R" "$1" "$N" >&2; exit 1; }
trap 'die "init.sh 在第 $LINENO 行停止，请检查上方错误信息。"' ERR

# "→ to fix: ..." under a failed check: what to do and who does it.
todo() { info "→ 处理方法：$1"; }

# Under --check, a missing step the setup command does by itself as this user: not a problem, only
# listed in the summary as what that command will do.
pending() { PENDING+=("$1"); }

# Who repairs a root step --check found missing: $1 = the command.
fix_hint() {
  local cmd="${1:-$SETUP_CMD}"
  if [ "$SUDO_STATE" = no ]; then
    todo "$ME 没有 sudo 权限，请管理员执行此操作（运行 $cmd 可查看具体命令）"
  else
    todo "请以 $ME 身份运行 $cmd；此步骤需要 sudo，可能提示输入密码"
  fi
}

# fix [--root] [--cmd COMMAND] WHAT FUNCTION [ARGS...]: runs a changing step. Under --check, a step
# without root is left for the setup command; a root step is a problem, with the command that does it
# (default: the setup command) and who may run it.
CURRENT_STEP=""
fix() {
  local root=0 cmd=""
  while :; do
    case "$1" in
      --root) root=1; shift ;;
      --cmd) cmd="$2"; shift 2 ;;
      *) break ;;
    esac
  done
  local what="$1"; shift
  if [ "$CHECK_ONLY" = 1 ]; then
    if [ "$root" = 0 ]; then pending "$what"; else bad "需要执行：$what"; fix_hint "$cmd"; fi
    return 1
  fi
  info "→ $what"
  CURRENT_STEP="$what"
  if "$@"; then return 0; fi
  bad "执行失败：$what"
  return 1
}

version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]; }

# Node maintenance runs entirely as the service user; don't probe sudo in a remote registration.
SUDO_STATE=no
if [[ "$COMMAND" =~ ^(restart-service|add-slave|remove-slave|configure-node)$ ]]; then
  SUDO_STATE=skipped
elif command -v sudo >/dev/null; then
  if sudo -n true 2>/dev/null; then SUDO_STATE=yes
  elif grep -qxE 'sudo|admin|wheel' <<<"$(id -nG | tr ' ' '\n')"; then SUDO_STATE=ask; fi
fi
SUDO_READY=0
# Call as ``need_sudo || return 1`` inside a step: without sudo the step is listed for an administrator.
need_sudo() {
  [ "$SUDO_READY" = 1 ] && return 0
  if [ "$SUDO_STATE" = no ]; then
    ADMIN_STEPS+=("$CURRENT_STEP")
    info "当前用户没有 sudo 权限，请管理员执行此步骤（见末尾汇总）"
    return 1
  fi
  if [ "$SUDO_STATE" = ask ]; then info "此操作需要 sudo，可能提示输入密码。"; fi
  if ! sudo -v; then
    SUDO_STATE=no
    ADMIN_STEPS+=("$CURRENT_STEP")
    return 1
  fi
  SUDO_READY=1
}

env_read() { [ -f "$2" ] && sed -n "s/^$1=//p" "$2" | tail -n1 | sed -e 's/\r$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/" || true; }
env_get() { env_read "$1" "$ENV_FILE"; }

# Stage the shared settings until Multiusermgmt validates and saves them before model publication.
declare -A ENV_STAGED=()
ENV_ORDER=()
env_stage() { [ -n "${ENV_STAGED[$1]+x}" ] || ENV_ORDER+=("$1"); ENV_STAGED[$1]="$2"; }
# What KEY will be: the collected value, else Server/.env, else .env.example (from which .env is made).
env_value() {
  if [ -n "${ENV_STAGED[$1]+x}" ]; then printf '%s' "${ENV_STAGED[$1]}"
  elif [ -f "$ENV_FILE" ]; then env_get "$1"
  else env_read "$1" "$SERVER_DIR/.env.example"; fi
}
# Collects KEY only when it is missing or empty; a value already in .env always wins.
env_stage_default() { [ -n "$(env_value "$1")" ] || env_stage "$1" "$2"; }

# Writes KEY=VALUE (replacing the line, or an example line commented out with "# KEY=").
env_set() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp "$ENV_FILE.XXXXXX")" || return 1
  # The value goes through ENVIRON, not awk -v, which would expand backslash escapes (e.g. in a password).
  if ! V="$value" awk -v k="$key" '
    $0 ~ "^[[:space:]]*" k "[[:space:]]*=" {if (!done++) print k "=" ENVIRON["V"]; next}
    {print}
    END {if (!done) print k "=" ENVIRON["V"]}
  ' "$ENV_FILE" > "$tmp" || ! mv -fT "$tmp" "$ENV_FILE"; then
    rm -f "$tmp"
    return 1
  fi
  info "已更新 Server/.env 中的 $key"
}

ensure_env_file() {
  if [ ! -f "$ENV_FILE" ]; then
    (umask 077; sed 's/\r$//' "$SERVER_DIR/.env.example" > "$ENV_FILE")
    info "已根据 .env.example 创建 Server/.env"
  fi
  chmod 600 "$ENV_FILE"
}

random_alnum() { python3 -c "import secrets, string; print(''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range($1)))"; }

# ask "Question" default → the answer (default when empty or not interactive)
ask() {
  local answer=""
  if [ "$INTERACTIVE" = 1 ]; then read -r -p "    $1 [$2]：" answer </dev/tty || true; fi
  printf '%s' "${answer:-$2}"
}

restart_service_if_running() {
  local unit
  for unit in "$UNIT_NAME" "$ADMIN_UNIT"; do
    if ! systemctl --user is-active --quiet "$unit" 2>/dev/null; then
      info "$unit 未运行，更改将在下次启动时生效"
    elif systemctl --user restart "$unit"; then
      ok "已重启 $unit：$1"
    else
      bad "无法重启 $unit，请查看日志：journalctl --user -u $unit -n 50"
    fi
  done
}

finish() {
  section "汇总"
  show_heading
  if [ "${#ADMIN_STEPS[@]}" -gt 0 ]; then
    printf '  %s请管理员为 %s 完成以下操作，然后重新运行本命令：%s\n' "$Y" "$ME" "$N"
    for step in "${ADMIN_STEPS[@]}"; do info "- $step"; done
  fi
  if [ "$PROBLEMS" -eq 0 ] && [ "${#PENDING[@]}" -gt 0 ]; then
    printf '  %s↻ 待配置%s（%d 条提醒）\n' "$Y" "$N" "$WARNINGS"
    info "请以 $ME 身份运行 $SETUP_CMD，完成剩余 ${#PENDING[@]} 项配置。"
    exit 3
  fi
  if [ "$PROBLEMS" -eq 0 ]; then
    if [ "$CHECK_ONLY" = 1 ]; then
      printf '  %s✓ 检查通过%s（%d 条提醒）\n' "$G" "$N" "$WARNINGS"
      exit 0
    fi
    printf '  %s✓ %s%s（%d 条提醒）\n' "$G" "$1" "$N" "$WARNINGS"
    shift
    for line in "$@"; do info "$line"; done
    exit 0
  fi
  printf '  %s✗ 检查失败：%d 个问题%s，%d 条提醒。' "$R" "$PROBLEMS" "$N" "$WARNINGS"
  [ "$CHECK_ONLY" = 1 ] && printf '请以 %s 身份运行 %s，并根据上方处理方法修复问题。' "$ME" "$SETUP_CMD"
  printf '\n'
  for line in "${PROBLEM_LINES[@]}"; do info "✗ $line"; done
  exit 1
}

# ---------------------------------------------------------------------------------------------------
# Steps shared by the commands
# ---------------------------------------------------------------------------------------------------
step_user() {
  [ "$(id -u)" -ne 0 ] || die "请使用普通服务用户运行 init.sh，不要使用 root 或 sudo 启动脚本"
  ME="$(id -un)"
  MY_UID="$(id -u)"
  # Always target the service user's systemd bus, not an inherited desktop or su session.
  export XDG_RUNTIME_DIR="/run/user/$MY_UID"
  export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
  if [ "$COMMAND" = restart-service ]; then return 0; fi
  section "运行用户与权限"
  ok "当前用户：$ME（UID $MY_UID），安全运行环境和服务将以此身份运行"
  [ -f "$SERVER_DIR/server.py" ] || die "在 $APP_DIR 下找不到 Server/server.py"
  case "$SUDO_STATE" in
    yes) ok "sudo 可用，当前无需密码";;
    ask) ok "当前用户有 sudo 权限，执行系统操作时可能需要输入密码";;
    skipped) info "节点维护使用服务用户权限，无需 sudo，未检查 sudo 授权。";;
    no)  warn "未确认当前用户的 sudo 权限。仍会检查系统配置，并在末尾列出需要管理员执行的操作";;
  esac
}

step_os() {
  section "操作系统与 systemd"
  # shellcheck disable=SC1091
  . /etc/os-release
  if [ "${ID:-}" != ubuntu ]; then
    warn "此脚本适用于 Ubuntu 24.04 及以上版本，当前系统为 ${PRETTY_NAME:-未知}"
  elif version_ge "${VERSION_ID:-0}" 24.04; then
    ok "$PRETTY_NAME"
  else
    die "Ubuntu ${VERSION_ID:-?} 的 Python 和 Podman 版本过低，请使用 Ubuntu 24.04 或更新版本"
  fi
  [ "$(ps -p 1 -o comm=)" = systemd ] || die "PID 1 不是 systemd，请在启用 systemd 的主机上运行"
  SYSTEMD_VERSION="$(systemctl --version | awk 'NR==1{print $2}')"
  if [ "${SYSTEMD_VERSION:-0}" -ge "$MIN_SYSTEMD" ]; then ok "systemd $SYSTEMD_VERSION"; else
    bad "systemd $SYSTEMD_VERSION 低于最低版本 $MIN_SYSTEMD"; todo "请管理员将系统升级至 Ubuntu 24.04 或更新版本"; fi
  if [ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ]; then ok "cgroup v2（统一层级）"; else
    bad "当前使用 cgroup v1，非特权安全运行环境资源限制需要 cgroup v2"
    todo "请管理员从 GRUB 内核参数中移除 systemd.unified_cgroup_hierarchy=0 后重启"
  fi
}

podman_probe() {
  timeout --kill-after=2s 10s podman "$@"
}

podman_probe_failed() {
  case "$2" in
    124|137)
      bad "podman $1 超过 10 秒未响应，已停止后续 Podman 操作"
      todo "请以 $ME 身份运行 timeout -k 2s 10s podman --log-level=debug info，并检查安全运行环境清理进程是否阻塞"
      finish "Podman 不可用" ;;
    *) bad "podman $1 失败（退出码 $2）${3:+：$3}" ;;
  esac
}

check_podman_version() {
  PODMAN_VERSION="$(podman_probe version --format '{{.Client.Version}}' 2>/dev/null)" || {
    podman_probe_failed version "$?"
    todo "确认已安装 Podman，且 $ME 有权使用"
    return 0
  }
  if version_ge "$PODMAN_VERSION" "$MIN_PODMAN"; then ok "Podman $PODMAN_VERSION"; else
    bad "Podman $PODMAN_VERSION 低于最低版本 $MIN_PODMAN"
    todo "未安装时运行 $SETUP_CMD 通过 apt 安装（需要 sudo）；版本过低时请管理员升级系统"
  fi
}

step_packages() {
  section "系统软件包（APT）"
  missing=()
  for pkg in "${APT_PACKAGES[@]}"; do
    [ "$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)" = "install ok installed" ] || missing+=("$pkg")
  done
  if [ "${#missing[@]}" -eq 0 ]; then
    ok "已安装全部 ${#APT_PACKAGES[@]} 个必需软件包"
  else
    install_packages() {
      need_sudo || return 1
      sudo apt-get update -qq
      sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}"
    }
    fix --root "使用 apt 安装 ${missing[*]}" install_packages && ok "已安装 ${missing[*]}" || true
  fi
  PY_VERSION="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo 0)"
  if version_ge "$PY_VERSION" "$MIN_PYTHON"; then ok "Python $PY_VERSION"; else
    bad "Python $PY_VERSION 低于最低版本 $MIN_PYTHON"
    todo "未安装时运行 $SETUP_CMD 通过 apt 安装（需要 sudo）；版本过低时请管理员升级系统"
  fi
  check_podman_version
  if [ "$ROLE" = master ]; then
    if python3 -c 'import ensurepip, venv' 2>/dev/null; then ok "python3-venv 和 ensurepip 可用"; else
      bad "缺少 python3-venv，无法在虚拟环境中创建 pip"; todo "运行 $SETUP_CMD 通过 apt 安装 python3-venv（需要 sudo）"; fi
    PG_VERSION="$(psql --version 2>/dev/null | awk '{print $3}' | cut -d. -f1 || echo 0)"
    if [ "${PG_VERSION:-0}" -ge "$MIN_POSTGRES" ] 2>/dev/null; then ok "PostgreSQL 客户端版本：$PG_VERSION"; else
      bad "PostgreSQL 客户端版本：${PG_VERSION:-未安装}，最低要求 $MIN_POSTGRES"; todo "运行 $SETUP_CMD 通过 apt 安装 PostgreSQL（需要 sudo）"; fi
  fi
}

check_user_manager() {
  local unit="user@$MY_UID.service" state error
  USER_MANAGER=0
  state="$(systemctl is-active "$unit" 2>/dev/null || true)"
  if [[ "$state" == inactive || "$state" == failed ]]; then
    start_user_manager() { need_sudo && sudo systemctl start "$unit"; }
    if ! fix --root "启动用户级 systemd 管理器：systemctl start $unit" start_user_manager; then
      todo "请检查 systemctl status $unit 和 sudo journalctl -b -u $unit --no-pager"
      return 0
    fi
  fi

  if [ "$CHECK_ONLY" = 0 ]; then
    for _ in {1..10}; do [ -S "$XDG_RUNTIME_DIR/bus" ] && break; sleep 0.5; done
  fi
  if error="$(timeout -k 2s 5s systemctl --user show -p Version --value 2>&1)"; then
    USER_MANAGER=1
    ok "用户级 systemd 管理器可用（$unit，$XDG_RUNTIME_DIR/bus）"
    return 0
  fi
  state="$(systemctl is-active "$unit" 2>/dev/null || true)"
  bad "无法连接用户级 systemd：$unit 状态 ${state:-未知}，$XDG_RUNTIME_DIR/bus：${error:-查询超时}"
  todo "请检查 systemctl status $unit 和 sudo journalctl -b -u $unit --no-pager"
  if [ "$state" = active ] && [ ! -S "$XDG_RUNTIME_DIR/bus" ]; then
    todo "用户管理器在运行，但缺少会话总线。请检查 dbus-user-session；若刚安装，请在维护窗口重启主机后再运行 $SETUP_CMD"
  else
    todo "请直接以 $ME 身份通过 SSH 登录，运行 systemctl --user show -p Version 确认连接"
  fi
}

has_required_controllers() {
  [[ " $1 " == *" cpu "* && " $1 " == *" memory "* && " $1 " == *" pids "* ]]
}

step_rootless() {
  section "非特权安全运行环境用户配置"
  subid_ok() { awk -F: -v u="$ME" -v id="$MY_UID" -v n="$SUBID_COUNT" '($1==u || $1==id) && $3>=n {f=1} END{exit !f}' "$1"; }
  if subid_ok /etc/subuid && subid_ok /etc/subgid; then
    ok "subuid/subgid: $(grep -h "^$ME:" /etc/subuid | head -n1) / $(grep -h "^$ME:" /etc/subgid | head -n1)"
  else
    add_subids() {
      need_sudo || return 1
      # The next free 65536-wide range after every range already handed out.
      local start
      start="$(cat /etc/subuid /etc/subgid 2>/dev/null | awk -F: 'BEGIN{m=100000} {e=$2+$3; if (e>m) m=e} END{print m}')"
      sudo usermod --add-subuids "$start-$((start + SUBID_COUNT - 1))" --add-subgids "$start-$((start + SUBID_COUNT - 1))" "$ME"
      podman system migrate >/dev/null 2>&1 || true
    }
    fix --root "为 $ME 分配 $SUBID_COUNT 个从属 UID/GID" add_subids && ok "已分配从属 UID/GID" || true
  fi

  if [ "$(loginctl show-user "$ME" -p Linger --value 2>/dev/null)" = yes ]; then
    ok "已启用 linger，用户服务和安全运行环境可开机启动并在退出登录后继续运行"
  else
    enable_linger() { need_sudo || return 1; sudo loginctl enable-linger "$ME"; }
    fix --root "loginctl enable-linger $ME" enable_linger && ok "已启用 linger" || true
  fi

  check_user_manager
  if [ "$USER_MANAGER" != 1 ]; then
    info "↻ 未检查 cgroup 委派：请先恢复用户级 systemd"
    return 0
  fi
  local ctrl_file="/sys/fs/cgroup/user.slice/user-$MY_UID.slice/user@$MY_UID.service/cgroup.controllers"
  local controllers configured
  if ! controllers="$(cat "$ctrl_file" 2>/dev/null)"; then
    bad "无法读取 cgroup 控制器：$ctrl_file"
    todo "请检查 cgroup v2 和 systemctl show user@$MY_UID.service -p ControlGroup"
    return 0
  fi
  if has_required_controllers "$controllers"; then
    ok "已向当前用户委派 cgroup 控制器：$controllers"
  else
    delegate() {
      need_sudo || return 1
      sudo mkdir -p /etc/systemd/system/user@.service.d || return 1
      printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf >/dev/null || return 1
      sudo systemctl daemon-reload
    }
    if ! configured="$(systemctl show "user@$MY_UID.service" -p DelegateControllers --value)"; then
      bad "无法查询 user@$MY_UID.service 的 cgroup 委派配置，未修改配置"
      return 0
    fi
    if ! has_required_controllers "$configured"; then
      fix --root "将 cpu、memory、pids 控制器委派给用户级 systemd" delegate || return 0
      if ! controllers="$(cat "$ctrl_file")"; then
        bad "重新加载配置后无法读取 cgroup 控制器：$ctrl_file"
        return 0
      fi
      if has_required_controllers "$controllers"; then
        ok "已向当前用户委派 cgroup 控制器：$controllers"
        return 0
      fi
    fi
    bad "cgroup 委派尚未生效：需要 cpu、memory、pids，当前为 ${controllers:-无}"
    todo "启用 linger 后重新登录不会重启用户管理器。请在维护窗口重启主机，再运行 $SETUP_CMD；若仍缺少控制器，请检查 /sys/fs/cgroup/cgroup.controllers"
  fi
}

step_podman() {
  section "非特权 Podman 与 API 套接字"
  PODMAN_API_READY=0
  if [ "$USER_MANAGER" != 1 ]; then
    info "↻ 未检查 Podman 运行环境和 API：用户级 systemd 不可用，无法管理 podman.socket。请先解决上方问题。"
    return 0
  fi
  local details rootless manager
  info "正在执行 podman info（超时 10 秒）…"
  if details="$(podman_probe info --format '{{.Host.Security.Rootless}} {{.Host.CgroupManager}}')"; then
    read -r rootless manager <<<"$details"
    if [ "$rootless" = true ]; then ok "Podman 以非特权模式运行"; else
      bad "Podman 未以非特权模式运行"
      todo "请以 $ME 身份直接运行此命令，不要使用 sudo"
    fi
    if [ "$manager" = systemd ]; then
      ok "cgroup 管理器为 systemd，每个安全运行环境使用独立的用户级作用域"
    else
      bad "cgroup 管理器为 ${manager:-未知}，不是 systemd，用户级管理器无法跟踪安全运行环境"
      todo "请检查 dbus-user-session 和用户级 systemd；若刚安装会话总线，请在维护窗口重启主机再运行 $SETUP_CMD"
    fi
  else
    podman_probe_failed info "$?"
    todo "请检查上方 Podman 错误；运行 $SETUP_CMD 可补齐软件包和 subuid/subgid 配置"
  fi

  SOCKET="$XDG_RUNTIME_DIR/podman/podman.sock"
  SOCKET_PENDING=0
  if systemctl --user is-enabled podman.socket >/dev/null 2>&1 && systemctl --user is-active podman.socket >/dev/null 2>&1; then
    ok "podman.socket 已启用并正在监听"
  elif fix "systemctl --user enable --now podman.socket" systemctl --user enable --now podman.socket; then
    ok "已启用 podman.socket"
  elif [ "$CHECK_ONLY" = 1 ]; then
    SOCKET_PENDING=1
  fi
  if systemctl --user is-enabled podman-restart.service >/dev/null 2>&1; then
    ok "已启用 podman-restart.service，开机自动启动 restart=always 的安全运行环境"
  else
    fix "systemctl --user enable podman-restart.service" systemctl --user enable podman-restart.service && ok "已启用 podman-restart.service" || true
  fi
  if [ -S "$SOCKET" ] && [ "$(curl -s --max-time 10 --unix-socket "$SOCKET" http://d/_ping 2>/dev/null)" = OK ]; then
    PODMAN_API_READY=1
    ok "Podman API 响应正常：unix://$SOCKET"
  elif [ "$SOCKET_PENDING" = 1 ]; then
    info "↻ 待启用 podman.socket 后检查 Podman API：unix://$SOCKET"
  else
    bad "Podman API 无响应：unix://$SOCKET"
    todo "请以 $ME 身份运行 $SETUP_CMD 启用 podman.socket；如仍失败，请运行 systemctl --user status podman.socket"
  fi
}

# Reports on the Hermes checkout in $1 and its dependency environment; returns 1 when incomplete.
check_hermes_install() {
  local dir="$1" key facts
  if [ ! -f "$dir/hermes_bootstrap.py" ]; then bad "$dir 不是有效的 Hermes 安装目录（缺少 hermes_bootstrap.py）"; return 1; fi
  if [ ! -f "$dir/agent/command_token_source.py" ]; then bad "Hermes 必须支持 key_cmd 动态模型凭据"; return 1; fi
  ok "Hermes 安装目录：$dir（只读挂载到每个智能体安全运行环境）"
  # pm.environments.install_key: the first 16 hex digits of sha256(resolved checkout path).
  key="$(python3 -c 'import hashlib, os, sys; print(hashlib.sha256(os.path.realpath(sys.argv[1]).encode()).hexdigest()[:16])' "$dir")"
  facts="$(dirname "$dir")/installs/$key/facts.json"
  if [ ! -f "$facts" ]; then
    bad "缺少 Hermes 依赖环境记录：$facts"
    todo "请以 $ME 身份在本机运行 hermes --version 或 hermes pm repair"
    return 1
  fi
  ok "依赖环境记录：$facts"
}

# The agents' base image, built from this machine's apt sources: a minimal Ubuntu of the same release
# and architecture (debootstrap), imported into the rootless Podman store.
build_base_image() {
  need_sudo || return 1
  command -v debootstrap >/dev/null || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq debootstrap || return 1
  local suite mirror rootfs rc=0
  suite="$VERSION_CODENAME"   # from /etc/os-release, read by step_os
  mirror="$(awk '/^URIs:/ {print $2; exit}' /etc/apt/sources.list.d/ubuntu.sources 2>/dev/null || true)"
  [ -n "$mirror" ] || mirror="$(awk '$1 == "deb" && $3 == "'"$suite"'" {print $2; exit}' /etc/apt/sources.list 2>/dev/null || true)"
  if [ -z "$mirror" ]; then
    case "$(dpkg --print-architecture)" in amd64|i386) mirror=http://archive.ubuntu.com/ubuntu ;; *) mirror=http://ports.ubuntu.com/ubuntu-ports ;; esac
  fi
  info "从 $mirror 引导安装 $suite（$(dpkg --print-architecture)），可能需要几分钟"
  rootfs="$(mktemp -d /var/tmp/hermes-agent-base.XXXXXX)"
  # shellcheck disable=SC2024  # the log is meant to be written as this user
  if sudo debootstrap --variant=minbase --components=main,universe --include="$BASE_IMAGE_PACKAGES" \
       "$suite" "$rootfs" "$mirror" >"$rootfs.log" 2>&1; then
    printf 'deb %s %s main universe\n' "$mirror" "$suite" | sudo tee "$rootfs/etc/apt/sources.list" >/dev/null
    # Keep the CLI entry point on the read-only image, never on the noexec user data mount.
    printf '%s\n' '#!/bin/sh' 'exec /bin/sh -c "${MUM_HERMES_LAUNCHER:?}" hermes "$@"' \
      | sudo install -D -m 755 /dev/stdin "$rootfs/usr/local/bin/hermes" || return 1
    sudo rm -rf "$rootfs"/var/lib/apt/lists/* "$rootfs"/var/cache/apt/archives/*.deb "$rootfs"/etc/hostname
    # Root-owned files become the container's root (= this user) in the rootless store.
    sudo tar -C "$rootfs" --numeric-owner -c . \
      | podman import --change 'CMD ["/bin/bash"]' --change 'ENV LANG=C.UTF-8' \
          --message "multiusermgmt agent base: $suite from $mirror" - "$BASE_IMAGE" >/dev/null || rc=1
  else
    info "debootstrap 失败，以下是 $rootfs.log 的末尾内容："; tail -n 5 "$rootfs.log" | while read -r line; do info "  $line"; done
    rc=1
  fi
  # debootstrap mounts /proc and /sys inside while it works: unmount anything left before deleting.
  findmnt -rn -o TARGET | grep "^$rootfs/" | sort -r | while read -r mnt; do sudo umount -l "$mnt"; done
  sudo rm -rf "$rootfs"; [ "$rc" = 0 ] && rm -f "$rootfs.log"
  return "$rc"
}

test_base_image() {
  local got
  got="$(podman_probe run --rm --pull=never --userns=keep-id --cap-drop=ALL --security-opt=no-new-privileges --init \
           --memory=64m --cpus=0.5 --pids-limit=64 "$BASE_IMAGE" id -u 2>&1)" || {
    podman_probe_failed run "$?" "$got"
    if [[ "$got" == *"create directory"*"/sys/fs/cgroup/"*"libpod-"*".scope/"*"No such file or directory"* ]]; then
      info "Podman / crun无法创建 systemd scope 下的 cgroup 目录，尚未执行镜像内的 id 命令。"
      todo "以 $ME 身份测试用户级资源委派：systemd-run --user --scope --slice=user.slice -p Delegate=yes -p MemoryMax=64M -p CPUQuota=50% -p TasksMax=64 cat /proc/self/cgroup"
      todo "检查用户级日志：journalctl --user -b --since '10 minutes ago' --no-pager；核对版本：podman --version；crun --version"
    fi
    return 0
  }
  if [ "$got" = "$MY_UID" ]; then ok "测试安全运行环境以 UID $MY_UID 运行，已应用 keep-id 和资源限制"; else
    bad "测试安全运行环境运行失败：$got"
    todo "请先解决上方 Podman 问题；启用 linger 时退出会话不会重启用户管理器"
  fi
}

# Builds the base image only when it is missing (the setup commands).
step_base_image() {
  section "智能体基础镜像"
  if [ "$USER_MANAGER" != 1 ]; then
    info "↻ 未检查基础镜像：请先恢复用户级 systemd"
    return 0
  fi
  local rc
  if podman_probe image exists "$BASE_IMAGE"; then
    ok "镜像已存在：$BASE_IMAGE（可运行 ./init.sh --build-base-image 重建）"
  else
    rc=$?
    if [ "$rc" != 1 ]; then
      podman_probe_failed "image exists" "$rc"
      return 0
    fi
    fix --root --cmd "$SETUP_CMD（仅重建镜像：./init.sh --build-base-image）" \
      "在本机构建 $BASE_IMAGE（debootstrap + podman import）" build_base_image || return 0
    ok "已构建 $BASE_IMAGE"
  fi
  test_base_image
}

# Creates (or checks) the agent data root $DATA_ROOT, private to this user.
step_data_root() {
  section "智能体数据目录"
  case "$DATA_ROOT" in /*) ;; *) die "智能体数据根目录必须使用绝对路径：$DATA_ROOT" ;; esac
  if [ "$DATA_ROOT" = "$LOOP_ROOT" ] && ! mountpoint -q "${LOOP_ROOT%/data}"; then
    info "$LOOP_ROOT 需要独立挂载 ${LOOP_ROOT%/data}，不会在系统盘上创建替代目录。"
    return 0
  fi
  if [ ! -d "$DATA_ROOT" ]; then
    fix "mkdir -m 700 $DATA_ROOT" mkdir -p -m 700 "$DATA_ROOT" || return 0
  fi
  if [ -d "$DATA_ROOT" ]; then
    if [ ! -O "$DATA_ROOT" ]; then bad "本机（$ROLE）智能体数据目录 $DATA_ROOT 不属于 $ME"; return 0; fi
    if [ "$(stat -c %a "$DATA_ROOT")" != 700 ]; then
      fix "chmod 700 $DATA_ROOT" chmod 700 "$DATA_ROOT" || return 0; fi
    if [ ! -r "$DATA_ROOT" ] || [ ! -w "$DATA_ROOT" ] || [ ! -x "$DATA_ROOT" ]; then
      bad "本机（$ROLE）智能体数据目录 $DATA_ROOT 不可读写或无法进入"; return 0
    fi
    ok "本机（$ROLE）智能体数据目录：$DATA_ROOT（所有者 $ME，权限 700，可读写）"
    info "目录结构：$DATA_ROOT/users/<用户ID>/containers/<安全运行环境ID>/{container.json, hermes-home/profiles/agent-*}"
    info "hermes-home 是智能体的 HERMES_HOME，挂载至安全运行环境内的 /opt/data。"
  fi
}

# ---------------------------------------------------------------------------------------------------
# Hermes installation
# ---------------------------------------------------------------------------------------------------
install_hermes() {
  local -x HERMES_INSTALL_DIR="$HERMES_DIR"
  curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
}

step_hermes() {
  section "智能体安全运行环境使用的 Hermes 安装"
  EXISTING_INSTALL="$(env_get HERMES_INSTALL_DIR)"
  HERMES_DIR="${EXISTING_INSTALL:-$HERMES_DIR_DEFAULT}"
  if [ -z "$EXISTING_INSTALL" ] && [ -n "$(env_get JWT_SECRET)" ]; then
    # Agents created by the server's image mode own their volumes as the image's user (uid 10000).
    warn "Server/.env 缺少 HERMES_INSTALL_DIR，安装时将补齐该配置"
  fi
  if [[ "$COMMAND" = setup &&
        "$HERMES_DIR" = "$HERMES_DIR_DEFAULT" && ! -e "$HERMES_DIR" && ! -L "$HERMES_DIR" ]]; then
    if ! fix "以 $ME 身份运行官方安装脚本，将 Hermes Agent 安装到 $HERMES_DIR" install_hermes; then
      todo "请检查网络和上方安装日志，解决问题后重新运行 $SETUP_CMD"
      return 0
    fi
  fi
  check_hermes_install "$HERMES_DIR" || todo "请以 $ME 身份将 Hermes 安装到 $HERMES_DIR，或运行 ./init.sh --set-hermes-dir DIR 指定目录"
}

step_postgres_server() {
  section "PostgreSQL 服务端"
  CURRENT_STEP="sudo -u postgres psql（检查 PostgreSQL 管理权限）"
  PG_ADMIN=0
  if need_sudo; then PG_ADMIN=1; fi
  if systemctl is-active --quiet postgresql; then
    ok "PostgreSQL 服务正在运行"
  else
    start_pg() { need_sudo || return 1; sudo systemctl enable --now postgresql; }
    fix --root "sudo systemctl enable --now postgresql" start_pg && ok "已启动 PostgreSQL" || true
  fi
  if [ "$PG_ADMIN" = 1 ]; then
    SERVER_PG="$(psql_su -c 'SHOW server_version_num' 2>/dev/null || true)"
    if [ -n "$SERVER_PG" ] && [ "$SERVER_PG" -ge $((MIN_POSTGRES * 10000)) ]; then
      ok "PostgreSQL 服务端版本：$((SERVER_PG / 10000))"
    else
      bad "无法以 postgres 身份查询数据库，或服务端版本低于 $MIN_POSTGRES"
      todo "请管理员检查：sudo systemctl status postgresql；sudo -u postgres psql -c 'SHOW server_version'"
    fi
    LISTEN="$(psql_su -c 'SHOW listen_addresses' 2>/dev/null || true)"
    if [ "$LISTEN" = localhost ] || [ "$LISTEN" = 127.0.0.1 ]; then
      ok "PostgreSQL 仅监听本机回环地址，智能体安全运行环境无法直接访问"
    else
      warn "PostgreSQL 的 listen_addresses='$LISTEN'，如无必要请限制为 localhost，避免智能体访问数据库"
    fi
  fi
}
# From /: the postgres user cannot enter this user's home directory.
psql_su() { (cd / && sudo -u postgres psql -v ON_ERROR_STOP=1 -qtA "$@"); }

# The agent containers on this host belong to the database whose agents are being deleted.
remove_agent_containers() {
  local old root
  if command -v podman >/dev/null; then
    mapfile -t old < <(podman ps -aq --filter label=io.hermes.multiusermgmt.managed=true 2>/dev/null)
    if [ "${#old[@]}" -gt 0 ]; then podman rm -f -t 5 "${old[@]}" >/dev/null && info "已移除本机的 ${#old[@]} 个智能体安全运行环境"; fi
  fi
  root="$(env_value AGENT_DATA_ROOT)"; root="${root:-$LOOP_ROOT}"
  info "已保留 $root/users/ 下的原数据。确认备份后，在管理端「服务器主机及智能体」中逐项核对并清理残留数据。"
}

venv_usable() {
  local python="$1/bin/python"
  [ -x "$python" ] && "$python" -I -B -c '
import sys
from pathlib import Path
sys.exit(sys.version_info < (3, 11) or sys.prefix == sys.base_prefix or
         Path(sys.prefix).resolve() != Path(sys.argv[1]).resolve())
' "$1" && "$python" -I -B -m pip --version >/dev/null 2>&1
}

requirements_ready() {
  local python="$1/bin/python" requirements="$2" plan
  # No index access: a missing package or unsatisfied version must fail the check, not look up-to-date.
  plan="$("$python" -I -B -m pip install --disable-pip-version-check --no-index --dry-run -r "$requirements")" || return 1
  if grep -q '^Would install' <<<"$plan"; then return 1; fi
  "$python" -I -B -m pip check
}

ensure_venv() {
  local dir="$1" label="$2"
  if venv_usable "$dir"; then
    ok "$label 虚拟环境可用：$dir"
    return 0
  fi
  if [ "$CHECK_ONLY" = 1 ]; then
    pending "创建或修复 $label 虚拟环境及 pip，并安装依赖：$dir"
    return 1
  fi
  # A failed venv creation can leave bin/python without pip. Re-run ensurepip without clearing installed packages.
  fix "创建或修复 $label 虚拟环境及 pip：$dir" python3 -m venv "$dir" || return 1
  if ! venv_usable "$dir"; then
    bad "$label 需要独立的 Python ${MIN_PYTHON}+ 虚拟环境和 pip：$dir"
    return 1
  fi
}

server_venv_ready() {
  requirements_ready "$VENV" "$SERVER_DIR/requirements.txt" || return 1
  (cd "$SERVER_DIR" && "$VENV/bin/python" -I -B -c '
import sys
sys.path.insert(0, sys.argv[1])
import uvicorn, psycopg_pool, podman, jwt, cryptography, acme, python_multipart, PIL, pypdf, defusedxml
from server import create_management_app
' "$SERVER_DIR")
}

step_venv() {
  section "用户端与管理端共用的 Python 环境（Server/.venv）"
  VENV_READY=0
  ensure_venv "$VENV" "Multiusermgmt 和 ManagementConsole" || return 0
  local diagnostic
  if diagnostic="$(server_venv_ready 2>&1)"; then
    ok "Multiusermgmt 和 ManagementConsole 依赖及管理端入口验证通过"
    VENV_READY=1
    return 0
  fi
  if [ "$CHECK_ONLY" = 1 ]; then printf '%s\n' "$diagnostic" >&2; fi
  install_reqs() { "$VENV/bin/python" -I -m pip install -q --upgrade pip && "$VENV/bin/python" -I -m pip install -q -r "$SERVER_DIR/requirements.txt"; }
  if fix "根据 Server/requirements.txt 安装依赖" install_reqs; then
    if server_venv_ready; then
      ok "已安装并验证 Multiusermgmt 和 ManagementConsole 依赖及管理端入口"
      VENV_READY=1
    else
      bad "安装后用户端或管理端依赖、入口验证失败"
      todo "请以 $ME 身份对照 Server/requirements.txt 检查模块导入，再运行 ./init.sh"
    fi
  elif [ "$CHECK_ONLY" = 0 ]; then
    todo "请检查上方 pip 报错及网络连接，必要时设置 HTTPS_PROXY 或 PIP_INDEX_URL 后重试"
  fi
}

# The values Server/.env needs besides the database (step_database collects DATABASE_URL). The setup
# command only collects them here; step_write_env saves them before model setup.
step_env() {
  ENV_PENDING=0
  section "用户端环境配置（Server/.env）"
  if [ "$CHECK_ONLY" = 0 ]; then
    env_stage_default JWT_SECRET "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
    if [ -z "$(env_value MODEL_CONFIG_KEY)" ]; then
      env_stage MODEL_CONFIG_KEY "$(python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
      info "Master 首次配置：init.sh 已自动生成 MODEL_CONFIG_KEY（32 字节安全随机数，Base64 编码），无需手工输入。"
    else
      info "沿用 Master 已有的 MODEL_CONFIG_KEY，不重新生成。"
    fi
    local ip; ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    if [ "$(env_value PUBLIC_BASE_URL)" = "http://localhost:8080" ] && [ -n "$ip" ]; then
      env_stage PUBLIC_BASE_URL "http://$ip:$(env_value PORT | grep . || echo 8080)"
    fi
    env_stage_default HERMES_INSTALL_DIR "$HERMES_DIR"
    [ "$(env_value AGENT_BASE_IMAGE)" = "$BASE_IMAGE" ] || env_stage AGENT_BASE_IMAGE "$BASE_IMAGE"
    env_stage_default AGENT_DATA_ROOT "$LOOP_ROOT"
    if [ ! -f "$ENV_FILE" ]; then ok "基础配置验证通过后，将根据 .env.example 创建 Server/.env"
    elif [ "${#ENV_ORDER[@]}" -gt 0 ]; then ok "基础配置验证通过后，将更新 Server/.env：${ENV_ORDER[*]}"
    else ok "Server/.env 已配置密钥、数据目录、Hermes 安装目录和基础镜像"; fi
  elif [ ! -f "$ENV_FILE" ]; then
    pending "创建 Server/.env"; ENV_PENDING=1
  else
    local missing=() key
    for key in JWT_SECRET MODEL_CONFIG_KEY HERMES_INSTALL_DIR AGENT_DATA_ROOT; do [ -n "$(env_get "$key")" ] || missing+=("$key"); done
    [ "$(env_get AGENT_BASE_IMAGE)" = "$BASE_IMAGE" ] || missing+=("AGENT_BASE_IMAGE=$BASE_IMAGE")
    if [ "${#missing[@]}" -eq 0 ]; then ok "Server/.env 已配置密钥、数据目录、Hermes 安装目录和基础镜像"
    else pending "补齐 Server/.env：${missing[*]}"; ENV_PENDING=1; fi
    if [ "$(stat -c %a "$ENV_FILE")" = 600 ]; then ok "Server/.env 仅当前用户可读写（600）"; else pending "chmod 600 Server/.env"; fi
  fi
}

# Email for registration (verification codes): asks for the server, port, account, password and sender, and
# signs in once to prove them. SMTP_STARTTLS, VERIFICATION_CODE_TTL_MINUTES and VERIFICATION_RESEND_SECONDS keep
# their .env.example defaults. The password is never printed; it is stored only in Server/.env (mode 600).
SMTP_HOST_DEFAULT="smtpdm.aliyun.com"
SMTP_PORT_DEFAULT=465                              # implicit TLS (SMTP over SSL); Aliyun DirectMail: 25, 80, 465
SMTP_USER_DEFAULT="root@cloudtools.ltd"

step_smtp() {
  section "注册验证邮件（SMTP）"
  local host port user password from starttls saved_password key out
  host="$(env_value SMTP_HOST)"; port="$(env_value SMTP_PORT)"; user="$(env_value SMTP_USER)"
  saved_password="$(env_value SMTP_PASSWORD)"; from="$(env_value SMTP_FROM)"
  # Until SMTP is configured, .env may still hold an older .env.example placeholder (SMTP_PORT=587).
  if [ -z "$host" ]; then port=""; fi
  if [ "$CHECK_ONLY" = 0 ]; then
    for key in SMTP_STARTTLS:true VERIFICATION_CODE_TTL_MINUTES:15 VERIFICATION_RESEND_SECONDS:60; do
      env_stage_default "${key%%:*}" "${key#*:}"
    done
    if [ "$INTERACTIVE" = 0 ] && { [ -z "$host" ] || [ -z "$saved_password" ]; }; then
      warn "未配置 SMTP 且当前不是交互终端，验证码仅写入服务日志"
      todo "请以 $ME 身份在交互终端运行 ./init.sh 并填写 SMTP 账号"
      return 0
    fi
    host="$(ask "SMTP 服务器（输入 off 关闭邮件，验证码仅写入服务日志）" "${host:-$SMTP_HOST_DEFAULT}")"
    if [ "$host" = off ]; then
      [ -z "$(env_value SMTP_HOST)" ] || env_stage SMTP_HOST ""
      warn "已关闭 SMTP，验证码仅写入服务日志，仅适用于开发环境"; return 0
    fi
    while :; do
      port="$(ask "SMTP 端口（465 为 SSL；587 为 STARTTLS，阿里云邮件推送不支持 587）" "${port:-$SMTP_PORT_DEFAULT}")"
      [[ "$port" =~ ^[0-9]+$ ]] && [ "$port" -ge 1 ] && [ "$port" -le 65535 ] && break
      info "请输入有效端口号"; port=""
    done
    user="$(ask "SMTP 用户名" "${user:-$SMTP_USER_DEFAULT}")"
    password=""
    if [ "$INTERACTIVE" = 1 ]; then
      password="$(python3 "$SERVER_DIR/masked_input.py" "    SMTP 用户 $user 的密码（以 * 显示${saved_password:+，回车保留原密码}）：" </dev/tty 2>/dev/tty)" ||
        die "SMTP 密码输入中断，未保存配置"
    fi
    password="${password:-$saved_password}"
    from="$(ask "发件人地址（From）" "${from:-$user}")"
    if [ -z "$password" ]; then
      bad "未填写 SMTP 密码"; todo "请以 $ME 身份重新运行 ./init.sh，输入 $user 的密码"; return 0
    fi
    for key in SMTP_HOST:"$host" SMTP_PORT:"$port" SMTP_USER:"$user" SMTP_FROM:"$from"; do
      [ "$(env_value "${key%%:*}")" = "${key#*:}" ] || env_stage "${key%%:*}" "${key#*:}"
    done
    [ "$password" = "$saved_password" ] || env_stage SMTP_PASSWORD "$password"
  else
    if [ -z "$host" ]; then
      warn "未配置 SMTP，验证码仅写入服务日志"
      todo "请以 $ME 身份运行 ./init.sh 并填写 SMTP 账号"
      return 0
    fi
    password="$saved_password"
  fi
  starttls="$(env_value SMTP_STARTTLS)"
  # Signs in the way Server/mailer.py sends; the password travels in the environment, never on a command line.
  if out="$(SMTP_HOST="$host" SMTP_PORT="$port" SMTP_USER="$user" SMTP_PASSWORD="$password" SMTP_STARTTLS="${starttls:-true}" \
      python3 - 2>&1 <<'PY'
import os, smtplib, ssl
e = os.environ
context = ssl.create_default_context()
port = int(e["SMTP_PORT"])
try:
    if port == 465:
        smtp = smtplib.SMTP_SSL(e["SMTP_HOST"], port, context=context, timeout=15)
    else:
        smtp = smtplib.SMTP(e["SMTP_HOST"], port, timeout=15)
        if e["SMTP_STARTTLS"].lower() in {"1", "true", "yes", "on"}:
            smtp.starttls(context=context)
    with smtp:
        if e["SMTP_USER"]:
            smtp.login(e["SMTP_USER"], e["SMTP_PASSWORD"])
except (OSError, smtplib.SMTPException) as exc:
    raise SystemExit(f"{type(exc).__name__}: {exc}")
PY
  )"; then
    ok "已使用 $user 登录 $host:$port，验证码发件人：${from:-$user}"
  else
    bad "$user 登录 SMTP 服务器 $host:$port 失败：${out##*$'\n'}"
    todo "请以 $ME 身份重新运行 ./init.sh，核对服务器、端口、用户名和密码，并检查云防火墙是否允许出站端口 $port"
  fi
}

# The certbot deploy hook (TLS_HOOK): certbot runs it as root after every renewal. @USER@, @CERT@, @KEY@ and
# @FRONT@ are filled in by tls_hook_script.
# shellcheck disable=SC2016  # the $-expressions are the hook's own, expanded when certbot runs it
TLS_HOOK_TEMPLATE='#!/bin/sh
# Installed by hermes-agent multiusermgmt/init.sh. One certificate serves the whole server: BackendService
# (@FRONT@) and hermes-mum.service (user @USER@). certbot runs this after every renewal:
# 1. @USER@ may read the certificate and key again: a renewal writes new files under archive/ (mode 600, no ACL).
# 2. BackendService loads its certificate only when it starts: restart it. hermes-mum reloads by itself.
set -eu
grant() {  # $1: @USER@ may reach and read this file, through the symlink and at its target
  for p in "$1" "$(readlink -f "$1")"; do
    d=""
    for part in $(dirname "$p" | tr / " "); do
      d="$d/$part"
      runuser -u @USER@ -- test -x "$d" || setfacl -m "u:@USER@:x" "$d"
    done
  done
  f="$(readlink -f "$1")"
  runuser -u @USER@ -- test -r "$f" || setfacl -m "u:@USER@:r" "$f"
}
grant "@CERT@"
grant "@KEY@"
if [ -n "${RENEWED_LINEAGE:-}" ]; then systemctl try-restart @FRONT@ || true; fi'

tls_hook_script() {
  local script="${TLS_HOOK_TEMPLATE//@USER@/$ME}"
  script="${script//@CERT@/$1}"; script="${script//@KEY@/$2}"
  printf '%s' "${script//@FRONT@/$FRONT_UNIT}"
}

renewal_scheduled() {
  local unit
  for unit in certbot.timer snap.certbot.renew.timer; do
    if systemctl is-enabled --quiet "$unit" 2>/dev/null; then return 0; fi
  done
  if grep -qsE 'certbot.*renew' /etc/crontab /etc/cron.d/*; then return 0; fi
  [ "$SUDO_READY" = 1 ] && sudo grep -qsE 'certbot.*renew' /var/spool/cron/crontabs/root
}

# systemd expands %d to a private directory that disappears when the front service stops.
front_tls_path() {
  local variable="$1" path id
  path="$(systemctl show "$FRONT_UNIT" -p Environment --value |
    tr ' ' '\n' | sed -n "s/^$variable=//p" | tail -n1)" || return 1
  if [[ "$path" == "/run/credentials/$FRONT_UNIT/"* ]]; then
    id="${path##*/}"
    path="$(systemctl cat "$FRONT_UNIT" | awk -v id="$id" '
      /^LoadCredential=$/ { path="" }
      index($0, "LoadCredential=" id ":") == 1 { path=substr($0, length("LoadCredential=" id ":")+1) }
      END { print path }')" || return 1
  fi
  [[ "$path" =~ ^/[a-zA-Z0-9_./+-]+$ ]] || return 1
  printf '%s' "$path"
}

tls_key_default() {
  case "$1" in
    */fullchain.pem|/etc/letsencrypt/live/*/cert.pem) printf '%s/privkey.pem' "$(dirname "$1")" ;;
    *.pem|*.crt) printf '%s.key' "${1%.*}" ;;
    *) printf '%s/privkey.pem' "$(dirname "$1")" ;;
  esac
}

# HTTPS with the server's shared certificate: asks where it is (default: BackendService's), checks it, lets this
# user read it, keeps that working across certbot renewals and makes sure renewals are scheduled. Collects
# TLS_MODE=files, TLS_CERT_FILE, TLS_KEY_FILE, HTTP_PORT=0 and PUBLIC_BASE_URL for Server/.env.
step_tls() {
  section "HTTPS 证书（与 BackendService 共用）"
  local mode cert key answer certbot_dir=0 front=0 names="" end hook lineage conf auth holder certbot_bin candidate port url domain san
  local -a addresses
  mode="$(env_value TLS_MODE)"; cert="$(env_value TLS_CERT_FILE)"; key="$(env_value TLS_KEY_FILE)"
  if [ "$mode" = acme ]; then ok "TLS_MODE=acme：用户端自行申请和续期证书"; return 0; fi
  if [ "$CHECK_ONLY" = 1 ] && [ "$mode" = files ] && { [ -z "$cert" ] || [ -z "$key" ]; }; then
    bad "TLS_MODE=files 需要在 Server/.env 中设置 TLS_CERT_FILE 和 TLS_KEY_FILE"; return 0
  fi
  front="$FRONT_ENABLED"
  if [ -z "$cert" ] && [ "$front" = 1 ] && cert="$(front_tls_path TLS_CERT_FILE)"; then
    if [ -z "$key" ]; then key="$(front_tls_path TLS_KEY_FILE || tls_key_default "$cert")"; fi
  fi
  cert="${cert:-$TLS_CERT_DEFAULT}"
  if [ "$CHECK_ONLY" = 1 ] && [ "$mode" != files ]; then
    info "当前未启用 HTTPS（TLS_MODE=${mode:-off}），安装时默认使用 $cert 和 ${key:-$(tls_key_default "$cert")}"
    return 0
  fi
  if [ "$CHECK_ONLY" = 0 ]; then
    answer="$(ask "HTTPS 证书或完整证书链（PEM 编码，.crt 或 .pem；输入 off 使用明文 HTTP）" "$cert")"
    if [ "$answer" = off ]; then
      [ "$mode" = off ] || env_stage TLS_MODE off
      ok "已关闭 HTTPS，用户端将使用明文 HTTP"; return 0
    fi
    [ "$answer" = "$cert" ] || key=""
    cert="$answer"
    key="$(ask "证书对应的私钥" "${key:-$(tls_key_default "$cert")}")"
  fi
  [ -n "$key" ] || key="$(tls_key_default "$cert")"
  if [[ ! "$cert" =~ ^/[a-zA-Z0-9_./+-]+$ || ! "$key" =~ ^/[a-zA-Z0-9_./+-]+$ ]]; then
    bad "请使用不含空格或 Shell 特殊字符的绝对路径"; return 0
  fi
  case "$cert" in /etc/letsencrypt/live/*) certbot_dir=1 ;; esac

  # /etc/letsencrypt/live and archive are root-only until this user has been granted access.
  TLS_SUDO=()
  if [ ! -r "$cert" ] || [ ! -r "$key" ]; then
    CURRENT_STEP="以 root 身份读取并检查 $cert 和 $key"
    if need_sudo; then TLS_SUDO=(sudo); fi
  fi
  tls_root() { "${TLS_SUDO[@]}" "$@"; }
  if ! tls_root test -f "$cert" || ! tls_root test -f "$key"; then
    if [ "$CHECK_ONLY" = 0 ] && [ "$INTERACTIVE" = 0 ] && [ "$mode" != files ]; then
      warn "未找到证书 $cert，保持关闭 HTTPS；请在交互终端运行 ./init.sh 指定证书路径"; return 0
    fi
    bad "证书或私钥不存在或不可读：$cert / $key"
    todo "请以 $ME 身份重新运行 ./init.sh，填写正确路径（Certbot 默认在 /etc/letsencrypt/live/<域名>/），或输入 off"
    return 0
  fi
  end="$(tls_root openssl x509 -inform PEM -in "$cert" -noout -enddate 2>/dev/null | cut -d= -f2 || true)"
  if [ -z "$end" ]; then
    bad "$cert 不是有效的 PEM 证书"; todo "请提供 PEM 编码的证书或完整证书链（.crt 或 .pem）"; return 0
  fi
  san="$(tls_root openssl x509 -in "$cert" -noout -ext subjectAltName 2>/dev/null || true)"
  names="$(tr ',' '\n' <<<"$san" | sed -nE 's/^[[:space:]]*(DNS:|IP Address:)//p' | paste -sd ' ' -)"
  domain=""
  read -r -a addresses <<<"$names"
  for candidate in "${addresses[@]}"; do
    case "$candidate" in localhost|127.*|::1|0:0:0:0:0:0:0:1|*'*'*) continue ;; esac
    if [[ "$candidate" == *:* ]]; then domain="[$candidate]"; else domain="$candidate"; fi
    break
  done
  if [ -z "$domain" ]; then
    warn "证书中未找到可用的域名或 IP，请手动指定外部访问地址"
    domain=localhost
  fi
  if ! tls_root openssl x509 -in "$cert" -noout -checkend 0 >/dev/null 2>&1; then
    bad "${names:-?} 的证书已于 $end 过期"
    todo "请向签发机构续期后重新运行 ./init.sh"
  elif ! tls_root openssl x509 -in "$cert" -noout -checkend $((14 * 86400)) >/dev/null 2>&1; then
    warn "${names:-?} 的证书即将到期：$end"
    todo "请在 $end 前确认续期安排"
  else
    ok "证书适用于 ${names:-?}，有效期至 $end"
  fi
  if [ "$(tls_root openssl x509 -in "$cert" -noout -pubkey 2>/dev/null || true)" = \
       "$(tls_root openssl pkey -in "$key" -pubout 2>/dev/null || echo none)" ]; then
    ok "私钥与证书匹配"
  else
    bad "私钥 $key 与证书 $cert 不匹配"; todo "请以 $ME 身份重新运行 ./init.sh，选择匹配的私钥"
  fi

  hook="$(tls_hook_script "$cert" "$key")"
  if [ -r "$cert" ] && [ -r "$key" ] && { [ "$certbot_dir" = 0 ] || [ "$(cat "$TLS_HOOK" 2>/dev/null || true)" = "$hook" ]; }; then
    ok "$ME 可读取证书和私钥$([ "$certbot_dir" = 0 ] || echo "，续期后由 $TLS_HOOK 保持权限")"
  else
    grant_tls() {
      need_sudo || return 1
      if [ "$certbot_dir" = 1 ]; then
        sudo mkdir -p "$(dirname "$TLS_HOOK")"
        printf '%s\n' "$hook" | sudo tee "$TLS_HOOK" >/dev/null
        sudo chmod 755 "$TLS_HOOK"
        sudo sh "$TLS_HOOK"
      else
        printf '%s\n' "$hook" | sudo sh -s
      fi
      [ -r "$cert" ] && [ -r "$key" ]
    }
    fix --root "通过 setfacl 授予 $ME 证书和私钥的读取权限$([ "$certbot_dir" = 0 ] || echo "；续期后由 $TLS_HOOK 恢复权限并重启 $FRONT_UNIT")" grant_tls \
      && ok "$ME 可读取证书和私钥" || true
  fi
  if [ "$certbot_dir" = 0 ]; then
    info "手动续期时，请确保 $ME 仍可读取替换后的证书和私钥。"
  else
    lineage="$(basename "$(dirname "$cert")")"
    conf="$(tls_root cat "/etc/letsencrypt/renewal/$lineage.conf" 2>/dev/null || true)"
    if [ -z "$conf" ]; then
      warn "缺少 /etc/letsencrypt/renewal/$lineage.conf，Certbot 不会自动续期此证书"
      todo "请管理员使用 Certbot 签发证书，例如 sudo certbot certonly --standalone -d $domain"
    else
      auth="$(sed -n 's/^authenticator *= *//p' <<<"$conf" | head -n1)"
      if renewal_scheduled; then
        ok "已配置 Certbot 自动续期（systemd 定时器或 cron）"
      else
        certbot_bin="$(command -v certbot || true)"
        for candidate in /usr/local/bin/certbot /opt/certbot/bin/certbot /snap/bin/certbot; do
          if [ -z "$certbot_bin" ] && [ -x "$candidate" ]; then certbot_bin="$candidate"; fi
        done
        if [ -z "$certbot_bin" ]; then
          bad "未找到 Certbot，$lineage 没有自动续期任务"; todo "请管理员安装 Certbot 后重新运行 ./init.sh"
        else
          schedule_renewal() {
            need_sudo || return 1
            if renewal_scheduled; then info "root 的 crontab 中已有续期任务"; return 0; fi
            printf '%s\n' "# Installed by hermes-agent multiusermgmt/init.sh. certbot renews only certificates due within" \
              "# 30 days, then runs the hooks in /etc/letsencrypt/renewal-hooks/deploy/ (see $TLS_HOOK)." \
              "SHELL=/bin/sh" "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
              "17 3,15 * * * root $certbot_bin renew -q" | sudo tee "$CERTBOT_CRON" >/dev/null
          }
          fix --root "每天执行两次 $certbot_bin renew（$CERTBOT_CRON）" schedule_renewal \
            && ok "已配置 Certbot 自动续期（$CERTBOT_CRON）" || true
        fi
      fi
      if [ "$auth" = standalone ]; then
        holder="$(ss -ltnpH 'sport = :80' 2>/dev/null | head -n1 || true)"
        if [ -z "$holder" ]; then ok "本机没有进程监听 TCP 80，可供 Certbot 独立续期使用"
        else
          warn "Certbot 以 --standalone 模式续期 $lineage 时需要 TCP 80，当前端口已被占用：${holder##* }"
          todo "请管理员释放端口 80（本服务保持 HTTP_PORT=0），或改用 --webroot 或 DNS 插件续期"
        fi
      fi
    fi
  fi

  port="$(env_value PORT)"
  if [ "$CHECK_ONLY" = 0 ]; then
    [ "$mode" = files ] || env_stage TLS_MODE files
    [ "$(env_value TLS_CERT_FILE)" = "$cert" ] || env_stage TLS_CERT_FILE "$cert"
    [ "$(env_value TLS_KEY_FILE)" = "$key" ] || env_stage TLS_KEY_FILE "$key"
    [ "$(env_value HTTP_PORT)" = 0 ] || env_stage HTTP_PORT 0
    if [ -z "$port" ] || { [ "$front" = 1 ] && [ "$port" = 443 ]; }; then port=8080; env_stage PORT 8080; fi
    url="$(env_value PUBLIC_BASE_URL)"
    if [[ "$url" != https://* ]]; then
      if [ "$front" = 1 ]; then url="https://$domain$FRONT_PREFIX"; else url="https://$domain:$port"; fi
    fi
    while :; do
      url="$(ask "用户访问地址（经 BackendService 转发时为 https://<域名或IP>$FRONT_PREFIX）" "$url")"; url="${url%/}"
      [[ "$url" == https://?* ]] && break
      info "地址必须以 https:// 开头"; [ "$INTERACTIVE" = 1 ] || die "PUBLIC_BASE_URL 无效：$url"
    done
    [ "$(env_value PUBLIC_BASE_URL)" = "$url" ] || env_stage PUBLIC_BASE_URL "$url"
    # Behind BackendService only it talks to this service: nothing outside this host reaches the port.
    if [ "$front" = 1 ] && [[ "$url" == *"$FRONT_PREFIX" ]] && [ "$(env_value HOST)" != 127.0.0.1 ]; then
      env_stage HOST 127.0.0.1
    fi
    ok "HTTPS 端口 $port，证书 $cert，访问地址 $url/（稍后写入 Server/.env）"
  else
    ok "HTTPS 端口 ${port:-443}，证书 $cert，访问地址 $(env_value PUBLIC_BASE_URL)/"
  fi
}

step_ports() {
  section "用户端监听配置与当前 TCP 占用（$UNIT_NAME）"
  local host
  host="$(env_value HOST)"; host="${host:-0.0.0.0}"
  TLS_MODE="$(env_value TLS_MODE)"; TLS_MODE="${TLS_MODE:-off}"
  if [ "$TLS_MODE" = off ]; then
    PORT="$(env_value PORT)"; PORT="${PORT:-8080}"; SCHEME=http
    PORTS=("$PORT")
  else
    PORT="$(env_value PORT)"; PORT="${PORT:-443}"; SCHEME=https
    HTTP_PORT="$(env_value HTTP_PORT)"; HTTP_PORT="${HTTP_PORT:-80}"
    PORTS=("$PORT"); [ "$HTTP_PORT" = 0 ] || PORTS+=("$HTTP_PORT")
  fi
  case "$host" in
    127.0.0.1|::1|localhost) info "仅本机可连接用户端，不直接对外开放。";;
    0.0.0.0) info "用户端监听本机所有 IPv4 网卡。";;
  esac
  [[ "$host" != *:* ]] || host="[$host]"
  info "服务启动后监听：${SCHEME^^} $host:$PORT（TLS_MODE=$TLS_MODE）"
  if [ "${#PORTS[@]}" -gt 1 ]; then info "另监听 HTTP $host:$HTTP_PORT（HTTPS 跳转及证书验证）"; fi
  if [ "$FRONT_ENABLED" = 1 ] && [[ "$(env_value PUBLIC_BASE_URL)" == *"$FRONT_PREFIX" ]]; then
    info "外部访问：$(env_value PUBLIC_BASE_URL)/ → BackendService（HTTPS 443）→ ${SCHEME^^} $host:$PORT"
  fi

  LOWEST="$(printf '%s\n' "${PORTS[@]}" | sort -n | head -n1)"
  UNPRIV="$(sysctl -n net.ipv4.ip_unprivileged_port_start)"
  if [ "$LOWEST" -ge "$UNPRIV" ]; then
    ok "$ME 可直接监听 TCP ${PORTS[*]}，无需 root，不修改系统端口权限"
  else
    allow_ports() {
      need_sudo || return 1
      echo "net.ipv4.ip_unprivileged_port_start=$LOWEST" | sudo tee /etc/sysctl.d/50-hermes-mum-ports.conf >/dev/null
      sudo sysctl -q --system
    }
    fix --root "将全机普通用户可监听的最低端口从 $UNPRIV 降至 $LOWEST（net.ipv4.ip_unprivileged_port_start）" allow_ports \
      && ok "$ME 可绑定 $LOWEST 及以上端口" || true
  fi

  if [[ " ${PORTS[*]} " == *" 8443 "* ]]; then bad "端口 8443 已保留给 ManagementConsole"; fi
  local port
  for port in "${PORTS[@]}"; do
    check_listener "$UNIT_NAME" "$port"
  done
  step_sshd
  step_firewall
}

check_listener() {
  local listener_unit="$1" port="$2" holder properties key value listener_pid="" group="" address details
  local -a scope=(--user)
  if [ "$listener_unit" = "$FRONT_UNIT" ]; then scope=(); fi
  if ! holder="$(ss -ltnpeH "sport = :$port")"; then
    bad "无法检查本机 TCP 端口 $port 的监听状态"
    todo "请确认已安装 ss，并运行 ss -ltnpe 'sport = :$port'"
    return 0
  elif [ -z "$holder" ]; then
    ok "TCP $port 当前空闲，可供 $listener_unit 启动时使用"
    return 0
  fi
  # ss can report the socket's systemd cgroup even when it omits the process ID.
  if properties="$(systemctl "${scope[@]}" show -p MainPID -p ControlGroup "$listener_unit" 2>/dev/null)"; then
    while IFS='=' read -r key value; do
      case "$key" in
        MainPID) listener_pid="$value" ;;
        ControlGroup) group="$value" ;;
      esac
    done <<<"$properties"
  fi
  while read -r _ _ _ address _ details; do
    if [[ "$listener_pid" =~ ^[1-9][0-9]*$ && "$details" == *"pid=$listener_pid,"* ]]; then
      ok "$listener_unit 当前实际监听：$address（已核对主进程 PID $listener_pid）"
    elif [[ "$group" == /* && "$group" != / && " $details " == *" cgroup:$group "* ]]; then
      ok "$listener_unit 当前实际监听：$address（已核对 systemd 服务控制组）"
    elif [[ "$details" != *pid=* && ( -z "$group" || "$details" != *cgroup:* ) ]] &&
         systemctl "${scope[@]}" is-active --quiet "$listener_unit"; then
      info "$address 正在监听，$listener_unit 已运行，但监听归属尚未确认。稍后检查服务响应。"
    else
      bad "$address 已被占用，无法匹配 $listener_unit"
      todo "请运行 sudo ss -ltnpe 'sport = :$port' 核实占用程序，再重新运行 ./init.sh"
    fi
  done <<<"$holder"
}

check_external_listeners() {
  local sockets proto address extra=0
  if ! sockets="$(ss -H -lntu)"; then bad "无法检查本机 TCP/UDP 监听地址"; return 0; fi
  while read -r proto _ _ _ address _; do
    case "$address" in ''|127.*|\[::1\]:*|\[::ffff:127.*) continue;; esac
    if [ "$proto" = tcp ] && [[ " $* " == *" ${address##*:} "* ]]; then continue; fi
    warn "额外非回环监听：$proto $address（不代表已通过防火墙）"
    extra=1
  done <<<"$sockets"
  if [ "$extra" = 1 ]; then
    todo "用 sudo ss -lntup 核对进程，关闭不必要的服务；内部服务改为监听 127.0.0.1 或 ::1，通过代理或 SSH 转发访问。"
  else
    ok "未发现额外的非回环 TCP/UDP 监听"
  fi
}

ufw_read() { sudo env LC_ALL=C ufw "$@"; }

# Only classify numbered inbound permits. UFW lists IPv4 and IPv6 rules separately.
read_firewall() {
  local line rule dest port allowed=() numbered
  missing=() extras=()
  verbose="$(ufw_read status verbose)" || return 1
  if grep -qx 'Status: inactive' <<<"$verbose"; then
    missing=("${want[@]}")
    return 0
  fi
  grep -qx 'Status: active' <<<"$verbose" || return 1
  numbered="$(ufw_read status numbered)" || return 1
  grep -qx 'Status: active' <<<"$numbered" || return 1
  while IFS= read -r line; do
    rule="${line%%#*}"
    [[ "$rule" =~ ^\[[[:space:]]*[0-9]+\][[:space:]]+(.+)[[:space:]]+(ALLOW|LIMIT)[[:space:]]+IN[[:space:]] ]] || continue
    dest="${BASH_REMATCH[1]}"
    dest="${dest%%[[:space:]]*}"
    case "$dest" in
      OpenSSH) port=22;;
      */tcp) port="${dest%/tcp}";;
      *) port="";;
    esac
    if [[ "$port" =~ ^[0-9]+$ && " ${want[*]} " == *" $port "* ]]; then
      if [[ "$rule" != *"(v6)"* ]]; then allowed+=("$port"); fi
    elif [[ "$dest" =~ ^[0-9]+$ && " ${SSH_PORTS[*]} " == *" $dest "* ]]; then
      warn "SSH 规则同时包含 UDP，请先核对来源限制，手工改为仅 TCP：$line"
      if [[ "$rule" != *"(v6)"* ]]; then allowed+=("$dest"); fi
    else
      extras+=("$line")
    fi
  done <<<"$numbered"
  for port in "${want[@]}"; do
    if [[ " ${allowed[*]} " != *" $port "* ]]; then missing+=("$port"); fi
  done
}

configure_firewall() {
  local port
  for port in "${missing[@]}"; do
    sudo ufw allow "$port/tcp" comment 'TangGou' || return 1
  done
  sudo ufw default deny incoming || return 1
  if grep -qx 'Status: inactive' <<<"$verbose"; then sudo ufw --force enable || return 1; fi
}

show_extra_rules() {
  local line
  [ "${#extras[@]}" -gt 0 ] || return 0
  warn "以下额外入站放行规则不受默认拒绝策略限制，建议全部关闭："
  for line in "${extras[@]}"; do info "$line"; done
}

review_extra_rules() {
  local line index snapshot
  [ "${#extras[@]}" -gt 0 ] || return 0
  show_extra_rules
  if [ "$ROLE" = master ] || [ "$CHECK_ONLY" = 1 ] || [ "$INTERACTIVE" = 0 ]; then
    todo "请用 sudo ufw status numbered 核对并手动移除额外放行规则。"
    return 0
  fi
  info "删除前请另开 SSH 连接确认管理入口可用。不会删除出站或转发规则。"
  if [ "$(ask '输入 DELETE 确认删除上述 Slave 规则，回车保留' '')" != DELETE ]; then
    warn "未删除额外规则，Slave 并非仅放行 SSH"; return 0
  fi
  # Recheck each number before deletion, working backwards to avoid renumbering.
  for ((index=${#extras[@]}-1; index>=0; index--)); do
    line="${extras[index]}"
    snapshot="$(ufw_read status numbered)" || { bad "无法复核 UFW 规则，停止删除"; return 0; }
    if ! grep -Fxq -- "$line" <<<"$snapshot"; then bad "UFW 规则已变化，停止删除，请重新检查"; return 0; fi
    [[ "$line" =~ ^\[[[:space:]]*([0-9]+)\] ]] || die "无法识别 UFW 规则编号"
    sudo ufw --force delete "${BASH_REMATCH[1]}" || { bad "删除 UFW 规则失败，请核对当前规则"; return 0; }
  done
  read_firewall || { bad "无法复核 UFW 状态"; return 0; }
  if [ "${#extras[@]}" -gt 0 ] || [ "${#missing[@]}" -gt 0 ] || ! grep -q '^Default: deny (incoming)' <<<"$verbose"; then
    bad "UFW 复核未通过，请检查剩余规则"
  else
    ok "已删除所选规则，复核未发现额外入站放行规则"
  fi
}

step_firewall() {
  local want=("${SSH_PORTS[@]}") missing=() extras=() verbose saved host
  section "$ROLE 入站防火墙（UFW）与非回环监听"
  if [ "$ROLE" = master ]; then
    want+=(80 443)
    host="$(env_value HOST)"
    if [[ ! "${host:-0.0.0.0}" =~ ^(127\.0\.0\.1|::1|localhost)$ ]]; then
      warn "用户端配置为直连 ${host:-0.0.0.0}:$PORT，建议改用 127.0.0.1 和 BackendService；不会自动放行额外端口。"
    fi
  else
    info "Master 经 SSH 转发 Podman 和隔离服务的 Unix 套接字，无需开放其他端口。"
  fi
  check_external_listeners "${want[@]}"
  if [ "${#SSH_PORTS[@]}" = 0 ]; then bad "未确认 SSH 端口，不修改 UFW，避免中断管理连接"; return 0; fi
  info "目标：默认拒绝入站，仅放行 TCP ${want[*]}。不更改出站策略。"
  command -v ufw >/dev/null || { bad "未安装 UFW，请先安装 ufw"; return 0; }
  CURRENT_STEP="检查 UFW 并配置入站规则"
  need_sudo || { bad "需要 sudo 才能核对 UFW"; return 0; }
  read_firewall || { bad "无法读取 UFW 状态，请检查 sudo ufw status verbose"; return 0; }
  if ! grep -q '^Default: deny (incoming)' <<<"$verbose" || [ "${#missing[@]}" -gt 0 ]; then
    if grep -qx 'Status: inactive' <<<"$verbose"; then
      warn "UFW 未启用，现有规则尚未生效。"
      saved="$(ufw_read show added)" || { bad "无法检查已有 UFW 规则"; return 0; }
      info "启用时将同时生效的已有规则：$saved"
    fi
    if [ "${#missing[@]}" -gt 0 ]; then info "缺少明确的 IPv4 放行规则，拟添加：TCP ${missing[*]}（所有来源）"; fi
    if [ "$CHECK_ONLY" = 1 ] || [ "$INTERACTIVE" = 0 ] ||
       ! [[ "$(ask '请确认 SSH 入口无冲突。是否应用上述规则、默认拒绝其他入站并启用 UFW？(y/n)' n)" =~ ^[Yy]$ ]]; then
      show_extra_rules
      bad "未修改 UFW，入站策略尚未符合要求。请核对 SSH 端口后在交互终端运行初始化。"; return 0
    fi
    configure_firewall || { bad "UFW 配置失败，请核对已应用的规则"; return 0; }
    read_firewall || { bad "无法复核 UFW 状态"; return 0; }
  fi
  if ! grep -q '^Default: deny (incoming)' <<<"$verbose" || [ "${#missing[@]}" -gt 0 ]; then
    bad "UFW 未启用默认拒绝入站或缺少 TCP 放行规则：${missing[*]}"; return 0
  fi
  ok "UFW 已启用，默认拒绝入站，已找到 TCP ${want[*]} 放行规则"
  if grep -Eq '^IPV6=no' /etc/default/ufw 2>/dev/null && [ -r /proc/net/if_inet6 ] && grep -q . /proc/net/if_inet6; then
    warn "UFW 未管理 IPv6，请另行检查 IPv6 防火墙。"
  fi
  review_extra_rules
  info "以上为本机监听和 UFW 规则检查，不代表外部可达；请另行核对来源限制、云安全组和其他防火墙。"
}

# Database: name, user, password → role, database, tables.
step_database() {
  section "PostgreSQL 数据库与表结构"
  mapfile -t TABLES < <(sed -n 's/^CREATE TABLE IF NOT EXISTS \([a-z_]*\).*/\1/p' "$SERVER_DIR/sql/01_schema.sql")
  DB_URL="$(env_get DATABASE_URL)"
  url_part() { python3 -c 'import sys; from urllib.parse import urlsplit, unquote; u = urlsplit(sys.argv[1]); print({"user": unquote(u.username or ""), "password": unquote(u.password or ""), "db": u.path.lstrip("/")}[sys.argv[2]])' "$DB_URL" "$1" 2>/dev/null || true; }
  db_works() { [ -n "$1" ] && [[ "$1" != *CHANGE_ME* ]] && psql "$1" -qtAc 'SELECT 1' >/dev/null 2>&1; }

  KEEP_DB=0
  DB_PENDING=0
  DB_READY=0
  local prompted_db="" reset_db=""
  confirm_reset() {
    if [[ "$(ask "确认清空数据库 '$1' 的全部数据（含用户、智能体和账单）并移除本机托管的智能体安全运行环境？选 n 仅重新配置 (y/n)" n)" =~ ^[Yy]$ ]]; then
      reset_db="$1"
    fi
  }
  if db_works "$DB_URL"; then
    prompted_db="$(url_part db)"
    ok "Server/.env 连接正常：数据库 '$prompted_db'，用户 '$(url_part user)'"
    if [ "$CHECK_ONLY" = 1 ] || ! [[ "$(ask "是否保留当前数据库及其数据？(y/n)" y)" =~ ^[Nn]$ ]]; then
      KEEP_DB=1
    else
      confirm_reset "$prompted_db"
      if [ -n "$reset_db" ]; then info "仅在下方继续使用原库名时才会清空并重建 '$reset_db'"; fi
    fi
  elif [ "$CHECK_ONLY" = 1 ] && [ "$SUDO_STATE" != no ]; then
    pending "创建数据库并配置角色和密码（需要 sudo -u postgres psql）"
    DB_PENDING=1
  elif [ "$CHECK_ONLY" = 1 ]; then
    bad "Server/.env 中的 DATABASE_URL 无法连接数据库"
    todo "$ME 没有 sudo 权限，请管理员创建数据库和角色；运行 ./init.sh 可查看具体步骤"
  fi

  valid_ident() { [[ "$1" =~ ^[a-z_][a-z0-9_]{0,62}$ ]]; }
  if [ "$KEEP_DB" = 0 ] && [ "$CHECK_ONLY" = 0 ]; then
    info "应用需要以下数据表：${TABLES[*]}"
    while :; do DB_NAME="$(ask "数据库名称" "$DB_NAME_DEFAULT")"; valid_ident "$DB_NAME" && break
      info "仅允许小写字母、数字和下划线，不能以数字开头，最多 63 个字符"; [ "$INTERACTIVE" = 1 ] || die "数据库名称无效"; done
    while :; do DB_ROLE="$(ask "数据库用户（PostgreSQL 角色）" "$DB_ROLE_DEFAULT")"; valid_ident "$DB_ROLE" && break
      info "仅允许小写字母、数字和下划线，不能以数字开头，最多 63 个字符"; [ "$INTERACTIVE" = 1 ] || die "数据库角色名称无效"; done
    [ "$DB_ROLE" != postgres ] || die "请使用专用角色，不要使用 postgres 超级用户"
    DB_PASSWORD=""
    if [ "$INTERACTIVE" = 1 ]; then
      while :; do
        read -r -s -p "    角色 '$DB_ROLE' 的密码（留空则随机生成）：" DB_PASSWORD </dev/tty || true; echo
        [ -z "$DB_PASSWORD" ] && break
        if [ "${#DB_PASSWORD}" -lt 12 ]; then info "密码至少需要 12 个字符"; continue; fi
        read -r -s -p "    再次输入密码：" again </dev/tty || true; echo
        [ "$DB_PASSWORD" = "$again" ] && break
        info "两次密码不一致，请重试"
      done
    fi
    if [ -z "$DB_PASSWORD" ]; then DB_PASSWORD="$(random_alnum 32)"; info "已生成随机密码，将保存到 Server/.env"; fi

    CURRENT_STEP="配置 PostgreSQL 角色 $DB_ROLE 和数据库 $DB_NAME（sudo -u postgres psql）"
    setup_db() {
      need_sudo || return 1
      local owner
      owner="$(psql_su -v db="$DB_NAME" <<<"SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = :'db'")" || return 1
      if [ -n "$owner" ] && [ "$owner" != "$DB_ROLE" ]; then
        bad "数据库 $DB_NAME 的所有者为 '$owner'，不是 '$DB_ROLE'，请选择其他库名"; return 1
      fi
      if [ -n "$owner" ] && [ "$DB_NAME" != "$prompted_db" ] &&
         [[ "$(ask "数据库 '$DB_NAME' 已存在，是否保留该库及其数据？(y/n)" y)" =~ ^[Nn]$ ]]; then
        confirm_reset "$DB_NAME"
      fi
      if [ -n "$owner" ] && [ "$DB_NAME" = "$reset_db" ]; then
        # WITH (FORCE): the running service's connections are closed first (PostgreSQL 13+).
        psql_su -v db="$DB_NAME" <<<"SELECT format('DROP DATABASE %I WITH (FORCE)', :'db') \gexec" || return 1
        remove_agent_containers
        info "已删除数据库 $DB_NAME 及全部数据"
      elif [ -n "$owner" ]; then
        info "数据库 $DB_NAME 已存在，保留原有表和数据"
      fi
      if [ -n "$(psql_su -v role="$DB_ROLE" <<<"SELECT 1 FROM pg_roles WHERE rolname = :'role'" || true)" ]; then
        info "角色 $DB_ROLE 已存在，将使用本次设置的密码"
      fi
      # Names and password travel as psql variables on stdin: no command line shows them, and %I / %L quote them.
      psql_su -v role="$DB_ROLE" -v db="$DB_NAME" -v pw="$DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', :'role') WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'role') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L', :'role', :'pw') \gexec
SELECT format('CREATE DATABASE %I OWNER %I ENCODING ''UTF8'' TEMPLATE template0', :'db', :'role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db') \gexec
\connect :"db"
SELECT format('ALTER SCHEMA public OWNER TO %I', :'role') \gexec
SQL
    }
    if fix "$CURRENT_STEP" setup_db; then
      ENCODED="$("$VENV/bin/python" -c 'import sys; from urllib.parse import quote; print(quote(sys.argv[1], safe=""))' "$DB_PASSWORD")"
      DB_URL="postgresql://$DB_ROLE:$ENCODED@127.0.0.1:5432/$DB_NAME"
      if db_works "$DB_URL"; then
        env_stage DATABASE_URL "$DB_URL"
        ok "角色 '$DB_ROLE' 和数据库 '$DB_NAME' 已就绪，DATABASE_URL 将写入 Server/.env"
      else
        bad "无法以 '$DB_ROLE' 通过 127.0.0.1 登录，请检查 pg_hba.conf 是否允许主机连接使用 scram-sha-256"
      fi
    fi
  fi

  if db_works "$DB_URL"; then
    apply_schema() { psql "$DB_URL" -v ON_ERROR_STOP=1 -q -f "$SERVER_DIR/sql/01_schema.sql" >/dev/null 2>&1 || { info "执行 sql/01_schema.sql 失败"; return 1; }; }
    schema_current() {
      [ "$(psql "$DB_URL" -qtAc "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND
            ((table_name = 'agents' AND column_name IN ('profile', 'paused_at', 'console_session'))
             OR (table_name = 'agent_connectors' AND column_name = 'secrets')
             OR (table_name = 'user_containers' AND column_name IN ('host', 'container_name', 'data_dir'))
             OR (table_name = 'agent_settings' AND column_name = 'soul')
             OR (table_name = 'admin_users' AND column_name = 'password_hash')
             OR (table_name = 'admin_sessions' AND column_name = 'digest')
             OR (table_name = 'platform_defaults' AND column_name IN ('config_version', 'default_model_id'))
             OR (table_name = 'platform_defaults' AND column_name = 'policy' AND data_type = 'jsonb')
             OR (table_name = 'platform_models' AND column_name IN ('id', 'token_ciphertext'))
             OR (table_name = 'agents' AND column_name IN ('selected_model_id', 'applied_config_version', 'config_sync_status',
                                                          'config_sync_at', 'config_sync_error'))
             OR (table_name = 'agent_attachments' AND column_name = 'expires_at')
             OR (table_name = 'agent_relay_tokens' AND column_name = 'digest')
             OR (table_name = 'oauth_states' AND column_name = 'link_user_id'))")" = 23 ]
    }
    if schema_current; then ok "表结构符合要求"
    elif fix "创建数据表（sql/01_schema.sql，可重复执行）" apply_schema; then
      if schema_current; then ok "已创建并验证表结构"; else
        # CREATE TABLE IF NOT EXISTS leaves existing tables as they are (no migrations: pre-release).
        bad "现有表结构与 sql/01_schema.sql 不一致"
        todo "请先备份，再次运行 $SETUP_CMD；如需重建空库，对保留数据库选择 n，对清空全部数据选择 y"
        return 0
      fi
    else
      if [ "$CHECK_ONLY" = 1 ]; then DB_PENDING=1; fi
      return 0
    fi
    if [ "$DB_PENDING" = 0 ]; then
      present="$(psql "$DB_URL" -qtAc "SELECT string_agg(table_name, ' ') FROM information_schema.tables WHERE table_schema = 'public'")"
      missing_tables=()
      for t in "${TABLES[@]}"; do [[ " $present " == *" $t "* ]] || missing_tables+=("$t"); done
      if [ "${#missing_tables[@]}" -eq 0 ]; then
        DB_READY=1
        ok "已确认全部 ${#TABLES[@]} 张数据表：${TABLES[*]}"
      else
        bad "缺少数据表：${missing_tables[*]}"; todo "请以 $ME 身份检查：psql \"\$DATABASE_URL\" -f Server/sql/01_schema.sql"; fi
    fi
  elif [ "$DB_PENDING" = 0 ] && [ "$PROBLEMS" = 0 ]; then
    bad "数据库连接已断开，无法验证表结构"
    todo "请检查 PostgreSQL 服务及 DATABASE_URL 后重试"
  fi
}

step_bootstrap() {
  local module="$1" label="$2" args=() rc
  section "$label"
  if [ "$VENV_READY" != 1 ] || [ "$DB_READY" != 1 ]; then
    info "↻ 未检查${label}：请先完成 Python 环境和数据库配置"
    return 0
  fi
  if [ "$module" = policy_setup ] && [ "$ENV_READY" != 1 ]; then
    info "↻ 未检查${label}：请先完成 Server/.env 配置"
    return 0
  fi
  if [ "$module" = policy_setup ] && [ "$PODMAN_API_READY" != 1 ]; then
    info "↻ 未检查${label}：请先恢复用户级 systemd 和 Podman API"
    return 0
  fi
  if [ "$CHECK_ONLY" = 1 ]; then args+=(--check); fi
  show_heading
  if (cd "$SERVER_DIR" && DATABASE_URL="$DB_URL" "$VENV/bin/python" -m "$module" "${args[@]}"); then
    ok "${label}已就绪"
    return 0
  else
    rc=$?
  fi
  if [ "$CHECK_ONLY" = 1 ] && [ "$rc" = 3 ]; then
    pending "初始化${label}"
    info "↻ 待配置：请在交互终端运行 ./init.sh 初始化${label}"
  else
    bad "${label}配置或验证失败"
    todo "请根据上方错误修复配置，再在交互终端运行 ./init.sh"
  fi
}

# Validate the exact file the services will read, then replace it atomically before encrypting tokens.
validate_env() (
  local target="$ENV_FILE" source="$ENV_FILE" key
  if [ "$CHECK_ONLY" = 0 ]; then
    [ -f "$source" ] || source="$SERVER_DIR/.env.example"
    ENV_FILE="$(mktemp "$target.XXXXXX")" || return 1
    trap 'rm -f "$ENV_FILE"' EXIT
    sed 's/\r$//' "$source" > "$ENV_FILE" || return 1
    for key in "${ENV_ORDER[@]}"; do
      env_set "$key" "${ENV_STAGED[$key]}" >/dev/null || return 1
    done
  fi
  cd "$SERVER_DIR" || return 1
  "$VENV/bin/python" -c 'import sys
from pathlib import Path
from config import load_settings, parse_env_file
s = load_settings(parse_env_file(Path(sys.argv[1])))
print(s.public_base_url, "|", s.container_image(), "|", s.agent_data_root)' "$ENV_FILE" || return 1
  if [ "$CHECK_ONLY" = 0 ]; then mv -fT "$ENV_FILE" "$target" || return 1; fi
)

step_write_env() {
  local out
  ENV_READY=0
  section "Multiusermgmt 环境文件（Server/.env）"
  if [ "$VENV_READY" != 1 ] || [ "$DB_READY" != 1 ] || [ "$ENV_PENDING" = 1 ]; then
    info "↻ 待 Python 环境、数据库和必填配置就绪后验证 Server/.env"
    return 0
  fi
  if [ "$CHECK_ONLY" = 0 ] && [ "$PROBLEMS" -gt 0 ]; then
    warn "上方有 $PROBLEMS 个问题，暂不写入 Server/.env"
    if [ "${#ENV_ORDER[@]}" -gt 0 ]; then
      info "尚未保存的配置项：${ENV_ORDER[*]}。下次运行会重新收集配置和数据库密码"
    fi
    todo "请先解决上方标记 ✗ 的问题，再次运行 ./init.sh"
    return 0
  fi
  if ! out="$(validate_env 2>&1)"; then
    bad "验证或写入 Server/.env 失败：${out##*$'\n'}"
    todo "请对照 Server/.env.example 检查配置和目录写入权限后重试"
    return 0
  fi
  ENV_READY=1
  ok "配置验证通过：$out"
  [ "$CHECK_ONLY" = 0 ] || return 0
  ok "已保存 Server/.env，文件权限为 600"
  info "MODEL_CONFIG_KEY 是 Master 的 AES-256-GCM 加密主密钥，用于加解密数据库中的模型 API 密钥和连接器凭据，不下发给 Slave。"
  info "请安全备份 Master:$ENV_FILE 并与数据库备份分开保管。丢失或替换此密钥后，已有密文无法解密。"
}

service_url() {
  local mode port scheme=http
  case "$1" in
    "$FRONT_UNIT") echo "https://127.0.0.1:443/" ;;
    "$ADMIN_UNIT") echo "http://127.0.0.1:8443/api/health" ;;
    "$UNIT_NAME")
      mode="$(env_value TLS_MODE)"; port="$(env_value PORT)"
      if [ "${mode:-off}" != off ]; then scheme=https; port="${port:-443}"; fi
      printf '%s://127.0.0.1:%s/api/health\n' "$scheme" "${port:-8080}" ;;
  esac
}

health_response() {
  local url="$1" response
  local -a options=(-fsk --noproxy '*' --max-time 3)
  if [ "$url" = "https://127.0.0.1:443/" ]; then
    [ "$(curl "${options[@]}" -o /dev/null -w '%{http_code}' "$url")" = 200 ]
  else
    response="$(curl "${options[@]}" "$url")" &&
      grep -qE '"status"[[:space:]]*:[[:space:]]*"ok"' <<<"$response"
  fi
}

service_healthy() {
  local unit="$1" url="$2" deadline=$((SECONDS + $3))
  local -a scope=(--user)
  if [ "$unit" = "$FRONT_UNIT" ]; then scope=(); fi
  while :; do
    if systemctl "${scope[@]}" is-active --quiet "$unit" && health_response "$url"; then return 0; fi
    if (( SECONDS >= deadline )); then return 1; fi
    sleep 1
  done
}

cmd_restart_service() {
  local url logs="journalctl --user" manager=(systemctl --user)
  if [ "$RESTART_UNIT" = "$FRONT_UNIT" ]; then
    manager=(sudo systemctl); logs=journalctl
    if front_uses_project_venv; then
      venv_usable "$FRONT_DIR/.venv" && front_venv_ready ||
        die "BackendService 运行环境未就绪，未重启。请运行 ./init.sh 修复依赖"
    fi
  else
    venv_usable "$VENV" && server_venv_ready ||
      die "用户端和管理端共用环境未就绪，未重启。请运行 ./init.sh 修复依赖"
  fi
  url="$(service_url "$RESTART_UNIT")"
  section "重启 $RESTART_UNIT"
  if ! "${manager[@]}" restart "$RESTART_UNIT" || ! service_healthy "$RESTART_UNIT" "$url" 30; then
    die "$RESTART_UNIT 重启失败或健康检查未通过（$url）。请查看日志：$logs -u $RESTART_UNIT -n 50 --no-pager"
  fi
  ok "已重启 $RESTART_UNIT，健康检查通过：$url"
}

user_unit() {
  local start="$VENV/bin/python server.py" description="Hermes multi-user management"
  if [ "$1" = "$ADMIN_UNIT" ]; then
    description="Tang Gou ManagementConsole"
    start="$VENV/bin/python -m uvicorn server:create_management_app --factory --host 127.0.0.1 --port 8443 --no-proxy-headers --no-access-log"
  fi
  cat <<EOF
[Unit]
Description=$description
Wants=podman.socket
# After podman-restart: at boot the server re-stops containers of paused agents that it revived.
After=podman.socket podman-restart.service postgresql.service

[Service]
WorkingDirectory=$SERVER_DIR
ExecStart=$start
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
}

front_unit() {
  local cert key
  cert="$(env_value TLS_CERT_FILE)"; key="$(env_value TLS_KEY_FILE)"
  [[ "$cert" =~ ^/[a-zA-Z0-9_./+-]+$ && "$key" =~ ^/[a-zA-Z0-9_./+-]+$ &&
     "$FRONT_DIR" =~ ^/[a-zA-Z0-9_./+-]+$ && "$ME" =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ ]] || return 1
  cat <<EOF
# Managed by multiusermgmt/init.sh
[Unit]
Description=Tang Gou BackendService
After=network.target

[Service]
Type=exec
User=$ME
WorkingDirectory=$FRONT_DIR
EnvironmentFile=/etc/backend-service/backend.env
LoadCredential=server.crt:$cert
LoadCredential=server.key:$key
Environment=TLS_CERT_FILE=%d/server.crt TLS_KEY_FILE=%d/server.key
ExecStart=$FRONT_DIR/.venv/bin/python -u $FRONT_DIR/server.py
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
PrivateTmp=yes
UMask=0077
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}

write_unit() {
  local path="$1" text="$2"
  if [[ "$path" == /etc/systemd/system/* ]]; then
    need_sudo && printf '%s\n' "$text" | sudo install -D -m 644 /dev/stdin "$path" &&
      sudo systemctl daemon-reload
  else
    mkdir -p "$(dirname "$path")" && printf '%s\n' "$text" > "$path" && systemctl --user daemon-reload
  fi
}

ensure_unit() {
  local path="$1" text="$2"
  if [ -f "$path" ] && [ "$(cat "$path")" = "$text" ]; then
    ok "systemd 配置与预期一致：$path"
  elif [ "$CHECK_ONLY" = 1 ]; then
    if [[ "$path" == /etc/systemd/system/* && "$SUDO_STATE" = no ]]; then
      bad "需要管理员权限才能写入 $path"
      todo "请管理员安装 BackendService 的 systemd 配置"
    else
      pending "写入 $path"
      info "↻ 待配置：安装时将写入 $path"
    fi
  elif ! [[ "$(ask "是否写入 systemd 配置 $path？(y/n)" y)" =~ ^[Yy]$ ]]; then
    bad "未写入必需的 systemd 配置：$path"
    todo "请核对配置后重新运行 ./init.sh"
  else
    fix "写入 $path" write_unit "$path" "$text" && ok "已写入 $path" || true
  fi
}

front_uses_project_venv() {
  local start
  start="$(systemctl show -p ExecStart --value "$FRONT_UNIT")" || die "无法读取 $FRONT_UNIT 的启动命令"
  [[ "$start" == *"path=$FRONT_DIR/.venv/bin/"* ]]
}

front_venv_ready() {
  [ -f "$FRONT_DIR/server.py" ] || { echo "缺少 $FRONT_DIR/server.py" >&2; return 1; }
  requirements_ready "$FRONT_DIR/.venv" "$FRONT_DIR/requirements-tanggou.txt" || return 1
  "$FRONT_DIR/.venv/bin/python" -I -B -c '
from importlib import import_module
import sys

for name in ("uvicorn", "fastapi", "pydantic", "aiofiles", "multipart", "httpx",
             "websockets.asyncio.client"):
    print(f"    正在验证 BackendService 模块：{name}", file=sys.stderr)
    import_module(name)
'
}

step_front_dependencies() {
  local diagnostic
  section "BackendService 运行依赖"
  FRONT_ENABLED=1
  FRONT_MANAGED=1
  if systemctl cat "$FRONT_UNIT" >/dev/null 2>&1 || [ -e "/etc/systemd/system/$FRONT_UNIT" ]; then
    if ! grep -qxF '# Managed by multiusermgmt/init.sh' "/etc/systemd/system/$FRONT_UNIT" 2>/dev/null; then
      FRONT_MANAGED=0
    fi
  elif [ ! -f "$FRONT_DIR/server.py" ] && [[ "$(env_value PUBLIC_BASE_URL)" != *"$FRONT_PREFIX" ]]; then
    FRONT_ENABLED=0
    info "直连部署：未发现 BackendService，跳过前置服务"
    return 0
  fi
  if [ "$FRONT_MANAGED" = 0 ] && ! front_uses_project_venv; then
    info "前置服务未使用 $FRONT_DIR/.venv，保留自定义运行环境，稍后验证服务状态和 HTTPS"
  elif [ ! -f "$FRONT_DIR/server.py" ] || [ ! -f "$FRONT_DIR/requirements-tanggou.txt" ]; then
    bad "未找到 BackendService 源码或依赖清单：$FRONT_DIR"
    todo "请将 server.py 和 requirements-tanggou.txt 等项目文件部署到 $FRONT_DIR"
  elif ! ensure_venv "$FRONT_DIR/.venv" BackendService; then
    return 0
  elif diagnostic="$(front_venv_ready 2>&1)"; then
    ok "BackendService 虚拟环境和依赖可用：$FRONT_DIR/.venv"
  else
    if [ "$CHECK_ONLY" = 0 ]; then
      install_front_venv
      return 0
    fi
    info "BackendService 依赖清单、版本或导入检查未通过"
    printf '%s\n' "$diagnostic" >&2
    pending "修复 BackendService 的 Python 依赖"
  fi
}

setup_front() {
  local path="/etc/systemd/system/$FRONT_UNIT" text
  if [ "$FRONT_MANAGED" = 1 ]; then
    if [ ! -f /etc/backend-service/backend.env ] && ! sudo -n test -f /etc/backend-service/backend.env 2>/dev/null; then
      if [ "$CHECK_ONLY" = 1 ] && [ "$SUDO_STATE" != no ]; then
        pending "检查或创建 BackendService 私有环境文件"
        info "↻ 待配置：安装时将使用 sudo 检查 /etc/backend-service/backend.env"
      else
        fix --root "检查并按需创建 /etc/backend-service/backend.env" ensure_front_env || true
      fi
    fi
    if text="$(front_unit)"; then
      ensure_unit "$path" "$text"
    elif [ "$CHECK_ONLY" = 1 ] && [ "$TLS_MODE" = off ]; then
      pending "配置 BackendService 证书和系统级服务"
    else
      bad "BackendService 需要证书和私钥，请检查 TLS_CERT_FILE 和 TLS_KEY_FILE"
    fi
  else
    ok "保留现有 $FRONT_UNIT 及其凭据和环境配置"
  fi
  if [[ "$(env_value PUBLIC_BASE_URL)" == *"$FRONT_PREFIX" ]]; then
    [[ "$PORT" =~ ^[0-9]{1,5}$ ]] || { bad "上游端口无效"; return 0; }
    ensure_unit "$path.d/50-multiusermgmt.conf" "[Service]
Environment=AGENT_SERVICE_UPSTREAM=$SCHEME://127.0.0.1:$PORT"
  fi
}

ensure_front_env() {
  need_sudo || return 1
  sudo sh -ec '
    umask 077
    mkdir -p /etc/backend-service
    if [ ! -e /etc/backend-service/backend.env ]; then
      set -C
      token=$(openssl rand -hex 32)
      printf "VALID_TOKEN=%s\n" "$token" > /etc/backend-service/backend.env
    fi'
}

install_front_venv() {
  local python="$FRONT_DIR/.venv/bin/python" rc
  fix "安装 BackendService 唐狗网站和代理依赖" "$python" -I -m pip install -q -r "$FRONT_DIR/requirements-tanggou.txt" || return 0
  if front_venv_ready; then
    ok "BackendService 依赖安装及导入验证通过"
  else
    rc=$?
    bad "BackendService 安装后依赖或导入验证失败（退出码 $rc）"
    todo "请查看上方最后验证的模块及错误信息，并运行 $python -I -m pip check 检查依赖冲突"
  fi
}

configure_unit() {
  local unit="$1"
  section "systemd 单元配置（$unit）"
  if [ "$unit" = "$FRONT_UNIT" ]; then
    info "系统级服务，HTTPS 端口 443，配置和重启需要 sudo"
    setup_front
  else
    info "用户级服务，运行用户 $ME，健康检查：$(service_url "$unit")"
    ensure_unit "$HOME/.config/systemd/user/$unit" "$(user_unit "$unit")"
  fi
  if [ "$CHECK_ONLY" = 1 ]; then step_service "$unit"; fi
}

step_service() {
  local unit="$1" url logs="journalctl --user" timeout=30
  local -a scope=(--user) manager=(systemctl --user)
  section "服务状态与健康检查（$unit）"
  if [ "$unit" = "$FRONT_UNIT" ]; then
    scope=(); manager=(sudo systemctl); logs=journalctl
  elif [ "$USER_MANAGER" != 1 ]; then
    info "↻ 用户级 systemd 不可用，无法检查 $unit"
    return 0
  fi
  url="$(service_url "$unit")"
  if [ "$CHECK_ONLY" = 1 ]; then
    timeout=0
    if ! systemctl "${scope[@]}" is-enabled --quiet "$unit" 2>/dev/null; then
      pending "启用 $unit 开机启动"
      info "↻ 待配置：$unit 未启用开机启动"
    fi
    if ! systemctl "${scope[@]}" is-active --quiet "$unit"; then
      if systemctl "${scope[@]}" is-failed --quiet "$unit"; then
        bad "$unit 启动失败"
        todo "$logs -u $unit -n 50 --no-pager"
      else
        pending "启动 $unit"
        info "↻ 待启动：$unit 未运行，暂时无法检查 $url"
      fi
      return 0
    fi
  elif [ "$PROBLEMS" -gt 0 ]; then
    warn "上方有 $PROBLEMS 个问题，暂不重启 $unit"
    return 0
  elif ! "${manager[@]}" enable "$unit" || ! "${manager[@]}" restart "$unit"; then
    bad "无法启用或重启 $unit"
    todo "$logs -u $unit -n 50 --no-pager"
    return 0
  fi
  if service_healthy "$unit" "$url" "$timeout"; then
    ok "$unit 正在运行，健康检查通过：$url"
  else
    bad "$unit 健康检查失败：$url"
    todo "$logs -u $unit -n 50 --no-pager"
    return 0
  fi
  if [ "$unit" = "$FRONT_UNIT" ] && [[ "$(env_value PUBLIC_BASE_URL)" == *"$FRONT_PREFIX" ]]; then
    local target prefix
    for target in "$UNIT_NAME" "$ADMIN_UNIT"; do
      systemctl --user is-active --quiet "$target" || continue
      prefix="$FRONT_PREFIX"
      if [ "$target" = "$ADMIN_UNIT" ]; then prefix=/ManagementConsole; fi
      if health_response "https://127.0.0.1:443$prefix/api/health"; then
        ok "BackendService 已将 $prefix/ 转发至 $target"
      else
        bad "BackendService 代理检查失败：$prefix/api/health"
        todo "请检查 $FRONT_UNIT 的上游配置和 $target 的运行状态"
      fi
    done
  fi
}

# Where the web service listens, for the summary of a successful setup: LISTEN_LINES.
listen_lines() {
  local port addr host ip
  LISTEN_LINES=("本机监听地址：" "  127.0.0.1:8443（HTTP，ManagementConsole）")
  for port in "${PORTS[@]}"; do
    while read -r addr; do
      if [ -n "$addr" ]; then LISTEN_LINES+=("  $addr  ($SCHEME, $UNIT_NAME)"); fi
    done < <(ss -ltnH "sport = :$port" 2>/dev/null | awk '{print $4}' || true)
  done
  host="$(env_value HOST)"; host="${host:-0.0.0.0}"
  if [ "$host" = 0.0.0.0 ] || [ "$host" = "::" ]; then
    for ip in $(hostname -I 2>/dev/null || true); do
      if [[ "$ip" != *:* ]]; then LISTEN_LINES+=("  直连地址：$SCHEME://$ip:$PORT/"); fi
    done
  else
    LISTEN_LINES+=("  直连地址：$SCHEME://$host:$PORT/")
  fi
  LISTEN_LINES+=("用户端：$(env_value PUBLIC_BASE_URL)/")
  if [[ "$(env_value PUBLIC_BASE_URL)" == *"$FRONT_PREFIX" ]]; then
    local public; public="$(env_value PUBLIC_BASE_URL)"
    LISTEN_LINES+=("管理端：${public%"$FRONT_PREFIX"}/ManagementConsole/")
    LISTEN_LINES+=("  BackendService（$FRONT_UNIT）监听 443，将 $FRONT_PREFIX/ 转发至端口 $PORT")
  fi
}

step_slave_key() {
  section "从机连接与调度"
  if [ -f "$SLAVE_KEY_DEFAULT" ]; then
    ok "连接从机的 SSH 密钥：$SLAVE_KEY_DEFAULT"
  elif [ "$CHECK_ONLY" = 0 ]; then
    make_key() { mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"; ssh-keygen -q -t ed25519 -N '' -C "hermes-mum@$(hostname -s)" -f "$SLAVE_KEY_DEFAULT"; }
    fix "ssh-keygen -t ed25519 -f $SLAVE_KEY_DEFAULT" make_key && ok "已创建 $SLAVE_KEY_DEFAULT" || true
  else
    info "尚未生成从机 SSH 密钥，安装时会自动创建"
  fi
  HOSTS_FILE="$(env_get AGENT_HOSTS_FILE)"
  if [ -z "$HOSTS_FILE" ]; then
    info "单机模式：智能体仅在本机运行"
  elif [ "$ENV_READY" != 1 ]; then
    info "↻ 待服务配置验证通过后检查 Server/$HOSTS_FILE 内的主机"
  else
    info "正在通过 SSH 隧道和 Podman API 检查各主机："
    if probe_out="$(cd "$SERVER_DIR" && "$VENV/bin/python" hosts.py --probe-hosts 2>&1)"; then
      while read -r line; do ok "${line#ok }"; done <<<"$probe_out"
    else
      while read -r line; do
        case "$line" in
          "ok "*) ok "${line#ok }" ;;
          FAILED*) bad "${line#FAILED }" ;;
          *) bad "$line" ;;
        esac
      done <<<"$probe_out"
      todo "请以 $ME 身份在异常从机运行 ./init.sh --check --role slave，确认 $(env_get HERMES_INSTALL_DIR) 下的 Hermes 版本与主机一致，再在本机运行 ./init.sh --check"
    fi
  fi
  if [ -f "$SLAVE_KEY_DEFAULT.pub" ]; then
    info "添加从机（Ubuntu 24.04，用户名和 Hermes 安装路径与本机一致）："
    info "  在从机运行 ./init.sh --slave，输入本机 IP 和 root SSH 密码，自动登记从机。"
    info "  如不能使用 root SSH，在从机运行 ./init.sh --role slave --master-key '$(cat "$SLAVE_KEY_DEFAULT.pub")'，然后在主机执行输出的 --add-slave 命令。"
  fi
}

# ---------------------------------------------------------------------------------------------------
# Slave-only steps
# ---------------------------------------------------------------------------------------------------
step_master_ip() {
  local url
  if [ -z "$MASTER_IP" ]; then
    read -r -p "    请输入 Master 主机 IPv4 地址：" MASTER_IP || usage_error "请通过 --master-ip 指定 Master IPv4 地址"
  fi
  valid_host_ip "$MASTER_IP" || usage_error "请输入有效的 Master IPv4 地址"
  url="https://$MASTER_IP$FRONT_PREFIX"
  if [ "$(env_get PUBLIC_BASE_URL)" != "$url" ]; then
    if [ "$CHECK_ONLY" = 1 ]; then
      bad "从机 Server/.env 应设置 PUBLIC_BASE_URL=$url"
      return 0
    fi
    if [ "$COMMAND" = enable-quota ]; then
      env_stage PUBLIC_BASE_URL "$url"
    else
      ensure_env_file
      env_set PUBLIC_BASE_URL "$url"
    fi
  fi
  ok "Master：PUBLIC_BASE_URL=$url"
}

step_sshd() {
  local sshd_settings streamlocal disabled port session_port="" context=()
  SSH_PORTS=()
  section "$ROLE SSH 服务与管理端口"
  if systemctl is-active --quiet ssh.socket 2>/dev/null || systemctl is-active --quiet ssh 2>/dev/null; then
    ok "sshd 正在运行"
  else
    start_ssh() { need_sudo || return 1; sudo systemctl enable --now ssh; }
    fix --root "sudo systemctl enable --now ssh" start_ssh || return 0
    ok "已启动 sshd"
  fi
  CURRENT_STEP="sudo sshd -T（读取生效的 SSH 配置）"
  if ! need_sudo; then
    warn "无法读取 sshd 配置（需要 sudo）"
    return 0
  fi
  if [ "$ROLE" = slave ]; then context=(-C "user=$ME,host=master,addr=$MASTER_IP"); fi
  if ! sshd_settings="$(sudo sshd -T "${context[@]}")"; then bad "sshd 配置检查失败"; return 0; fi
  while read -r port; do
    [[ "$port" =~ ^[0-9]+$ ]] || continue
    if [ -n "$(ss -H -ltn "sport = :$port")" ]; then SSH_PORTS+=("$port"); fi
  done < <(awk '$1 == "port" {print $2}' <<<"$sshd_settings")
  if [ -n "${SSH_CONNECTION:-}" ]; then
    session_port="${SSH_CONNECTION##* }"
    if ! [[ "$session_port" =~ ^[1-9][0-9]{0,4}$ && "$session_port" -le 65535 ]]; then
      SSH_PORTS=(); bad "无法识别当前 SSH 会话端口"; return 0
    fi
    if [[ " ${SSH_PORTS[*]} " != *" $session_port "* ]]; then
      warn "当前 SSH 会话使用 TCP $session_port，与 sshd 监听配置不同，保留此管理端口"
      SSH_PORTS+=("$session_port")
    fi
  fi
  if [ "${#SSH_PORTS[@]}" = 0 ]; then bad "未发现正在监听的 SSH 端口，请检查 ssh.socket 和 sshd 配置"; return 0; fi
  ok "SSH 管理端口：TCP ${SSH_PORTS[*]}（默认 22）"
  if [ "$ROLE" = master ]; then return 0; fi
  SSH_PORT="${SSH_PORTS[0]}"
  streamlocal="$(awk '$1 == "allowstreamlocalforwarding" {print $2}' <<<"$sshd_settings")"
  disabled="$(awk '$1 == "disableforwarding" {print $2}' <<<"$sshd_settings")"
  if [[ "$streamlocal" =~ ^(yes|all|local)$ ]] && [ "$disabled" != yes ]; then
    ok "sshd 允许 $ME 转发 Unix 套接字（AllowStreamLocalForwarding $streamlocal）"
  else
    allow_streamlocal() {
      need_sudo || return 1
      printf 'Match User %s\n    AllowStreamLocalForwarding local\n    DisableForwarding no\n' "$ME" \
        | sudo tee /etc/ssh/sshd_config.d/50-hermes-mum.conf >/dev/null
      sudo sshd -t && sudo systemctl reload ssh || return 1
      sshd_settings="$(sudo sshd -T "${context[@]}")" || return 1
      grep -Eq '^allowstreamlocalforwarding (yes|all|local)$' <<<"$sshd_settings" &&
        grep -qx 'disableforwarding no' <<<"$sshd_settings"
    }
    fix --root "为 $ME 启用 Unix 套接字转发（/etc/ssh/sshd_config.d/50-hermes-mum.conf）" allow_streamlocal \
      && ok "sshd 已允许套接字转发" || true
  fi
}

step_master_key() {
  section "主机 SSH 公钥"
  AUTH_KEYS="$HOME/.ssh/authorized_keys"
  if [ -z "$MASTER_KEY" ]; then
    if grep -q 'hermes-mum' "$AUTH_KEYS" 2>/dev/null; then ok "$AUTH_KEYS 已包含 hermes-mum 主机公钥"
    else
      bad "$AUTH_KEYS 中没有主机公钥"
      todo "请以 $ME 身份在从机运行：./init.sh --slave --master-ip $MASTER_IP"
    fi
    return 0
  fi
  read -r _ key_blob _ <<<"$MASTER_KEY"
  if grep -qF " $key_blob" "$AUTH_KEYS" 2>/dev/null; then
    ok "$AUTH_KEYS 中已存在该主机公钥"
  else
    # The key may only forward: no shell, no commands, no agent or X11 forwarding.
    add_key() {
      mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh" || return 1
      printf 'restrict,port-forwarding,command="/bin/false" %s\n' "$MASTER_KEY" >> "$AUTH_KEYS" || return 1
      chmod 600 "$AUTH_KEYS"
    }
    fix "将主机公钥写入 $AUTH_KEYS（仅允许转发）" add_key && ok "已添加主机公钥（仅允许转发）" || true
  fi
}

# ---------------------------------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------------------------------
storage_advice() {
  local gib="$1" free size reserve
  read -r free size reserve < <(python3 -I "$SERVER_DIR/quota_setup.py" recommend "$gib") ||
    { bad "无法获取隔离存储的可用空间"; return 0; }
  warn "智能体数据需独立文件系统并启用 prjquota,noexec,nosuid,nodev，实现用户配额和上传隔离。"
  info "镜像所在分区可用 $free GiB，至少为主机保留 $reserve GiB。"
  if [ "$size" = 0 ]; then
    info "保留主机空间后，剩余空间不足以为每用户分配 $gib GiB。请扩容或使用独立文件系统。"
  elif [ -d "$DATA_ROOT/users" ] && [ -n "$(find "$DATA_ROOT/users" -mindepth 1 -print -quit)" ]; then
    info "已检测到用户数据，不支持直接切换存储，请在全新部署时配置隔离存储。"
  else
    info "各主机应使用相同的每用户配额：$SETUP_CMD --enable-loop-quota $size $gib"
    info "将为所有智能体预留 $size GiB，每用户上限 $gib GiB。确认前不会修改磁盘。"
    if [ "$CHECK_ONLY" = 1 ] && [ "$SUDO_STATE" != no ] && [ -z "$DATA_ROOT_ARG" ]; then
      pending "确认隔离存储配置"
      return 0
    fi
    if [ "$CHECK_ONLY" = 0 ] && [ "$INTERACTIVE" = 1 ] && [ "$PROBLEMS" = 0 ] && [ -z "$DATA_ROOT_ARG" ]; then
      LOOP_GIB="$size"
      QUOTA_GIB="$gib"
      configure_loop
      return 0
    fi
  fi
  bad "必须启用隔离存储，请配置回环镜像或使用受保护的 ext4 数据挂载点"
}

relay_endpoint() {
  python3 -I "$SERVER_DIR/isolation.py" relay "$(env_value PUBLIC_BASE_URL)"
}

isolation_ready() {
  local relay pid
  relay="$(relay_endpoint)" || return 1
  cmp -s "$SERVER_DIR/isolation.py" "$QUOTA_HELPER" &&
    systemctl is-enabled --quiet tanggou-isolation.socket &&
    systemctl is-enabled --quiet tanggou-isolation.service &&
    systemctl is-active --quiet tanggou-isolation.socket &&
    systemctl is-active --quiet tanggou-isolation.service &&
    pid="$(systemctl show -p MainPID --value tanggou-isolation.service)" &&
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] &&
    [ "$(awk '/^Uid:/ {print $3}' "/proc/$pid/status")" = 0 ] &&
    python3 -I "$SERVER_DIR/isolation_client.py" "$DATA_ROOT" "$QUOTA_GIB" "$relay"
}

isolation_files() {
  info "系统级隔离组件：/etc/systemd/system/tanggou-isolation.service 和 tanggou-isolation.socket"
  info "systemd 以 root 身份常驻运行，开机自启，失败后 3 秒重启；负责磁盘配额和网络隔离。"
  info "运行命令：/usr/bin/python3 -I $QUOTA_HELPER serve（来自 Server/isolation.py）"
  info "仅通过 /run/tanggou-isolation.sock（0600，属主 $ME）接收请求，不监听 TCP。"
  info "主机策略：/etc/tanggou-quota.json（数据目录、目录 inode、服务用户 UID、每用户配额、内网 HTTPS 中继）"
}

step_quota() {
  section "主机隔离：存储、安全运行环境资源和网络"
  isolation_files
  local relay
  relay="$(relay_endpoint)" || die "PUBLIC_BASE_URL 中的模型中继地址无效"
  if [ -n "$relay" ]; then info "内网访问例外：仅允许模型中继 $relay 的 TCP 连接，其他内网限制不变。"; fi
  if [ "$CHECK_ONLY" = 1 ]; then
    info "仅检查隔离状态，不安装组件或重启服务。"
  else
    info "存储就绪后按需安装隔离组件；检查通过则沿用，不重启。"
  fi
  QUOTA_GIB="$(env_value AGENT_PROJECT_QUOTA_GIB)"
  if [ "${QUOTA_GIB:-0}" = 0 ]; then QUOTA_GIB=5; fi
  if ! valid_gib "$QUOTA_GIB"; then
    bad "AGENT_PROJECT_QUOTA_GIB 无效，需为 1–65536 GiB"
    return 0
  fi
  if [ "$DATA_ROOT" = "$LOOP_ROOT" ] && ! mountpoint -q "${LOOP_ROOT%/data}"; then
    if findmnt --fstab -n -M "${LOOP_ROOT%/data}" >/dev/null; then
      bad "回环存储未挂载到 ${LOOP_ROOT%/data}，请检查镜像并恢复挂载"
    elif [ -n "$DATA_ROOT_ARG" ]; then
      bad "未挂载 $LOOP_ROOT，请在本机运行 ./init.sh --enable-loop-quota TOTAL_GiB $QUOTA_GIB（从机加 --slave）"
    else
      storage_advice "$QUOTA_GIB"
    fi
    return 0
  fi
  if ! findmnt -n -t ext4 -O prjquota,noexec,nosuid,nodev -T "$DATA_ROOT" >/dev/null; then
    if [ "$DATA_ROOT" = "$LOOP_ROOT" ] || [ -n "$DATA_ROOT_ARG" ]; then
      bad "$DATA_ROOT 必须位于启用 prjquota,noexec,nosuid,nodev 的 ext4 挂载点上"
    else
      storage_advice "$QUOTA_GIB"
    fi
    return 0
  fi
  if ! isolation_ready || [ "$(env_value AGENT_PROJECT_QUOTA_GIB)" != "$QUOTA_GIB" ]; then
    if [ "$CHECK_ONLY" = 1 ]; then
      bad "主机隔离未就绪，请运行 $SETUP_CMD 完成配置"
      return 0
    elif [ "$PROBLEMS" != 0 ]; then
      info "↻ 前置检查未通过，已跳过主机隔离安装。请先解决上方错误，再运行 $SETUP_CMD"
      return 0
    fi
    CURRENT_STEP="安装主机隔离服务"
    need_sudo || die "需要管理员权限"
    install_quota
  fi
  ok "tanggou-isolation.service 正在运行：每用户磁盘配额 $QUOTA_GIB GiB（ext4），每安全运行环境上下行各限速 10 Mbps（nftables 固定策略）"
  if [ "$CHECK_ONLY" = 0 ] && [ "$PROBLEMS" = 0 ] && [ "$(env_value AGENT_DATA_ROOT)" != "$DATA_ROOT" ]; then
    if [ "$ROLE" = master ]; then env_stage AGENT_DATA_ROOT "$DATA_ROOT"; else env_set AGENT_DATA_ROOT "$DATA_ROOT"; fi
  fi
}

select_quota_storage() {
  local selected folder
  [ "$INTERACTIVE" = 1 ] || die "请在交互终端选择 ext4 分区，或使用 --data-root DIR 指定已有目录"
  selected="$(python3 -I "$SERVER_DIR/quota_setup.py" select-ext4 </dev/tty)" || die "未选择存储，未修改配置"
  IFS=$'\t' read -r selected_device selected_mount <<<"$selected"
  folder="$(ask "数据目录名称（位于 $selected_mount 下）" tanggou-agents)"
  [[ "$folder" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}$ ]] || usage_error "请填写单层目录名，仅使用字母、数字、下划线、点和连字符"
  DATA_ROOT_ARG="$selected_mount/$folder"
  if [ -z "$QUOTA_GIB" ]; then QUOTA_GIB="$(ask '每用户磁盘配额（GiB）' "$1")"; fi
}

quota_settings() {
  local saved
  section "本机 ext4 项目配额"
  saved="$(env_value AGENT_PROJECT_QUOTA_GIB)"
  [ "${saved:-0}" != 0 ] || saved=5
  if [ "$COMMAND" = enable-quota ] && [ -z "$DATA_ROOT_ARG" ]; then
    local configured
    configured="$(env_value AGENT_DATA_ROOT)"
    if [ "${configured:-$LOOP_ROOT}" = "$LOOP_ROOT" ]; then select_quota_storage "$saved"; fi
  fi
  QUOTA_GIB="${QUOTA_GIB:-$saved}"
  valid_gib "$QUOTA_GIB" || die "AGENT_PROJECT_QUOTA_GIB 无效，需为 1–65536 GiB"
  resolve_data_root
  if [ "$COMMAND" = enable-loop-quota ] && [ "$DATA_ROOT" = "$LOOP_ROOT" ]; then return 0; fi
  if [ -n "${selected_mount:-}" ] && [ ! -e "$DATA_ROOT" ] && [ ! -L "$DATA_ROOT" ]; then return 0; fi
  [ -d "$DATA_ROOT" ] && [ -O "$DATA_ROOT" ] && [ "$(realpath "$DATA_ROOT")" = "$DATA_ROOT" ] ||
    die "请先运行 ./init.sh；AGENT_DATA_ROOT 必须为 $ME 拥有的现有目录的绝对路径"
}

check_storage_switch() {
  local source="$1" target="$2" entry
  [ "$source" != "$target" ] || return 0
  if [ -e "$source/users" ] || [ -L "$source/users" ]; then
    [ -d "$source/users" ] && [ ! -L "$source/users" ] &&
      entry="$(find "$source/users" -mindepth 1 -print -quit)" && [ -z "$entry" ] ||
      die "$source/users 已有用户数据或不可访问，拒绝切换存储（不支持迁移）"
  fi
}

cmd_enable_loop_quota() {
  quota_settings
  isolation_files
  configure_loop
  finish "回环存储已就绪：$DATA_ROOT，总容量 $LOOP_GIB GiB，每用户 $QUOTA_GIB GiB"
}

check_storage_service() {
  local state unit
  [ "$ROLE" = master ] || return 0
  for unit in "$UNIT_NAME" "$ADMIN_UNIT"; do
    [ -f "$HOME/.config/systemd/user/$unit" ] || continue
    state="$(systemctl --user show -p SubState --value "$unit")" ||
      die "无法确定 $unit 状态，请运行 systemctl --user status $unit"
    case "$state" in
      dead|failed) continue ;;
      auto-restart)
        if [ "${1:-}" != recheck ]; then warn "$unit 正在重试启动，配额配置不会接管该服务"; fi ;;
      *) die "$unit 当前状态为 ${state:-未知}，请先运行 systemctl --user stop $UNIT_NAME $ADMIN_UNIT 再修改存储" ;;
    esac
  done
}

configure_loop() {
  check_storage_service
  check_storage_switch "$DATA_ROOT" "$LOOP_ROOT"
  if [ -z "$LOOP_GIB" ]; then
    CURRENT_STEP="检查回环存储"
    need_sudo || die "需要管理员权限"
    LOOP_GIB="$(sudo /usr/bin/python3 -I "$SERVER_DIR/quota_setup.py" image-size)" ||
      die "无法确定回环镜像容量"
  fi
  valid_gib "$LOOP_GIB" && (( LOOP_GIB > QUOTA_GIB )) ||
    usage_error "容量必须满足 USER_GiB < TOTAL_GiB <= 65536"
  info "将在 /var/lib/tanggou-storage/agents.ext4 预留 $LOOP_GIB GiB，每用户配额 $QUOTA_GIB GiB。"
  info "将以 prjquota,noexec,nosuid,nodev 挂载到 /srv/tanggou-agents，备份并更新 /etc/fstab。"
  info "将 AGENT_DATA_ROOT 切换到 $LOOP_ROOT。"
  info "挂载成功后将安装隔离程序、写入主机策略和系统单元，启用并重启隔离套接字和服务。"
  info "不会格式化已有分区或镜像。"
  [ "$(ask '请输入 ENABLE 确认，回车取消' 取消)" = ENABLE ] || die "已取消回环存储配置"
  CURRENT_STEP="配置回环存储"
  need_sudo || die "需要管理员权限"
  if [ "$DATA_ROOT" = "$LOOP_ROOT" ] && { mountpoint -q "${LOOP_ROOT%/data}" || findmnt --fstab -n -M "${LOOP_ROOT%/data}" >/dev/null; }; then
    sudo test -f /var/lib/tanggou-storage/agents.ext4 || die "已配置的回环镜像丢失，请从备份恢复"
  fi
  sudo apt-get install -y quota nftables e2fsprogs util-linux
  sudo /usr/bin/python3 -I "$SERVER_DIR/quota_setup.py" loop "$MY_UID" "$LOOP_GIB" "$QUOTA_GIB"
  sudo systemctl daemon-reload
  check_storage_service recheck
  check_storage_switch "$DATA_ROOT" "$LOOP_ROOT"
  DATA_ROOT="$LOOP_ROOT"
  install_quota
}

cmd_enable_quota() {
  local device mount options features source persistent selected_device="" selected_mount="" probe
  quota_settings
  isolation_files
  info "配额挂载就绪后将安装隔离程序、写入主机策略和系统单元，启用并重启隔离套接字和服务。"
  [ "$DATA_ROOT" != "$LOOP_ROOT" ] || die "回环镜像请使用 --enable-loop-quota TOTAL_GiB USER_GiB"
  check_storage_service
  probe="$DATA_ROOT"
  if [ -n "$selected_mount" ] && [ ! -e "$DATA_ROOT" ]; then probe="$selected_mount"; fi
  [ "$(findmnt -n -o FSTYPE -T "$probe")" = ext4 ] || die "AGENT_DATA_ROOT 需要 ext4 文件系统"
  device="$(findmnt -n -o SOURCE -T "$probe")"
  mount="$(findmnt -n -o TARGET -T "$probe")"
  options="$(findmnt -n -o OPTIONS -T "$probe")"
  [ "$mount" != / ] && findmnt -n -O rw,noexec,nosuid,nodev -T "$probe" >/dev/null ||
    die "请使用独立的 noexec,nosuid,nodev 挂载点或 --enable-loop-quota，禁止将这些选项应用到根分区"
  [ -b "$device" ] || die "需要本地块设备，当前为 $device"
  info "$DATA_ROOT：设备 $device 挂载于 $mount（$options）"
  if [ -n "$selected_mount" ]; then
    [ "$device" = "$selected_device" ] && [ "$mount" = "$selected_mount" ] || die "所选分区挂载状态已变化，请重新选择"
    info "本机角色：$ROLE，目录属主：$ME，每用户额度：$QUOTA_GIB GiB。"
    info "目录不存在时将创建；将检查并按需更新 fstab、安装隔离服务并保存本机配置。"
    [ "$(ask '请输入 ENABLE 确认，回车取消' 取消)" = ENABLE ] || die "已取消，未修改配置"
  fi
  CURRENT_STEP="启用项目配额"
  need_sudo || die "需要管理员权限"
  sudo apt-get install -y quota nftables e2fsprogs
  features="$(sudo env LC_ALL=C tune2fs -l "$device" | sed -n 's/^Filesystem features: *//p')"
  if [[ " $features " != *" project "* || " $features " != *" quota "* ]]; then
    info "请先备份。在救援模式下核对并卸载设备，再执行以下维护操作："
    info "  e2fsck -f $device"
    info "  tune2fs -O project,quota -Q prjquota $device"
    info "  e2fsck -f $device"
    die "缺少 ext4 特性。严禁在已挂载的文件系统上执行上述操作。完成后正常启动并重新运行 --enable-quota $QUOTA_GIB。"
  fi
  if ! sudo env LC_ALL=C tune2fs -l "$device" | grep -E '^Project quota inode: +[1-9]' >/dev/null; then
    die "缺少项目配额 inode。请先备份，在救援模式下对已卸载的设备执行 tune2fs -Q prjquota 后重试。"
  fi
  source="$(findmnt --fstab --evaluate -n -o SOURCE --mountpoint "$mount" || true)"
  [ -b "$source" ] && [ "$(realpath "$source")" = "$(realpath "$device")" ] ||
    die "/etc/fstab 与当前 ext4 挂载点无法唯一匹配，请手动核对"
  persistent="$(findmnt --fstab -n -o OPTIONS --mountpoint "$mount")"
  if [[ ",$persistent," != *,prjquota,* ]]; then
    info "将为 /etc/fstab 中的 $mount 添加 prjquota 选项，并备份和验证配置。"
    [ "$(ask '请输入 ENABLE 确认，回车取消' 取消)" = ENABLE ] || die "未修改 /etc/fstab"
    sudo /usr/bin/python3 -I "$SERVER_DIR/quota_setup.py" fstab "$mount"
    sudo systemctl daemon-reload
  fi
  [[ ",$options," == *,prjquota,* ]] ||
    die "配额尚未生效，请安排重启后重新运行 ./init.sh --enable-quota $QUOTA_GIB"
  check_storage_service recheck
  if [ -n "$selected_mount" ]; then
    [ "$(findmnt -n -o SOURCE --mountpoint "$selected_mount")" = "$selected_device" ] || die "分区挂载状态已变化，已停止"
    if [ ! -e "$DATA_ROOT" ]; then
      sudo mkdir -m 700 -- "$DATA_ROOT"
      sudo chown -h "$MY_UID:$(id -g)" -- "$DATA_ROOT"
    fi
    [ -d "$DATA_ROOT" ] && [ -O "$DATA_ROOT" ] && [ "$(realpath "$DATA_ROOT")" = "$DATA_ROOT" ] &&
      [ "$(findmnt -n -o TARGET -T "$DATA_ROOT")" = "$selected_mount" ] || die "数据目录或挂载点已变化，已停止"
  fi
  install_quota
  finish "已启用本机用户配额：$QUOTA_GIB GiB"
}

install_quota() {
  local relay
  relay="$(relay_endpoint)" || die "PUBLIC_BASE_URL 中的模型中继地址无效"
  findmnt -n -t ext4 -O prjquota,noexec,nosuid,nodev -T "$DATA_ROOT" >/dev/null ||
    die "请使用启用 prjquota,noexec,nosuid,nodev 的独立 ext4 数据挂载点，禁止应用到根分区"
  info "正在安装主机隔离组件：数据目录 $DATA_ROOT，每用户 $QUOTA_GIB GiB。"
  sudo install -d -o root -g root -m 700 /var/lib/tanggou-projects
  sudo install -D -o root -g root -m 644 "$SERVER_DIR/isolation.py" "$QUOTA_HELPER"
  sudo /usr/bin/python3 -I "$SERVER_DIR/quota_setup.py" policy "$DATA_ROOT" "$MY_UID" "$QUOTA_GIB" "$relay"
  info "正在重新加载 systemd，启用并重启 tanggou-isolation.socket 和 tanggou-isolation.service。"
  sudo systemctl daemon-reload
  sudo systemctl enable tanggou-isolation.socket tanggou-isolation.service
  sudo systemctl restart tanggou-isolation.socket tanggou-isolation.service
  isolation_ready || die "主机隔离检查失败，请运行 sudo journalctl -u tanggou-isolation.service -n 50"
  ok "已确认 tanggou-isolation.service 以 root 运行，套接字和配额策略检查通过"
  info "查看状态：systemctl status tanggou-isolation.socket tanggou-isolation.service --no-pager"
  info "查看日志：sudo journalctl -u tanggou-isolation.service -n 50 --no-pager"
  if [ "$COMMAND" = setup ] && [ "$ROLE" = master ]; then
    env_stage AGENT_PROJECT_QUOTA_GIB "$QUOTA_GIB"
    env_stage AGENT_DATA_ROOT "$DATA_ROOT"
  else
    ensure_env_file
    if [ -n "${ENV_STAGED[PUBLIC_BASE_URL]:-}" ]; then env_set PUBLIC_BASE_URL "${ENV_STAGED[PUBLIC_BASE_URL]}"; fi
    env_set AGENT_PROJECT_QUOTA_GIB "$QUOTA_GIB"
    env_set AGENT_DATA_ROOT "$DATA_ROOT"
  fi
}

resolve_data_root() {
  local saved
  saved="$(env_value AGENT_DATA_ROOT)"
  saved="${saved:-$LOOP_ROOT}"
  saved="${saved/#\~/$HOME}"
  DATA_ROOT="${DATA_ROOT_ARG:-$saved}"
  if [ "$DATA_ROOT" != "$saved" ]; then
    if [ "$CHECK_ONLY" = 1 ]; then
      bad "本机配置的数据目录 $saved 与 --data-root $DATA_ROOT 不一致"
    else
      check_storage_switch "$saved" "$DATA_ROOT"
    fi
  fi
}

phase() {
  CHECK_HEADING=""
  printf '\n%s========== %s ==========%s\n' "$B" "$1" "$N"
}

require_setup_ready() {
  if [ "$CHECK_ONLY" = 0 ] && [ "$PROBLEMS" -gt 0 ]; then
    warn "当前阶段未通过，已停止后续配置，不会启动或重启业务服务"
    finish
  fi
}

cmd_setup_master() {
  info "主机：检查公共依赖、各服务配置和运行状态。"
  if [ "$SUDO_STATE" != no ]; then
    warn "$ME 具有 sudo 权限。安全运行环境逃逸可能获得该用户的权限，生产环境建议使用无 sudo 权限的专用账号。"
  fi
  phase "1/5 公共依赖与数据库"
  step_os
  step_packages
  step_rootless
  step_podman
  step_postgres_server
  step_venv
  step_front_dependencies
  require_setup_ready
  step_database
  require_setup_ready

  phase "2/5 Multiusermgmt 用户端"
  step_hermes
  step_base_image
  require_setup_ready
  step_env
  resolve_data_root
  step_data_root
  step_tls
  step_quota
  step_smtp
  step_ports
  step_write_env
  require_setup_ready
  step_bootstrap policy_setup "模型、运行策略与所有用户共享的 Hermes 受管配置"
  step_slave_key
  require_setup_ready
  configure_unit "$UNIT_NAME"
  require_setup_ready

  phase "3/5 ManagementConsole 管理端"
  section "ManagementConsole 管理端（HTTP 127.0.0.1:8443，仅本机）"
  check_listener "$ADMIN_UNIT" 8443
  require_setup_ready
  step_bootstrap management "管理员账号 Admin"
  require_setup_ready
  configure_unit "$ADMIN_UNIT"
  require_setup_ready

  phase "4/5 BackendService 前置服务"
  if [ "$FRONT_ENABLED" = 1 ]; then
    section "BackendService 前置服务（HTTPS 0.0.0.0:443，所有 IPv4 网卡）"
    check_listener "$FRONT_UNIT" 443
    require_setup_ready
    configure_unit "$FRONT_UNIT"
  elif [[ "$(env_value PUBLIC_BASE_URL)" == *"$FRONT_PREFIX" ]]; then
    bad "用户访问地址使用 $FRONT_PREFIX，但未找到 BackendService"
    todo "请将 BackendService 部署到 $FRONT_DIR 后重新运行 ./init.sh"
  else
    info "采用直连模式，跳过前置服务"
  fi
  require_setup_ready
  if [ "$CHECK_ONLY" = 1 ]; then
    phase "5/5 检查结果（未修改配置或重启服务）"
    finish
  fi

  phase "5/5 启用、启动并验证服务"
  step_service "$UNIT_NAME"
  step_service "$ADMIN_UNIT"
  if [ "$FRONT_ENABLED" = 1 ]; then step_service "$FRONT_UNIT"; fi
  listen_lines
  finish "主机安装完成，请用浏览器打开 $(env_value PUBLIC_BASE_URL)/" \
    "${LISTEN_LINES[@]}" \
    "服务日志：journalctl --user -u $UNIT_NAME -u $ADMIN_UNIT -f；journalctl -u $FRONT_UNIT -f" \
    "主机列表：(cd Server && .venv/bin/python hosts.py)    智能体与数据：hosts.py --list-agents"
}

register_slave() (
  local admin fingerprint control target="root@$MASTER_IP" remote MASTER_KEY command
  [[ "$ME" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "服务用户名不适用于 SSH 自动登记"
  fingerprint="$(ssh-keygen -E sha256 -lf /etc/ssh/ssh_host_ed25519_key.pub | awk '{print $2}')" ||
    die "无法读取从机的 Ed25519 主机指纹"
  section "Slave $ADDR → Master $MASTER_IP：读取主机公钥"
  info "临时通过 SSH 登录 Master，以 $ME 身份读取 ~/.ssh/hermes_nodes.pub，供 Master 连接本机 Podman。"
  info "请核对 Master 的 SSH 指纹。密码由 SSH 直接读取，不写入配置。"
  admin="$(ask "Master $MASTER_IP 管理员用户名（仅允许 root）" root)"
  [ "$admin" = root ] || die "仅允许使用 root 登录 Master"
  control="$(mktemp -d /tmp/tanggou-ssh.XXXXXXXX)"
  trap 'if [ -S "$control/socket" ]; then ssh -S "$control/socket" -O exit "$target" >/dev/null 2>&1 || warn "无法关闭 Master SSH 连接"; fi; rmdir "$control"' EXIT
  remote="exec runuser -u $ME -- bash -se"
  MASTER_KEY="$(ssh -T -S "$control/socket" -o ControlMaster=yes -o ControlPersist=60 \
    -o StrictHostKeyChecking=ask -o PreferredAuthentications=password -o ForwardAgent=no \
    "$target" "$remote" <<'REMOTE'
cd "$HOME/multiusermgmt"
test -x ./init.sh && test -f Server/.env && test -x Server/.venv/bin/python || exit 1
cat "$HOME/.ssh/hermes_nodes.pub"
REMOTE
  )" || die "无法登录 Master 或读取 $ME 的公钥，请确认 Master 已完成初始化并允许 root 密码登录"
  valid_master_key "$MASTER_KEY" || die "Master 返回的服务用户公钥无效"
  ok "已取得 Master 公钥，接下来在 Slave $ADDR 核对 SSH 转发授权"
  step_master_key
  require_setup_ready
  # Quote the arguments for the service user's Bash, never for the remote root shell.
  printf -v command ' %q' "${SLAVE_ARGS[@]}"
  section "Master $MASTER_IP 远程输出开始（SSH → runuser -u $ME）"
  info "执行：cd ~/multiusermgmt && ./init.sh$command"
  info "目的：由 Master 验证从机、发布受管配置、保存节点清单，并重启已运行的用户端和管理端。"
  {
    printf '%s\n' 'cd ~/multiusermgmt'
    printf 'export EXPECTED_SLAVE_FINGERPRINT=%q\n' "$fingerprint"
    # ssh -T has no remote tty; carry the local display choice, not interactive input.
    if [ -n "$G" ]; then printf '%s\n' 'export TANGGOU_SSH_COLOR=1'; fi
    printf 'exec ./init.sh%s\n' "$command"
  } | ssh -T -S "$control/socket" -o BatchMode=yes -o StrictHostKeyChecking=yes \
    "$target" "$remote" || die "Master $MASTER_IP 远程执行失败，已返回 Slave $ADDR，请检查上方指纹、节点配置及服务日志"
  section "Master $MASTER_IP 远程输出结束，返回 Slave $ADDR"
)

cmd_setup_slave() {
  info "从机：检查 Podman、智能体存储和 SSH 访问。"
  step_os
  step_packages
  step_rootless
  step_podman
  require_setup_ready
  if [ "$CHECK_ONLY" = 0 ]; then step_hermes; require_setup_ready; fi
  step_base_image
  require_setup_ready
  resolve_data_root
  step_data_root
  step_quota
  step_sshd
  step_firewall
  if [ "$CHECK_ONLY" = 1 ]; then step_master_key; finish; fi
  require_setup_ready
  ADDR="$(ip -4 route get "$MASTER_IP" | awk 'NR==1 {for(i=1;i<NF;i++) if ($i=="src") print $(i+1)}')"
  [ -n "$ADDR" ] && [ "$ADDR" != "$MASTER_IP" ] || die "无法确定连接 Master 的从机 IPv4 地址，请核对 Master IP 和路由"
  NAME="$(hostname -s | tr '[:upper:]_' '[:lower:]-' | tr -cd 'a-z0-9-' | cut -c1-32)"
  [[ "$NAME" =~ ^[a-z0-9][a-z0-9-]{0,31}$ && "$NAME" != local ]] || die "从机主机名无效，请使用有效的节点名称"
  SLAVE_ARGS=(--add-slave "$ADDR" --slave-hostname "$NAME" --slave-uid "$MY_UID" --ssh-port "$SSH_PORT" --slave-data-root "$DATA_ROOT")
  if [ -z "$MASTER_KEY" ]; then
    register_slave
    finish "从机 $NAME 已在 Master $MASTER_IP 登记"
  fi
  step_master_key
  MEM_GIB="$(awk '/MemTotal/ {printf "%.1f", $2 / 1048576}' /proc/meminfo)"
  finish "从机已就绪" \
    "本机：$ADDR，$(nproc) 个 CPU，内存 $MEM_GIB GiB。请在主机上核对以下密钥指纹：" \
    "  $(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null || echo 'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub')" \
    "请在与主机 HERMES_INSTALL_DIR 相同的路径安装相同版本的 Hermes，--add-slave 会进行验证。" \
    "然后在主机的 multiusermgmt/ 目录运行：" \
    "  ./init.sh$(printf ' %q' "${SLAVE_ARGS[@]}")"
}

save_nodes() {
  local message="$1"
  shift
  (cd "$SERVER_DIR" && "$VENV/bin/python" -u hosts.py "$@") |
    sed -u "s/^  ✓/  ${G}✓${N}/" || die "节点配置未保存，请检查上方提示"
  if [ -z "${AGENT_HOSTS_FILE:-}" ] && [ -z "$(env_get AGENT_HOSTS_FILE)" ]; then
    env_set AGENT_HOSTS_FILE hosts.json
  fi
  if [ "$DEFER_RESTART" = 0 ]; then
    section "Master 应用节点配置"
    info "仅对运行中的服务执行 systemctl --user restart，让用户端和管理端重新加载节点清单。"
    restart_service_if_running "$message"
  fi
  finish "$message"
}

cmd_add_slave() {
  local port_part="" url
  SL_PORT="${SL_PORT:-22}"
  SL_UID="${SL_UID:-$MY_UID}"
  ADD_SLAVE_NAME="${ADD_SLAVE_NAME:-slave-${SL_HOST//./-}}"
  [ "$SL_PORT" = 22 ] || port_part=":$SL_PORT"
  url="ssh://$ME@$SL_HOST$port_part/run/user/$SL_UID/podman/podman.sock"
  section "登记或更新从机 $SL_HOST（$ADD_SLAVE_NAME）"
  [ -x "$VENV/bin/python" ] && [ -f "$ENV_FILE" ] || die "请先运行 ./init.sh 配置主机"
  SL_SPEC="$SL_HOST"; [ "$SL_PORT" = 22 ] || SL_SPEC="[$SL_HOST]:$SL_PORT"
  [ -f "$SLAVE_KEY_DEFAULT" ] || die "缺少 $SLAVE_KEY_DEFAULT，请先在主机运行 ./init.sh"
  ok "SSH 密钥：$SLAVE_KEY_DEFAULT"

  # The tunnel insists on a known host key (StrictHostKeyChecking=yes); trust it once, after a fingerprint check.
  if [ -n "${EXPECTED_SLAVE_FINGERPRINT:-}" ]; then
    local scanned fingerprint known
    info "ssh-keyscan：读取 $SL_HOST:$SL_PORT 的 Ed25519 主机公钥，与 Slave 提交的指纹比对。"
    scanned="$(ssh-keyscan -T 10 -p "$SL_PORT" -t ed25519 "$SL_HOST" 2> >(sed '/^# .* SSH-/d' >&2))" ||
      die "无法读取从机 SSH 主机密钥"
    [[ -n "$scanned" && "$scanned" != *$'\n'* ]] || die "从机 SSH 主机密钥不唯一"
    fingerprint="$(ssh-keygen -E sha256 -lf - <<<"$scanned" | awk '{print $2}')"
    [ "$fingerprint" = "$EXPECTED_SLAVE_FINGERPRINT" ] || die "从机 SSH 指纹不匹配，拒绝登记"
    if known="$(ssh-keygen -F "$SL_SPEC" -f "$HOME/.ssh/known_hosts" 2>/dev/null)"; then
      grep -qF " ${scanned#* }" <<<"$known" || die "known_hosts 中的从机密钥与当前指纹不符，请人工核对"
    else
      (umask 077; printf '%s\n' "$scanned" >> "$HOME/.ssh/known_hosts")
    fi
    ok "已核对 $SL_SPEC 的 SSH 指纹并确认 known_hosts：$fingerprint"
  elif ssh-keygen -F "$SL_SPEC" >/dev/null 2>&1; then
    ok "$HOME/.ssh/known_hosts 中已存在 $SL_SPEC 的主机密钥"
  elif [ "$DEFER_RESTART" = 1 ] || [ "$INTERACTIVE" != 1 ]; then
    die "尚未信任该从机，请先在主机上以服务用户核对 SSH 主机指纹并加入 known_hosts"
  else
    keys="$(ssh-keyscan -T 10 -p "$SL_PORT" -t ed25519,ecdsa,rsa "$SL_HOST" 2>/dev/null || true)"
    [ -n "$keys" ] || die "无法连接 $SL_HOST:$SL_PORT 的 SSH 服务"
    info "$SL_HOST 提供的主机密钥指纹："
    while read -r line; do info "  $line"; done < <(ssh-keygen -lf - <<<"$keys")
    info "请在从机执行以下命令核对指纹：for k in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf \$k; done"
    [[ "$(ask "指纹是否与从机上的一致？(y/n)" n)" =~ ^[Yy] ]] || die "未信任该主机，未做任何更改"
    mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"
    printf '%s\n' "$keys" >> "$HOME/.ssh/known_hosts"; chmod 600 "$HOME/.ssh/known_hosts"
    ok "已将 $SL_SPEC 的主机密钥添加到 ~/.ssh/known_hosts"
  fi

  args=(--add-host "$ADD_SLAVE_NAME" "$url" --identity "$SLAVE_KEY_DEFAULT")
  [ -z "$SLAVE_DATA_ROOT" ] || args+=(--data-root "$SLAVE_DATA_ROOT")
  [ -z "$MAX_AGENTS_ARG" ] || args+=(--max-agents "$MAX_AGENTS_ARG")
  info "执行：Server/.venv/bin/python -u Server/hosts.py$(printf ' %q' "${args[@]}")"
  info "通过 SSH 隧道检查 Slave 的 Podman、镜像、数据目录和 Hermes，发布受管配置后按 IP 新增或更新节点。"
  save_nodes "已保存从机 $SL_HOST 的配置" "${args[@]}"
}

cmd_set_hermes_dir() {
  section "智能体使用的 Hermes 安装目录"
  [ -d "$HERMES_DIR_ARG" ] || die "目录不存在：$HERMES_DIR_ARG"
  local dir old
  dir="$(cd "$HERMES_DIR_ARG" && pwd)"
  if ! check_hermes_install "$dir"; then finish "Hermes 安装不可用"; fi
  old="$(env_get HERMES_INSTALL_DIR)"
  if [ "$old" = "$dir" ]; then
    ok "Server/.env 已使用 $dir"
  else
    ensure_env_file
    env_set HERMES_INSTALL_DIR "$dir"
    ok "HERMES_INSTALL_DIR=$dir（原值：${old:-未设置}）"
    if [ -n "$old" ]; then
      info "已有智能体安全运行环境在重建前仍使用 $old，请暂时保留该目录"
    fi
    restart_service_if_running "新智能体将使用 $dir"
  fi
  finish "已设置 Hermes 安装目录" "每台从机都需要在 $dir 安装相同版本的 Hermes。"
}

cmd_build_base_image() {
  step_os
  section "智能体基础镜像"
  check_podman_version
  # A failed rebuild keeps the old image: podman import only retags on success.
  fix "在本机构建 $BASE_IMAGE（debootstrap + podman import）" build_base_image && ok "已构建 $BASE_IMAGE" || true
  test_base_image
  finish "已重建基础镜像" \
    "已有智能体安全运行环境在重建前仍使用旧镜像。"
}

step_user
if [ "$ROLE" = slave ]; then step_master_ip; fi
if [[ "$COMMAND" =~ ^(add-slave|configure-node|remove-slave)$ ]]; then
  [ -x "$VENV/bin/python" ] && [ -f "$ENV_FILE" ] || die "请先运行 ./init.sh 配置主机"
  exec 9<"$SERVER_DIR"
  flock -n 9 || die "正在更新节点配置，请稍后再试"
fi
case "$COMMAND" in
  setup|check)      if [ "$ROLE" = slave ]; then cmd_setup_slave; else cmd_setup_master; fi ;;
  restart-service)  cmd_restart_service ;;
  add-slave)        cmd_add_slave ;;
  configure-node)   save_nodes "已保存节点 '$NODE_NAME'" --configure-host "$NODE_NAME" ;;
  remove-slave)     save_nodes "已移除从机 $SL_HOST" --remove-host "$SL_HOST" ;;
  set-hermes-dir)   cmd_set_hermes_dir ;;
  build-base-image) cmd_build_base_image ;;
  enable-quota)     cmd_enable_quota ;;
  enable-loop-quota) cmd_enable_loop_quota ;;
esac
