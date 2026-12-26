"""Initialize the platform policy, maintain its model catalog or verify publication."""

import argparse
from contextlib import closing
import sys
from uuid import uuid4

import psycopg
from cryptography import x509
from psycopg.rows import dict_row
from pydantic import ValidationError

from agent_runtime import MANAGED_DIR, PodmanRuntime
from config import load_settings
from masked_input import masked_input
from policy import CatalogEntry, Policy, read_policy, relay_certificate, save_policy, sync_hosts
from secretbox import SecretBox


def ask(label: str, default: str | None = None, choices: tuple[str, ...] = ()) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        value = input(f"    {label}{suffix}：").strip() or default
        if value is not None and (not choices or value in choices):
            return value
        print("    请选择：" + "、".join(choices) if choices else "    此项不能为空。")


def yes(label: str, default: bool = False) -> bool:
    return ask(f"{label} (y/n)", "y" if default else "n", ("y", "n")) == "y"


def number(label: str, default: int | float | None, low: int | float, high: int | None = None):
    bounds = f"{low}–{high}" if high is not None else f"≥{low}"
    while True:
        raw = ask(f"{label}（{bounds}）", None if default is None else str(default))
        try:
            value = float(raw) if isinstance(default, float) else int(raw)
        except ValueError:
            print("    请输入有效数字。")
            continue
        if low <= value and (high is None or value <= high):
            return value
        print(f"    取值范围：{bounds}")


def token(keep: bool = False) -> str | None:
    hint = "回车保留原密钥" if keep else "新增模型或更换地址时必填"
    while True:
        value = masked_input(f"    API 密钥（{hint}，加密存储，以 * 显示）：").strip()
        if value or keep:
            return value or None
        print("    密钥不能为空。")


def prompt_model(existing: CatalogEntry | None = None) -> dict:
    name = ask("显示名称（用户选模型时看到的名称）", existing.name if existing else "通义千问")
    version = ask("版本（帮助用户区分同名模型）", existing.version if existing else "Qwen4-Max")
    model = ask("上游模型 ID（须与供应商一致）", existing.model if existing else "qwen4-max")
    url = ask("API 地址（OpenAI 格式，如 https://api.example.com/v1，自动追加 /chat/completions）",
              existing.base_url if existing else None).rstrip("/")
    return {
        "id": existing.id if existing else uuid4(),
        "name": name, "version": version, "model": model, "base_url": url,
        "api_token": token(keep=existing is not None and url == existing.base_url),
        "key_set": existing.key_set if existing else False,
        "enabled": yes("启用模型（启用后用户才可选择）", existing.enabled if existing else True),
        "description": ask("模型说明（帮助用户选择）", existing.description if existing else ""),
        "supports_vision": yes("支持视觉（允许发送图片）", existing.supports_vision if existing else False),
        "supports_tools": yes("支持工具调用（允许模型操作工具）", existing.supports_tools if existing else True),
        "supports_reasoning": yes("支持推理（允许使用模型的推理能力）", existing.supports_reasoning if existing else False),
    }


def prompt_catalog(current: Policy) -> Policy:
    print("\n已配置的模型（编号、名称、版本、状态）：")
    for index, entry in enumerate(current.models, 1):
        default = "（默认）" if entry.id == current.default_model_id else ""
        print(f"    {index}. {entry.name}  {entry.version}  {'启用' if entry.enabled else '停用'}{default}")
    print("请选择操作：\n    0. 保留现有配置，继续初始化（默认）\n    1. 添加模型"
          "\n    2. 修改已有模型及 API 密钥\n    3. 修改默认模型")
    action = ask("请输入选项", "0", ("0", "1", "2", "3"))
    if action == "0":
        return current
    data = current.model_dump()
    if action == "1":
        data["models"].append(prompt_model())
    else:
        choices = tuple(str(i) for i, m in enumerate(current.models, 1) if action == "2" or m.enabled)
        if not choices:
            print("没有可选模型，请先添加或启用模型。")
            return current
        label = "要修改的模型编号" if action == "2" else "默认模型编号（仅限启用的模型）"
        index = int(ask(label, choices=choices)) - 1
        selected = current.models[index]
        if action == "3":
            data["default_model_id"] = selected.id
        else:
            print("回车保留原值。更换 API 地址时必须输入新密钥。")
            updated = prompt_model(selected)
            if selected.id == current.default_model_id and not updated["enabled"]:
                sys.exit("不能停用当前默认模型，请先修改默认模型。本次修改未保存。")
            data["models"][index] = updated
    if not current.default_model_id:
        data["default_model_id"] = next((m["id"] for m in data["models"] if m["enabled"]), None)
    return Policy.model_validate(data)


