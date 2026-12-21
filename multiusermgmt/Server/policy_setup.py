"""Publish the first platform policy or validate an existing publication."""

import argparse
import getpass
from contextlib import closing
import sys
import warnings
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from pydantic import ValidationError

from agent_runtime import MANAGED_DIR, PodmanRuntime
from config import load_settings
from policy import Policy, read_policy, save_policy, sync_hosts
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


def token() -> str:
    # Never let getpass fall back to visible stdin.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        while True:
            value = getpass.getpass("    API 密钥（用于上游认证，仅加密存入数据库，不回显）：").strip()
            if value:
                return value
            print("    密钥不能为空。")


def prompt_model() -> dict:
    return {
        "id": uuid4(),
        "name": ask("显示名称（用户选模型时看到的名称）", "通义千问"),
        "version": ask("版本（帮助用户区分同名模型）", "Qwen4-Max"),
        "model": ask("上游模型 ID（请求中的 model，须与供应商一致）", "qwen4-max"),
        "base_url": ask("API 地址（OpenAI格式）（如 https://api.example.com/v1，自动追加 /chat/completions）"),
        "api_token": token(),
        "enabled": yes("启用模型（启用后用户才可选择）", True),
        "description": ask("模型说明（帮助用户选择，回车留空）", ""),
        "supports_vision": yes("支持视觉（允许发送图片）"),
        "supports_tools": yes("支持工具调用（允许模型操作工具）", True),
        "supports_reasoning": yes("支持推理（允许使用模型的推理能力）"),
    }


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
            Policy.model_validate(current)
            print("已验证现有模型和运行策略，保留管理端保存的配置。")
        elif check:
            sys.exit(3)
        else:
            if not sys.stdin.isatty():
                sys.exit("尚未发布平台策略，请在交互终端运行 ./init.sh。")
            conn.rollback()
            save_policy(conn, SecretBox(settings.model_config_key), prompt_policy())
            print("模型和运行策略已写入数据库。")
    action = "只读校验" if check else "发布并校验"
    if settings.tls_cert_file:
        print("    自签名证书仅发布公开证书 relay.crt，供 Hermes 校验中继 HTTPS；不发布私钥。")
    for host in settings.hosts():
        print(f"    {action}全局 config.yaml 和 .env：{host.name}:{settings.data_root(host.name)}/managed"
              f" → 所有用户的安全运行环境 {MANAGED_DIR}（只读）")
    with closing(PodmanRuntime(settings)) as runtime:
        failed = sync_hosts(settings, runtime, check=check)
    if failed:
        sys.exit(f"全局受管配置{action}失败：{'、'.join(failed)}。请检查主机、镜像和数据目录后重新运行 ./init.sh。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅验证已发布的策略")
    args = parser.parse_args()
    try:
        setup(args.check)
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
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
