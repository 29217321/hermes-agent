# Copilot instructions for this workspace

## Edit scope

- In this repository, change files only under `multiusermgmt/` (the Tang Gou multi-user agent platform).
- Do not modify any other Hermes Agent code in this repository (everything outside `multiusermgmt/`): the
  platform runs an unmodified Hermes Agent and integrates with it only through configuration, mounts,
  environment variables and the `hermes` CLI (e.g. `hermes config set`).
- The sibling repository `BackendService` (the website's HTTPS front service on port 443) may also be changed.
- Exception: this instructions file itself.

本工作空间只修改 `multiusermgmt/` 目录和 BackendService 仓库；hermes-agent 中 `multiusermgmt/` 以外的代码一律不要改动。

## No upgrades or backward compatibility (pre-release)

- multiusermgmt is still in development and no earlier version was ever deployed. Design and implement for a
  fresh deployment only: no database migrations, no detection or conversion of older schemas, data, config or
  containers, and no compatibility code for earlier versions of this system. Change `sql/01_schema.sql` in place.
- Getting the first version working is the priority.

本系统还在开发中，早期版本没有部署使用：设计和实现都不考虑旧版本升级和兼容问题，先把第一版开发出来。
