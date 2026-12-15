# AgentConnector (Windows client)

AgentConnector runs on the user's Windows PC. It keeps a QUIC tunnel to the
DesktopConnector server and serves the server's file requests (list, stat, read
ranges, write files) for the folders the user chose to share, and nothing else.

**One program**: `AgentConnector.exe`.
* Without arguments it opens the WinUI 3 desktop window.
* With arguments it is a command-line tool (headless agent, checks, connectivity test).
* It is published as **one self-contained executable** that contains:
  * the .NET 8 runtime;
  * all managed dependencies (ReadyToRun-precompiled);
  * the Windows App SDK / WinUI 3 runtime;
  * MsQuic.

  Nothing has to be installed on the target PC.

## Projects

| Project | Purpose |
|---|---|
| `src/AgentConnector.Core` | Protocol (generated from `proto/dcp/v1/dcp.proto` by Grpc.Tools), QUIC tunnel (System.Net.Quic / MsQuic), path guard, file service, certificates, token handling, reconnect loop, connectivity test, build info |
| `src/AgentConnector` | The executable: WinUI 3 window (`MainWindow.xaml`), command-line mode (`Cli.cs`), self-test |

## Build and publish

```
powershell -ExecutionPolicy Bypass -File build.ps1        # build + publish -> dist\AgentConnector.exe
powershell -ExecutionPolicy Bypass -File build.ps1 -NoPublish
```

* The .NET 8 SDK is pinned by `global.json`. Packages: Microsoft.WindowsAppSDK.WinUI 2.7.2 (WinUI component only, without the AI/ML/Search/Widgets parts), Google.Protobuf, Grpc.Tools.
* The publish settings live in `src/AgentConnector/AgentConnector.csproj`:
  * `PublishSingleFile`, `SelfContained`, `WindowsAppSDKSelfContained`, `WindowsPackageType=None`;
  * `IncludeAllContentForSelfExtract`, so WinUI's resources.pri and native DLLs are inside the exe;
  * `EnableCompressionInSingleFile`;
  * `PublishReadyToRun` (non-composite).
* The .NET 8 runtime pack marks `msquic.dll` as "drop from single file", which would leave QUIC out of the bundle. The `BundleMsQuic` target puts it back.
* Result: `dist\AgentConnector.exe`, about 81 MB, a single file.
  * On first start, its contents (about 190 MB) are extracted to `%TEMP%\.net\AgentConnector\<hash>\`, or to `DOTNET_BUNDLE_EXTRACT_BASE_DIR` if that is set, and reused afterwards.
  * There is no static library for WinUI 3 or MsQuic, so a single-file bundle is how they are carried.
* `build.ps1` stamps a content hash of the sources and the build time into the executable. They are shown by `AgentConnector version` and in the UI.

## Requirements

Windows 11 or Windows Server 2022 or later, x64. QUIC needs MsQuic over Schannel TLS 1.3.

## Sign-in (agent platform account)

The sign-in follows the desktop-client design of the agent platform (AgentService, default `https://cloudtools.ltd/AgentService`; configurable as `agentServiceUrl`).

* **When the app starts**, it asks for email and password and calls `POST /api/auth/login` with `"client": "desktop"`.
  * Errors are shown as the platform defines them: 邮箱或密码不正确 (wrong email or password), the account-locked message after 5 failures, email not verified (with a link to the registration page), account disabled, and invalid input.
  * A link opens the web site for registration or WeChat/QQ sign-in.
  * **"暂不登录" (continue without signing in)** keeps the client usable as `tmp_user`.
* **Token handling.**
  * The refresh token (30 days) is kept in the Windows credential locker (`PasswordVault`, resource `AgentConnector:<url>`).
  * The access token (15 minutes) is kept in memory only and refreshed 60 s before it expires. Concurrent refreshes share a single request.
  * The password is never stored. No token is logged.
  * On the next start, the saved sign-in is restored without asking.
* **With the DesktopConnector server.**
  * The client sends the user id and a fresh access token, in Hello or right after sign-in, and again after each refresh.
  * The server verifies them with the platform and keeps this computer's data under `AGENT_DATA_ROOT/users/<UserID>/connectors_data/desktop_client_data/`. When not signed in, it uses `tmp_user`.
  * The session card shows the user the server filed the client under, and the server data folder.
