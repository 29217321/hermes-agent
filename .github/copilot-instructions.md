# Copilot instructions for this workspace

## Edit scope

- In this repository, change files only under `multiusermgmt/` (the Tang Gou multi-user agent platform).
- Do not modify any other Hermes Agent code in this repository (everything outside `multiusermgmt/`): the
  platform runs an unmodified Hermes Agent and integrates with it only through configuration, mounts,
  environment variables and the `hermes` CLI (e.g. `hermes config set`).
- The sibling repository `BackendService` (the website's HTTPS front service on port 443) may also be changed.
- Exception: this instructions file itself.

本工作空间只修改 `multiusermgmt/` 目录和 BackendService 仓库；hermes-agent 中 `multiusermgmt/` 以外的代码一律不要改动。
