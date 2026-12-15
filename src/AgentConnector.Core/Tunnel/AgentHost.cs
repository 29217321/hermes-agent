using System.Security.Cryptography.X509Certificates;
using AgentConnector.Core.Config;
using AgentConnector.Core.Files;
using AgentConnector.Core.Platform;
using AgentConnector.Core.Protocol;
using AgentConnector.Core.Security;
using AgentConnector.Protocol;

namespace AgentConnector.Core.Tunnel;

public enum AgentState
{
    Stopped,
    Connecting,
    Connected,
    WaitingForToken,
    Reconnecting,
    Failed,
}

public sealed record AgentStatus(AgentState State, string Message, HelloAck? Session = null, DateTimeOffset? TokenExpires = null,
    UserBinding? Binding = null);

/// <summary>Keeps the tunnel up: connects, serves, reconnects with backoff.</summary>
public sealed class AgentHost
{
    private readonly AgentConfig _cfg;
    private readonly IAgentLog _log;
    private readonly PlatformSession? _platform;
    private volatile TunnelClient? _client;

    /// <param name="platform">Platform sign-in (null = never signed in: the server files data under tmp_user).</param>
    public AgentHost(AgentConfig cfg, IAgentLog log, PlatformSession? platform = null)
    {
        _cfg = cfg;
        _log = log;
        _platform = platform;
    }

    public event Action<AgentStatus>? StatusChanged;

    public AgentStatus Status { get; private set; } = new(AgentState.Stopped, "stopped");

    /// <summary>File service of the current connection (for counters), or null.</summary>
    public FileService? Files => _client?.Files;

    /// <summary>The current connection while connected, or null.</summary>
    public TunnelClient? Client => _client;

    private void Set(AgentState state, string message, HelloAck? session = null, DateTimeOffset? exp = null, UserBinding? binding = null)
    {
        Status = new AgentStatus(state, message, session, exp, binding);
        var level = state is AgentState.Failed or AgentState.Reconnecting ? LogLevel.Warn : LogLevel.Info;
        _log.Write(level, $"[{state}] {message}");
        StatusChanged?.Invoke(Status);
    }

    private Task<PlatformAuth?> PlatformAuthAsync(CancellationToken ct) =>
        _platform is { IsSignedIn: true } p ? p.GetPlatformAuthAsync(ct) : Task.FromResult<PlatformAuth?>(null);

    /// <summary>
    /// Call after the user signed in or out: the live connection (if any)
    /// tells the server, which then files this client under the new user.
    /// </summary>
    public async Task NotifySignInChangedAsync(CancellationToken ct)
    {
        var c = _client;
        if (c is null)
        {
            return; // the next connection sends the sign-in in Hello
        }
        try
        {
            await c.SendUserAuthAsync(await PlatformAuthAsync(ct).ConfigureAwait(false), ct).ConfigureAwait(false);
        }
        catch (Exception ex)
        {
            _log.Warn("could not tell the server about the sign-in change: " + (TunnelClient.Describe(ex) ?? ex.Message));
        }
    }