def prompt_policy() -> Policy:
    print("首次设置 OpenAI 兼容模型和运行策略。回车采用方括号内的默认值。")
    models = []
    while True:
        print(f"\n模型 {len(models) + 1}")
        models.append(prompt_model())
        enabled = [m for m in models if m["enabled"]]
        if not enabled:
            print("至少需要一个启用的模型，请继续添加。")
        elif not yes("继续添加其他模型"):
            break

    for index, model in enumerate(enabled, 1):
        print(f"    {index}. {model['name']} ({model['version']})")
    choice = number("默认模型编号（用户未指定模型时使用）", 1, 1, len(enabled))
    print("\n运行策略")
    data = {
        "config_version": 0,
        "models": models,
        "default_model_id": enabled[choice - 1]["id"],
        "timezone": ask("时区（影响定时任务和时间显示）", "Asia/Shanghai"),
        "approvals": ask("操作审批（manual 人工确认，smart 智能判断，off 不审批）",
                         "manual", ("manual", "smart", "off")),
        "max_turns": number("单次任务最大轮数（越高可执行越多步骤，费用也可能增加）", 60, 1, 500),
        "memory_mb": number("安全运行环境内存上限（MB，过低可能导致任务被终止）", 2048, 256, 1048576),
        "cpus": number("安全运行环境 CPU 核数上限（越低计算越慢）", 1.0, 0.1, 256),
        "pids": number("安全运行环境进程数上限（过低可能无法启动新进程）", 512, 16, 65536),
        "timeout": number("执行超时（秒，超时终止任务）", 900, 10, 86400),
    }
    disabled = ask("禁用工具集（逗号分隔，所列工具集不可用，回车不禁用）", "")
    data["disabled_toolsets"] = [name.strip() for name in disabled.split(",") if name.strip()]
    return Policy.model_validate(data)


def setup(check: bool) -> None:
    settings = load_settings()
    if not settings.public_base_url.startswith("https://"):
        sys.exit("模型转发需要安全运行环境可访问的 HTTPS 地址，请检查 PUBLIC_BASE_URL。")
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        current = read_policy(conn)
        if current["config_version"] != 0:
            current.pop("updated_at", None)
            policy = Policy.model_validate(current)
            conn.rollback()
            updated = prompt_catalog(policy) if not check and sys.stdin.isatty() else policy
            if updated != policy:
                save_policy(conn, SecretBox(settings.model_config_key), updated)
                print("已更新模型配置，保留现有运行策略。")
            else:
                print("已验证现有模型和运行策略，保留原配置。")
        elif check:
            sys.exit(3)
        else:
            if not sys.stdin.isatty():
                sys.exit("尚未发布平台策略，请在交互终端运行 ./init.sh。")
            conn.rollback()
            save_policy(conn, SecretBox(settings.model_config_key), prompt_policy())
            print("模型和运行策略已写入数据库。")
    action = "只读校验" if check else "发布并校验"
    for host in settings.hosts():
        print(f"    {action}全局 config.yaml 和 .env：{host.name}:{settings.data_root(host.name)}/managed"
              f" → 所有用户的安全运行环境 {MANAGED_DIR}（只读）")
    with closing(PodmanRuntime(settings)) as runtime:
        failed = sync_hosts(settings, runtime, check=check)
    if failed:
        sys.exit(f"全局受管配置{action}失败：{'、'.join(failed)}。请检查主机、镜像和数据目录后重新运行 ./init.sh。")
    public = relay_certificate(settings)
    if public:
        cert = x509.load_pem_x509_certificate(public.encode("ascii"))
        print(f"    Master 已有自签名证书：{settings.tls_cert_file}；TLS 私钥：{settings.tls_key_file}（不下发）。")
        print(f"    签发者：{cert.issuer.rfc4514_string()}；证书生效时间：{cert.not_valid_before_utc.isoformat()}。")
        print("    私钥由配置 HTTPS 的一方预先生成，证书不记录实际操作人和私钥生成时间。")
        print("    本步骤不生成密钥。Master 在发布策略时从证书中提取公开部分，供 Hermes 验证模型中继 HTTPS 身份。")
        for host in settings.hosts():
            print(f"  ✓ 已{action} {host.name}:{settings.data_root(host.name)}/managed/relay.crt"
                  f" → 容器内 {MANAGED_DIR}/relay.crt（只读）")
    else:
        print("    未使用自签名中继证书，Hermes 使用系统信任库验证 HTTPS，无需发布 relay.crt。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅验证已发布的策略")
    args = parser.parse_args()
    if not args.check and sys.stdin.isatty() and sys.stdout.isatty():
        # Use Readline for input(): the terminal's own erase can count bytes or leave half a CJK glyph.
        import readline

        readline.set_auto_history(False)
    try:
        setup(args.check)
    except (EOFError, KeyboardInterrupt):
        sys.exit("输入中断或终端无法隐藏密钥，已取消设置。")
    except ValidationError as exc:
        # Validation input and exception messages can contain provider keys.
        for error in exc.errors(include_input=False, include_context=False):
            field = ".".join(map(str, error["loc"])) or "平台策略"
            print(f"{field} 校验失败：{error['type']}", file=sys.stderr)
        sys.exit(1)
    except (psycopg.Error, ValueError):
        sys.exit("平台策略读取或保存失败，请检查数据库、模型配置及加密密钥。")


if __name__ == "__main__":
    main()