* **Sign out** (header button) calls `POST /api/auth/logout`, clears the saved sign-in and tells the server, which moves the client back to `tmp_user`.
* Only `https://` addresses are accepted, plus `http://` to this computer for development.

## Desktop window

* **Settings**:
  * server address;
  * CA certificate;
  * device certificate and key, or a thumbprint in `CurrentUser\My` (**Import PEM** imports them with a non-exportable key);
  * platform address;
  * optional DCP token file (only for servers that still require one);
  * shared folders, each read-only or read-write.

  Saved to `%APPDATA%\AgentConnector\config.json`.
* **Connect / Disconnect**. The status pill, session details, request counters and an activity log update live. The log file is `%LOCALAPPDATA%\AgentConnector\agent.log`.
* **Version**: shows the client build and the server build side by side.
  * Client: version, source hash, build time, .NET runtime, Windows App SDK, packaging, protocol, OS.
  * Server: version, source hash, build time, Go and quic-go versions, platform, protocol compatibility, uptime, speed-test limits.
  * The server values are read fresh from the live connection, or come from the last connection or test.
* **Connectivity test**: measures and shows
  * the QUIC + TLS handshake time and authorization time;
  * round-trip time (10 pings: min, avg, max, jitter);
  * download and upload bandwidth (4 parallel QUIC streams, 4 s each, capped by the server).

  It also shows both versions and draws a bar chart. It runs over the live session when connected, otherwise over a temporary connection made with the current settings.

## Command line

```
AgentConnector run [--config FILE] [--exit-after SECONDS] [--verbose]   headless agent (uses the saved sign-in)
AgentConnector check [--config FILE]                                     validate configuration, certificate, CA
AgentConnector speedtest [--config FILE] [--streams N] [--seconds S]     connectivity test (temporary connection)
AgentConnector login [--email E] [--password-stdin] | logout | whoami    platform sign-in (saved in the credential locker)
AgentConnector version
AgentConnector init-config | import-cert --cert C --key K | selftest
```

The executable uses the GUI subsystem.
* From PowerShell, pipe the output (`AgentConnector speedtest | Out-Host`) so the prompt waits.
* From cmd.exe, use `start /wait AgentConnector ...`.

## What the agent enforces

The server checks paths too, but the agent never relies on that. Every request path must be an absolute drive path inside a shared folder. The agent refuses:
* `..`;
* UNC and device paths (`\\server`, `\\?\`, `\\.\`);
* alternate data streams (`:`) and wildcards;
* reserved device names (`CON`, `NUL`, `COM1`…);
* trailing dots or spaces;
* any symbolic link or junction below a shared folder.

Writes:
* only go into read-write folders;
* never replace a directory;
* only overwrite an existing file when asked.

Uploads go to a hidden `.~dcp-<id>.part` file in the target folder. The agent checks free space, verifies SHA-256, flushes to disk and atomically renames the file.

## Diagnostics

* `AGENTCONNECTOR_DIAG=1` records first-chance exceptions and XAML resource and binding failures in `agent.log`.
* `AGENTCONNECTOR_PROBE=1` opens a bare WinUI window instead of the main window. It tells environment problems apart from application problems.
* The desktop window needs an interactive desktop session. In a non-interactive session, such as a WinRM or SSH service session (session 0), WinUI cannot create a window: even a bare window fails with 0xc000027b. The command-line modes work everywhere.
* If the user key store cannot be used (service accounts, or network logons where DPAPI cannot unlock the user's keys), PEM keys go to the machine key store instead (a temporary container, deleted on exit).

## Tests (2026-12-15, Windows 11 VM ↔ Linux server on the same subnet)

* `selftest` passes 36 checks from the single-file executable: path guard incl. a real junction escape, framing, token parsing.
* With the agent run from the single file (`run`), the internal API regression passed 64/64. Pull 256 MiB ≈ 92 MB/s, push ≈ 59 MB/s.
* `speedtest`, 4 streams, 4 s:
  * handshake 45 ms;
  * round trip 1.35 ms (jitter 0.18 ms);
  * download ≈ 640 Mbit/s;
  * upload ≈ 880 Mbit/s.

  The server-side byte counts match the client report.