    public async Task RunAsync(CancellationToken ct)
    {
        var problems = _cfg.Validate();
        if (problems.Count > 0)
        {
            Set(AgentState.Failed, "configuration: " + string.Join("; ", problems));
            return;
        }
        PathGuard guard;
        X509Certificate2 ca;
        X509Certificate2 cert;
        try
        {
            guard = new PathGuard(_cfg.Roots);
            foreach (var r in guard.Rejected)
            {
                _log.Warn("shared folder ignored: " + r);
            }
            if (guard.Roots.Count == 0)
            {
                Set(AgentState.Failed, "no usable shared folders");
                return;
            }
            ca = CertificateLoader.LoadCa(_cfg.CaCertificate);
            cert = CertificateLoader.LoadClientCertificate(_cfg);
        }
        catch (Exception ex)
        {
            Set(AgentState.Failed, "startup: " + ex.Message);
            return;
        }
        using var caDispose = ca;
        using var certDispose = cert;
        string deviceId = CertificateLoader.DeviceId(cert);
        _log.Info($"device {deviceId}, certificate valid until {cert.NotAfter:yyyy-MM-dd}; sharing {string.Join(", ", guard.Roots.Select(r => r.FullPath + (r.Writable ? " (rw)" : " (ro)")))}");
        _log.Info("platform user: " + (_platform?.Describe() ?? "not signed in") + (_platform is { IsSignedIn: true } ? "" : " (server data goes to tmp_user)"));
        var tokens = string.IsNullOrWhiteSpace(_cfg.TokenFile) ? null : new TokenProvider(_cfg.TokenFile);
        var backoff = TimeSpan.FromSeconds(1);
        while (!ct.IsCancellationRequested)
        {
            string? dcpToken = null;
            if (tokens is not null)
            {
                var tok = tokens.Current();
                if (tok is null || tok.IsExpired(TimeSpan.FromSeconds(30)))
                {
                    Set(AgentState.WaitingForToken, tok is null
                        ? $"no DCP token in {_cfg.TokenFile}"
                        : $"DCP token expired at {tok.Expires?.ToLocalTime():yyyy-MM-dd HH:mm:ss}; waiting for a new one in {_cfg.TokenFile}");
                    if (!await Delay(TimeSpan.FromSeconds(10), ct).ConfigureAwait(false))
                    {
                        break;
                    }
                    continue;
                }
                if (tok.Device is not null && tok.Device != deviceId)
                {
                    _log.Warn($"DCP token is for device '{tok.Device}' but this device is '{deviceId}'; the server will reject it");
                }
                dcpToken = tok.Token;
            }
            Set(AgentState.Connecting, $"connecting to {_cfg.Server}");
            try
            {
                var platformAuth = await PlatformAuthAsync(ct).ConfigureAwait(false);
                var client = await TunnelClient.ConnectAsync(_cfg, cert, ca, guard, dcpToken, platformAuth, _log, ct).ConfigureAwait(false);
                await using (client.ConfigureAwait(false))
                {
                    _client = client;
                    backoff = TimeSpan.FromSeconds(1);
                    client.BindingChanged += b => Set(AgentState.Connected, ConnectedText(client), client.Ack, client.TokenExpires, b);
                    Set(AgentState.Connected, ConnectedText(client), client.Ack, client.TokenExpires, client.Binding);
                    string reason = await client.RunAsync(tokens, _platform is null ? null : PlatformAuthAsync, ct).ConfigureAwait(false);
                    _client = null;
                    if (ct.IsCancellationRequested)
                    {
                        break;
                    }
                    Set(AgentState.Reconnecting, "disconnected: " + reason);
                }
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested)
            {
                break;
            }
            catch (DcpException ex) when (ex.Code is ErrorCode.Unauthenticated or ErrorCode.UnsupportedVersion)
            {
                Set(AgentState.Failed, ex.Message);
                backoff = TimeSpan.FromSeconds(Math.Max(backoff.TotalSeconds, 30));
            }
            catch (Exception ex)
            {
                Set(AgentState.Reconnecting, ex is AuthenticationFailedException ? "server certificate rejected: " + ex.Message
                    : TunnelClient.Describe(ex) ?? ex.Message);
            }
            finally
            {
                _client = null;
            }
            if (!await Delay(backoff, ct).ConfigureAwait(false))
            {
                break;
            }
            backoff = TimeSpan.FromSeconds(Math.Min(backoff.TotalSeconds * 2, 60));
        }
        Set(AgentState.Stopped, "stopped");
    }

    private static string ConnectedText(TunnelClient c)
    {
        var b = c.Binding;
        string user = b is null ? "?" : b.UserId == "tmp_user" ? "tmp_user (not signed in)" : $"{(b.DisplayName.Length > 0 ? b.DisplayName : b.Email)} {(b.Verified ? "(verified)" : "(unverified)")}";
        string rejected = c.Ack.RejectedRoots.Count > 0 ? $"; server rejected: {string.Join("; ", c.Ack.RejectedRoots)}" : "";
        string note = b is not null && b.Note.Length > 0 ? $" — {b.Note}" : "";
        return $"connected as device {c.Ack.ClientId}, user {user}, session {c.Ack.SessionId}{rejected}{note}";
    }

    private static async Task<bool> Delay(TimeSpan d, CancellationToken ct)
    {
        try
        {
            await Task.Delay(d, ct).ConfigureAwait(false);
            return true;
        }
        catch (OperationCanceledException)
        {
            return false;
        }
    }
}
