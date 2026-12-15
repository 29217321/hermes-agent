# DesktopConnector (server)

DesktopConnector is the Linux server of the file transfer system. Windows agents
(AgentConnector, C#/.NET 8) dial in over QUIC and keep a persistent tunnel. The
server reads and writes files in the folders each agent shares, and exposes an
internal REST API so that a web service (for example the optional Python service)
can browse, preview, download and upload those files without speaking QUIC and
without holding any agent credentials.

```
 Windows agent  ==QUIC/UDP 443, mTLS + platform sign-in==>  desktopconnector  <==HTTP, X-Internal-Token==  web service
 (AgentConnector)        server-opened RPC streams             (this project)     internal network only
                                                                      |
                                    AgentService (platform) <---------+  verifies who signed in
                                    $AGENT_DATA_ROOT/users/<UserID>/connectors_data/desktop_client_data/<client>/
```

## Multiple clients and users (0.3)

Any number of agents can be connected at once (`-max-clients`, default 1000). Each is identified by its device certificate and belongs to a platform user:

* **Sign-in.** The agent signs in to the agent platform (AgentService, `https://cloudtools.ltd/AgentService`) with email and password and sends the user id and access token, in `Hello` or later in `UserAuth`.
  * The server **verifies the token with the platform** (`GET {platform}/api/account`) and uses the user id only if it belongs to that token. A client cannot claim another user's data.
  * Access tokens are re-sent after each refresh and re-verified. A rejected token, or `UserLogout`, moves the client back to `tmp_user`.
  * Tokens are never stored or logged.
* **Not signed in** (or not verifiable): the client is filed under user id `tmp_user`.
* **Data directory per user and client:**
  ```
  <AGENT_DATA_ROOT>/users/<UserID>/connectors_data/desktop_client_data/<client_id>/
      client.json      device, user, shared folders, online/offline, times
      activity.jsonl   connect, sign-in/out, pull, push, sync (JSON lines)
      files/...        files synced from that client, e.g. files/C/Users/alice/Share/a.txt
  ```
  * `AGENT_DATA_ROOT` is taken from, in order: `-data-root`, the environment variable `AGENT_DATA_ROOT`, then the `AGENT_DATA_ROOT=` line of `-env-file` (default `/home/zhengc/workspace/hermes-mum/multiusermgmt/Server/.env`).
  * UserIDs must be UUIDs (lower-cased) or `tmp_user`, so they cannot escape `users/`.
  * When the server runs as root, new files get the owner of the data root.
* **Internal API**:
  * `GET /internal/v1/users/{user_id}/clients` lists a user's online clients and known (offline) clients.
  * `GET /internal/v1/clients?user_id=` filters the client list by user.
  * `GET /internal/v1/clients/{id}/datadir` shows the data folders and usage.
  * `POST /internal/v1/clients/{id}/sync?path=…[&recursive=1]` copies files from the client into its `files/` folder. Unchanged files are skipped, links are not followed, and each request is capped by `-sync-max-files` / `-sync-max-bytes`.
  * If the web service sends `X-On-Behalf-Of-User: <UserID>`, every client-scoped call is refused with 403 `client_not_owned` unless the client belongs to that user.
* **Server flags**:
  * `-platform-url` (default production AgentService);
  * `-platform-trust-client` (testing only: skip verification);
  * `-jwt-pubkey` (optional: additionally require the DCP JWT of earlier versions).
* **Testing without a real account**: `bin/dc-mockauth` (also `dc-mockauth.exe`) implements the AgentService sign-in endpoints (`login`, `refresh`, `logout`, `account`) with the platform's error codes.

## Layout

| Path | Content |
|---|---|
| `proto/dcp/v1/dcp.proto` | Wire protocol (shared with the Windows agent) |
| `cmd/desktopconnector` | Server binary: `serve`, `pki`, `token`, `internal-token` |
| `cmd/dc-testagent` | Linux test agent speaking the same protocol |
| `internal/tunnel` | QUIC listener, sessions, RPC client (chunking, parallel streams), connectivity test (`speedtest.go`) |
| `internal/version` | Build information (version, source hash, build time, Go/quic-go versions, static check) |
| `internal/datastore` | Per-user data directories (`AGENT_DATA_ROOT` resolution, client records, activity log, synced files) |
| `internal/platform` | AgentService sign-in verification, a small client, and the mock AgentService |
| `cmd/dc-mockauth` | Mock AgentService for tests |
| `internal/api` | Internal REST API |
| `internal/pathsec` | Path normalization and root containment |
| `internal/auth` | ES256 JWT signing and verification |
| `internal/pki` | CA, server certificate and device certificates |
| `internal/chunk` | Adaptive chunk-size controller |
| `internal/agent` | Reference agent in Go (used by tests and `dc-testagent`) |
| `internal/e2e` | End-to-end tests: server + API + agent over loopback QUIC |
| `deploy/desktopconnector.service` | systemd unit example |

## Protocol summary

* **Transport.** QUIC (quic-go) on UDP, ALPN `dcp/1`, TLS 1.3. The agent connects; the server never dials out.
* **Control layer.** Length-prefixed protobuf: 4-byte big-endian length + `Envelope`.
  * The agent's first stream is the control stream. It carries `Hello`/`HelloAck`, `Reauth`, `Ping`, `InfoRequest`/`ServerInfo` and `Goodbye`.
  * Server-opened streams carry one RPC each: `ListDirectory`, `StatFile`, `PullFile(path, offset, length)` or `PushFile(path, totalSize, sha256)`.
  * **Version information.** `HelloAck.server` and `InfoRequest` return `ServerInfo`: version, source hash, build time, Go and quic-go versions, OS/arch, protocol version, start time and speed-test limits. The agent sends its own version in `Hello`.
  * **Connectivity test.** Agent-opened streams starting with `SpeedTestRequest` are the only other agent streams the server accepts.
    * Download: the server sends random data for the requested time.
    * Upload: the agent sends; the server counts.
    * Each stream ends with `SpeedTestResult` (bytes, elapsed), measured by the server.
    * Limits: `-speedtest-max-duration` (default 10 s; 0 disables), `-speedtest-streams` per client (default 8), 64 streams server-wide. Excess streams get `RESOURCE_EXHAUSTED`.
    * Latency is measured with `Ping`/`Pong` on the control stream.
  * gRPC is not used. The RPCs go from the server to the client over a connection the client dialled, and neither grpc-go (no HTTP/3) nor Grpc.Net.Client (client only) can serve that direction.
* **Chunking.**
  * Files and ranges under 1 MiB are transferred in one request.
  * Larger ones are split into chunks. Each chunk is its own QUIC stream, with up to `-parallel` (default 4) streams per transfer.
  * The chunk size starts at 256 KiB and adapts between 64 KiB and 1 MiB. The signals are the chunk ACK latency (EWMA) and packet loss from the QUIC connection stats. Details are in `internal/chunk/chunk.go`.
  * A large push uses one "transfer" stream (begin, then commit), plus chunk streams that each carry a `PushChunk` answered by a `ChunkAck`.
  * The agent writes to a hidden temporary file and verifies SHA-256 before an atomic rename.
* **Consistency.** Downloads pass the size and mtime from `StatFile` as a precondition. If the file changes during the transfer, the agent fails the chunk with `FILE_CHANGED` and the HTTP response is aborted (Content-Length tells the caller it is incomplete).

## Security model

| Hop | Authentication | Limits |
|---|---|---|
| Agent → server | mTLS: device certificate issued by the deployment CA, CN = device id. Plus the platform sign-in (user id + access token), verified with AgentService | Unverifiable or absent sign-in → `tmp_user`. Revocation via `-revoked` (device ids / serials). Optional (`-jwt-pubkey`): an additional short-lived ES256 DCP JWT bound to the device, as in 0.1/0.2. |
| Web service → server | `X-Internal-Token` shared secret (constant-time compare), file mode 600 | `-internal-listen` must be loopback or private (RFC 1918, 100.64/10). The server refuses `0.0.0.0` unless `-internal-allow-any-address` is given. |
| Paths | The agent reports its shared roots (read-only or read-write) in `Hello` | The server rejects paths outside the roots with **403** *before* sending any RPC. It also rejects `..`, UNC/device paths, `:` (alternate data streams), reserved device names and trailing dots or spaces. The agent repeats every check, and also refuses symbolic links and junctions below a root. |

File contents only travel inside the QUIC TLS 1.3 tunnel.

## Build

Go 1.26 or newer: quic-go v0.66.0 requires 1.26, which meets the "Go 1.22+" requirement. Built and tested with Go 1.27.5.

```
source ./env.sh        # toolchain inside the project (.toolchain/)
./build.sh             # protoc -> internal/pb, vet, static binaries in bin/
./build.sh test        # also run unit and end-to-end tests
```

**Static linking.**
* `build.sh` builds with `CGO_ENABLED=0 -tags netgo,osusergo -trimpath`. Every dependency (quic-go, x/crypto, x/net, x/sys, protobuf and the Go runtime) is compiled into one fully static ELF executable: no libc and no dynamic loader.
* The script fails if `ldd` finds any dynamic dependency. `desktopconnector version` reports `static: true`.

**Version stamping.**
* The version comes from the `VERSION` file.
* The source hash is the git commit, or a content hash of the sources when there is no git checkout.
* The build time is UTC.
* All three are linked in with `-X desktopconnector/internal/version.*`.

## Deploy

```
desktopconnector pki init   -dir pki -cn "Example DesktopConnector CA"
desktopconnector pki server -dir pki -dns dc.example.com -ip 203.0.113.10
desktopconnector pki device -dir pki -id alice-laptop        # one per Windows device
desktopconnector internal-token -out internal.token           # share with the web service

# AGENT_DATA_ROOT comes from the environment or from the multiusermgmt .env file
desktopconnector serve -listen :443 \
  -cert pki/server.crt -key pki/server.key -client-ca pki/ca.crt \
  -internal-listen 10.0.0.5:8780 -internal-token-file internal.token
```

Give each device `ca.crt`, its own `<id>.crt` and `<id>.key`. Keep `ca.key` offline. Users sign in in the client with their platform account.

On Alibaba Cloud:
* allow UDP 443 inbound in the security group;
* keep the internal API port reachable from the VPC only;
* consider raising `net.core.rmem_max` / `wmem_max` (quic-go logs a hint if the UDP buffers are small).

The optional DCP tokens of 0.1/0.2 still work: `token keygen`, `token issue`, and `serve -jwt-pubkey …`.

## Internal REST API

All endpoints except `healthz` need the `X-Internal-Token` header. Errors are JSON: `{"error": "<code>", "message": "..."}`.

| Method and path | Purpose |
|---|---|
| `GET /internal/v1/healthz` | Liveness and version. No auth. |
| `GET /internal/v1/version` | Server build: version, source hash, build time, Go/quic-go, OS/arch, static, protocol, start time, speed-test limits. |
| `GET /internal/v1/clients` | Connected agents: id, user, roots, token expiry. |
| `GET /internal/v1/clients/{id}` | One agent, plus RTT and chunk-controller stats. |
| `GET /internal/v1/clients/{id}/tree?path=P&depth=1..5` | Proxies `ListDirectory`; returns a JSON tree. Links are listed but not descended into. |
| `GET /internal/v1/clients/{id}/stat?path=P` | Proxies `StatFile`. |
| `GET\|HEAD /internal/v1/clients/{id}/content?path=P` | Proxies `PullFile` as a streamed response. Supports a single `Range` (incl. suffix and open-ended) and `If-Range`. Sends ETag and Last-Modified. |
| `POST /internal/v1/clients/{id}/content?path=P[&overwrite=1]` | Proxies `PushFile`. Needs Content-Length. `X-Content-SHA256` is optional and checked before the file is committed. Returns 201. |

Status codes:

| Status | Meaning |
|---|---|
| 400 | `invalid_path`, `is_directory` |
| 401 | Missing or invalid `X-Internal-Token` |
| 403 | `path_not_allowed` (no RPC sent), `root_read_only`, `permission_denied` (refused by the agent) |
| 404 | `client_not_connected`, `not_found` |
| 409 | `already_exists`, `file_changed` |
| 411 | Content-Length missing |
| 413 | Upload too large |
| 416 | Range not satisfiable |
| 422 | `checksum_mismatch` |
| 502 / 503 / 504 | Tunnel or agent failures |

Python, streaming without loading whole files:

```python
import httpx
H = {"X-Internal-Token": open("internal.token").read().strip()}
base = "http://10.0.0.5:8780/internal/v1/clients/alice-laptop"
with httpx.stream("GET", f"{base}/content", params={"path": "C:/Users/alice/Share/video.mp4"},
                  headers={**H, "Range": "bytes=0-1048575"}) as r:
    for block in r.iter_bytes():
        ...  # pass through to the browser / previewer
with open("report.pdf", "rb") as f:   # httpx streams file objects
    httpx.post(f"{base}/content", params={"path": "C:/Users/alice/Share/Inbox/report.pdf"},
               headers=H, content=f).raise_for_status()
```

## Tests

* `go test ./...`
  * unit tests: path rules, JWT, chunk controller;
  * `internal/e2e`: 36 scenarios over real loopback QUIC.
    * Files: tree, stat, ranges, HEAD, large chunked pull/push, checksum failures, overwrite rules, read-only roots, rejections before RPC, symlink escape blocked by the agent.
    * Sessions: reauth, token expiry, device-bound tokens, session replacement.
    * Version and speed test: server info, version API, speed test, duration cap and stream limit.
    * Multi-user: tmp_user data dir, verified sign-in, impersonation refused, user-scoped API, sync into the user's data dir, sign-out, two users side by side.
  * `internal/datastore`, `internal/platform`: data-root resolution (flag, then env, then .env), path composition, mock-platform login, lockout and verification.
* Cross-machine multi-user test on 2026-12-15:
  * the Windows client signed in as a mock-platform user;
  * the server verified the user and used `<AGENT_DATA_ROOT>/users/<UUID>/connectors_data/desktop_client_data/win-vm-01`, with AGENT_DATA_ROOT read from a `.env` file;
  * another user's request was refused with 403;
  * a 64 MiB sync matched by SHA-256.

  14/14 checks passed.
* Connectivity test from the Windows single-file client on 2026-12-15:
  * round trip 1.35 ms;
  * download ≈ 640 Mbit/s;
  * upload ≈ 880 Mbit/s.

  The server-side byte counts in the log match the client report.
* Cross-machine test on 2026-12-15: Windows 11 agent ↔ this server on the same subnet, 64/64 API checks passed. Pull 256 MiB ≈ 90 MB/s, push ≈ 55–61 MB/s, with the chunk size adapting to 1 MiB and no loss. The agent also reconnected 2 s after a server restart.
