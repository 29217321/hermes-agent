using System.Collections.Concurrent;
using System.Diagnostics;
using System.Net;
using System.Net.Quic;
using System.Net.Security;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Threading.Channels;
using AgentConnector.Core.Config;
using AgentConnector.Core.Files;
using AgentConnector.Core.Protocol;
using AgentConnector.Core.Security;
using AgentConnector.Protocol;
using Google.Protobuf;

namespace AgentConnector.Core.Tunnel;

/// <summary>Result of one speed-test direction.</summary>
public sealed record SpeedTestOutcome(SpeedTestDirection Direction, int Streams, long Bytes, TimeSpan Elapsed, IReadOnlyList<string> Errors)
{
    public double Mbps => Elapsed > TimeSpan.Zero ? Bytes * 8 / 1e6 / Elapsed.TotalSeconds : 0;
}

/// <summary>
/// One QUIC connection to the server: control stream (Hello, Reauth, Ping,
/// InfoRequest), the accept loop for server-opened RPC streams, and the
/// agent-opened speed-test streams.
/// </summary>
public sealed class TunnelClient : IAsyncDisposable
{
    public static string AgentVersion => "AgentConnector/" + BuildInfo.Version;

    private static readonly TimeSpan PingInterval = TimeSpan.FromSeconds(20);
    private static readonly TimeSpan PongTimeout = TimeSpan.FromSeconds(60);
    private static readonly ByteString SpeedPayload = UnsafeByteOperations.UnsafeWrap(RandomNumberGenerator.GetBytes(Frame.MaxDataPerFrame));

    private readonly QuicConnection _conn;
    private readonly QuicStream _ctrl;
    private readonly SemaphoreSlim _ctrlLock = new(1, 1);
    private readonly SemaphoreSlim _requestLock = new(1, 1);
    private readonly Channel<Envelope> _replies = Channel.CreateBounded<Envelope>(4);
    private readonly ConcurrentDictionary<long, TaskCompletionSource> _pings = new();
    private readonly IAgentLog _log;
    private long _lastPongTicks = Environment.TickCount64;
    private long _tokenExpiresUnix;
    private string? _closeReason;

    public HelloAck Ack { get; }
    public FileService Files { get; }
    public ServerInfo? Server { get; private set; }

    /// <summary>Platform user this connection is bound to on the server, and its data folder there.</summary>
    public UserBinding? Binding { get; private set; }

    /// <summary>Raised when the server reports a new user binding.</summary>
    public event Action<UserBinding>? BindingChanged;

    /// <summary>Time for the QUIC + TLS 1.3 handshake (incl. mTLS).</summary>
    public TimeSpan HandshakeTime { get; private init; }

    /// <summary>Time for the Hello/HelloAck exchange (token check, roots).</summary>
    public TimeSpan HelloTime { get; private init; }

    public string RemoteEndPoint => _conn.RemoteEndPoint.ToString();
    public DateTimeOffset TokenExpires => DateTimeOffset.FromUnixTimeSeconds(Interlocked.Read(ref _tokenExpiresUnix));

    private TunnelClient(QuicConnection conn, QuicStream ctrl, HelloAck ack, FileService files, IAgentLog log)
    {
        _conn = conn;
        _ctrl = ctrl;
        Ack = ack;
        Server = ack.Server;
        Binding = ack.Binding;
        Files = files;
        _log = log;
        _tokenExpiresUnix = ack.TokenExpiresUnix;
    }

    /// <param name="token">Optional DCP token (null = none).</param>
    /// <param name="platform">Signed-in platform user (null = not signed in: tmp_user).</param>
    public static async Task<TunnelClient> ConnectAsync(AgentConfig cfg, X509Certificate2 clientCert, X509Certificate2 ca,
        PathGuard guard, string? token, PlatformAuth? platform, IAgentLog log, CancellationToken ct)
    {
        if (!QuicConnection.IsSupported)
        {
            throw new PlatformNotSupportedException("QUIC is not supported on this system (Windows 11 / Server 2022 or later is required)");
        }
        var (host, port) = cfg.ParseServer();
        EndPoint ep = IPAddress.TryParse(host, out var ip) ? new IPEndPoint(ip, port) : new DnsEndPoint(host, port);
        string targetHost = string.IsNullOrWhiteSpace(cfg.ServerName) ? host : cfg.ServerName!;
        string? rejectReason = null;
        var options = new QuicClientConnectionOptions
        {
            RemoteEndPoint = ep,
            DefaultStreamErrorCode = Frame.StreamCancelled,
            DefaultCloseErrorCode = Frame.CloseNoError,
            MaxInboundBidirectionalStreams = 256,
            MaxInboundUnidirectionalStreams = 0,
            IdleTimeout = TimeSpan.FromSeconds(60),
            ClientAuthenticationOptions = new SslClientAuthenticationOptions
            {
                ApplicationProtocols = new List<SslApplicationProtocol> { new(Frame.Alpn) },
                TargetHost = targetHost,
                ClientCertificates = new X509CertificateCollection { clientCert },
                CertificateRevocationCheckMode = X509RevocationMode.NoCheck,
                RemoteCertificateValidationCallback = (_, cert, _, errors) =>
                {
                    bool ok = CertificateLoader.ValidateServer(ca, cert, errors, out string reason);
                    if (!ok)
                    {
                        rejectReason = reason;
                    }
                    return ok;
                },
            },
        };
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(15));
        var sw = Stopwatch.StartNew();
        QuicConnection conn;
        try
        {
            conn = await QuicConnection.ConnectAsync(options, timeout.Token).ConfigureAwait(false);
        }
        catch (Exception ex) when (rejectReason is not null)
        {
            throw new AuthenticationFailedException(rejectReason, ex);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new TimeoutException($"no answer from {host}:{port} (UDP) within 15 s");
        }
        var handshake = sw.Elapsed;
        try
        {
            sw.Restart();
            var ctrl = await conn.OpenOutboundStreamAsync(QuicStreamType.Bidirectional, timeout.Token).ConfigureAwait(false);
            var hello = new Hello
            {
                ProtocolVersion = Frame.ProtocolVersion,
                AgentVersion = AgentVersion,
                Hostname = Environment.MachineName,
                Os = RuntimeInformation.OSDescription,
                Token = token ?? "",
                Platform = platform,
            };
            foreach (var r in guard.Roots)
            {
                hello.Roots.Add(new Root { Path = r.Canonical, Writable = r.Writable });
            }
            await Frame.WriteAsync(ctrl, new Envelope { Hello = hello }, timeout.Token).ConfigureAwait(false);
            var env = await Frame.ReadAsync(ctrl, timeout.Token).ConfigureAwait(false)
                ?? throw new IOException("server closed the control stream");
            if (env.MsgCase == Envelope.MsgOneofCase.Error)
            {
                throw new DcpException(env.Error.Code, env.Error.Message);
            }
            if (env.MsgCase != Envelope.MsgOneofCase.HelloAck)
            {
                throw new InvalidDataException($"expected HelloAck, got {env.MsgCase}");
            }
            return new TunnelClient(conn, ctrl, env.HelloAck, new FileService(guard, cfg.MaxListEntries, log), log)
            {
                HandshakeTime = handshake,
                HelloTime = sw.Elapsed,
            };
        }
        catch
        {
            await conn.DisposeAsync().ConfigureAwait(false);
            throw;
        }
    }

    private async Task WriteControlAsync(Envelope env, CancellationToken ct)
    {
        await _ctrlLock.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            await Frame.WriteAsync(_ctrl, env, ct).ConfigureAwait(false);
        }
        finally
        {
            _ctrlLock.Release();
        }
    }

    /// <summary>Sends a control request and waits for its reply (one request at a time).</summary>
    private async Task<Envelope> RequestAsync(Envelope request, CancellationToken ct)
    {
        await _requestLock.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            while (_replies.Reader.TryRead(out _))
            {
                // drop stale replies
            }
            await WriteControlAsync(request, ct).ConfigureAwait(false);
            using var wait = CancellationTokenSource.CreateLinkedTokenSource(ct);
            wait.CancelAfter(TimeSpan.FromSeconds(10));
            try
            {
                return await _replies.Reader.ReadAsync(wait.Token).ConfigureAwait(false);
            }
            catch (OperationCanceledException) when (!ct.IsCancellationRequested)
            {
                throw new TimeoutException("the server did not answer the control request");
            }
        }
        finally
        {
            _requestLock.Release();
        }
    }

    /// <summary>
    /// Tells the server who is signed in (or, with null, that the user signed
    /// out). The server verifies the access token with the platform and moves
    /// this client's data to that user's folder. Requires <see cref="RunAsync"/>.
    /// </summary>
    public async Task<UserBinding> SendUserAuthAsync(PlatformAuth? platform, CancellationToken ct)
    {
        var req = platform is null
            ? new Envelope { UserLogout = new UserLogout() }
            : new Envelope { UserAuth = new UserAuth { Platform = platform } };
        var reply = await RequestAsync(req, ct).ConfigureAwait(false);
        if (reply.MsgCase == Envelope.MsgOneofCase.Error)
        {
            throw new DcpException(reply.Error.Code, reply.Error.Message);
        }
        if (reply.MsgCase != Envelope.MsgOneofCase.UserBinding)
        {
            throw new InvalidDataException($"expected UserBinding, got {reply.MsgCase}");
        }
        Binding = reply.UserBinding;
        _log.Info($"server binding: user {Binding.UserId}{(Binding.Verified ? " (verified)" : "")}, data folder {Binding.DataDir}" +
                  (Binding.Note.Length > 0 ? $" — {Binding.Note}" : ""));
        BindingChanged?.Invoke(Binding);
        return Binding;
    }

    /// <summary>Asks the server for fresh version/build information. Requires <see cref="RunAsync"/> to be running.</summary>
    public async Task<ServerInfo> RequestServerInfoAsync(CancellationToken ct)
    {
        var reply = await RequestAsync(new Envelope { InfoRequest = new InfoRequest() }, ct).ConfigureAwait(false);
        if (reply.MsgCase != Envelope.MsgOneofCase.ServerInfo)
        {
            throw new InvalidDataException($"expected ServerInfo, got {reply.MsgCase}");
        }
        Server = reply.ServerInfo;
        return reply.ServerInfo;
    }

    /// <summary>Measures application-level round trips on the control stream. Requires <see cref="RunAsync"/>.</summary>
    public async Task<List<TimeSpan>> MeasureRttAsync(int count, CancellationToken ct)
    {
        var samples = new List<TimeSpan>(count);
        for (int i = 0; i < count; i++)
        {
            long nonce = Stopwatch.GetTimestamp();
            var tcs = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            _pings[nonce] = tcs;
            try
            {
                long start = Stopwatch.GetTimestamp();
                await WriteControlAsync(new Envelope { Ping = new Ping { UnixNano = nonce } }, ct).ConfigureAwait(false);
                await tcs.Task.WaitAsync(TimeSpan.FromSeconds(5), ct).ConfigureAwait(false);
                samples.Add(Stopwatch.GetElapsedTime(start));
            }
            finally
            {
                _pings.TryRemove(nonce, out _);
            }
            await Task.Delay(50, ct).ConfigureAwait(false);
        }
        return samples;
    }

    /// <summary>
    /// Runs one speed-test direction over <paramref name="streams"/> parallel QUIC streams.
    /// Download is measured here; upload uses the byte counts and times measured by the server.
    /// </summary>
    public async Task<SpeedTestOutcome> SpeedTestAsync(SpeedTestDirection dir, int streams, TimeSpan duration,
        Action<long>? onBytes, CancellationToken ct)
    {
        var sw = Stopwatch.StartNew();
        var tasks = Enumerable.Range(0, streams).Select(_ => SpeedStreamAsync(dir, duration, onBytes, ct)).ToArray();
        try
        {
            await Task.WhenAll(tasks).ConfigureAwait(false);
        }
        catch (Exception) when (!ct.IsCancellationRequested)
        {
            // collected per stream below
        }
        var wall = sw.Elapsed;
        ct.ThrowIfCancellationRequested();
        long bytes = 0;
        TimeSpan longest = TimeSpan.Zero;
        var errors = new List<string>();
        foreach (var t in tasks)
        {
            if (t.IsCompletedSuccessfully)
            {
                bytes += t.Result.Bytes;
                if (t.Result.Elapsed > longest)
                {
                    longest = t.Result.Elapsed;
                }
            }
            else
            {
                errors.Add(Describe(t.Exception?.GetBaseException()) ?? "failed");
            }
        }
        return new SpeedTestOutcome(dir, streams, bytes, dir == SpeedTestDirection.Upload ? longest : wall, errors);
    }

    private async Task<(long Bytes, TimeSpan Elapsed)> SpeedStreamAsync(SpeedTestDirection dir, TimeSpan duration,
        Action<long>? onBytes, CancellationToken ct)
    {
        var s = await _conn.OpenOutboundStreamAsync(QuicStreamType.Bidirectional, ct).ConfigureAwait(false);
        await using (s.ConfigureAwait(false))
        {
            await Frame.WriteAsync(s, new Envelope
            {
                SpeedTest = new SpeedTestRequest { Direction = dir, DurationMs = (uint)duration.TotalMilliseconds },
            }, ct).ConfigureAwait(false);
            if (dir == SpeedTestDirection.Upload)
            {
                var sw = Stopwatch.StartNew();
                ulong off = 0;
                while (sw.Elapsed < duration)
                {
                    await Frame.WriteAsync(s, new Envelope { Data = new DataChunk { Offset = off, Data = SpeedPayload } }, ct).ConfigureAwait(false);
                    off += (ulong)SpeedPayload.Length;
                    onBytes?.Invoke(SpeedPayload.Length);
                }
            }
            s.CompleteWrites();
            long got = 0;
            while (true)
            {
                var env = await Frame.ReadAsync(s, ct).ConfigureAwait(false)
                    ?? throw new EndOfStreamException("speed-test stream ended without a result");
                switch (env.MsgCase)
                {
                    case Envelope.MsgOneofCase.Data:
                        got += env.Data.Data.Length;
                        onBytes?.Invoke(env.Data.Data.Length);
                        break;
                    case Envelope.MsgOneofCase.SpeedTestResult:
                        return dir == SpeedTestDirection.Upload
                            ? ((long)env.SpeedTestResult.Bytes, TimeSpan.FromTicks(env.SpeedTestResult.ElapsedNs / 100))
                            : (got, TimeSpan.Zero);
                    case Envelope.MsgOneofCase.Error:
                        throw new DcpException(env.Error.Code, env.Error.Message);
                    default:
                        throw new InvalidDataException($"unexpected {env.MsgCase} in speed test");
                }
            }
        }
    }

    /// <summary>Runs until the connection ends; returns a human-readable reason.</summary>
    /// <param name="tokens">DCP token file (null = no DCP token).</param>
    /// <param name="platform">Current platform credentials (null result = not signed in).</param>
    public async Task<string> RunAsync(TokenProvider? tokens, Func<CancellationToken, Task<PlatformAuth?>>? platform, CancellationToken ct)
    {
        using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        var tasks = new List<Task>
        {
            AcceptLoopAsync(cts.Token),
            ControlReaderAsync(cts.Token),
            PingLoopAsync(cts.Token),
        };
        if (tokens is not null)
        {
            tasks.Add(ReauthLoopAsync(tokens, cts.Token));
        }
        if (platform is not null)
        {
            tasks.Add(PlatformLoopAsync(platform, cts.Token));
        }
        var first = await Task.WhenAny(tasks).ConfigureAwait(false);
        string reason = _closeReason ?? Describe(first.Exception?.GetBaseException()) ?? "connection ended";
        if (ct.IsCancellationRequested)
        {
            reason = "stopped by user";
        }
        cts.Cancel();
        try
        {
            await _conn.CloseAsync(Frame.CloseNoError).ConfigureAwait(false);
        }
        catch (Exception)
        {
            // already closed
        }
        try
        {
            await Task.WhenAll(tasks).ConfigureAwait(false);
        }
        catch (Exception)
        {
            // expected after cancellation
        }
        return reason;
    }

    public static string? Describe(Exception? ex) => ex switch
    {
        null => null,
        QuicException { ApplicationErrorCode: long code } => code switch
        {
            Frame.CloseUnauthenticated => "server rejected the authorization",
            Frame.CloseTokenExpired => "authorization token expired",
            Frame.CloseReplaced => "replaced by another connection of this device",
            Frame.CloseProtocolError => "protocol error",
            Frame.CloseShutdown => "server shutting down",
            Frame.CloseUnsupportedVersion => "protocol version not supported by the server",
            Frame.CloseNoError => "closed by the server",
            _ => $"closed by the server (code 0x{code:x})",
        },
        QuicException q => $"{q.QuicError}: {q.Message}",
        _ => ex.Message,
    };

    private async Task AcceptLoopAsync(CancellationToken ct)
    {
        while (!ct.IsCancellationRequested)
        {
            var stream = await _conn.AcceptInboundStreamAsync(ct).ConfigureAwait(false);
            _ = Task.Run(() => Files.HandleStreamAsync(stream, ct), CancellationToken.None);
        }
    }

    private async Task ControlReaderAsync(CancellationToken ct)
    {
        while (true)
        {
            var env = await Frame.ReadAsync(_ctrl, ct).ConfigureAwait(false);
            if (env is null)
            {
                _closeReason ??= "server closed the control stream";
                return;
            }
            switch (env.MsgCase)
            {
                case Envelope.MsgOneofCase.Pong:
                    Interlocked.Exchange(ref _lastPongTicks, Environment.TickCount64);
                    if (_pings.TryRemove(env.Pong.UnixNano, out var tcs))
                    {
                        tcs.TrySetResult();
                    }
                    break;
                case Envelope.MsgOneofCase.Goodbye:
                    _closeReason = "server: " + env.Goodbye.Reason;
                    _log.Info($"server says goodbye: {env.Goodbye.Reason}");
                    break;
                default:
                    _replies.Writer.TryWrite(env);
                    break;
            }
        }
    }

    private async Task PingLoopAsync(CancellationToken ct)
    {
        while (true)
        {
            await Task.Delay(PingInterval, ct).ConfigureAwait(false);
            if (Environment.TickCount64 - Interlocked.Read(ref _lastPongTicks) > PongTimeout.TotalMilliseconds)
            {
                throw new TimeoutException("server stopped answering pings");
            }
            await WriteControlAsync(new Envelope { Ping = new Ping { UnixNano = FileService.ToUnixNanos(DateTime.UtcNow) } }, ct).ConfigureAwait(false);
        }
    }

    /// <summary>
    /// Keeps the server's view of the signed-in user current: every 10 minutes
    /// it sends a fresh access token (the platform's tokens live 15 minutes);
    /// every minute while signed in but not yet verified by the server.
    /// </summary>
    private async Task PlatformLoopAsync(Func<CancellationToken, Task<PlatformAuth?>> platform, CancellationToken ct)
    {
        var last = DateTime.UtcNow;
        while (true)
        {
            await Task.Delay(TimeSpan.FromMinutes(1), ct).ConfigureAwait(false);
            var auth = await platform(ct).ConfigureAwait(false);
            if (auth is null)
            {
                continue;
            }
            bool unverified = Binding is null || !Binding.Verified || !string.Equals(Binding.UserId, auth.UserId, StringComparison.OrdinalIgnoreCase);
            if (!unverified && DateTime.UtcNow - last < TimeSpan.FromMinutes(10))
            {
                continue;
            }
            try
            {
                await SendUserAuthAsync(auth, ct).ConfigureAwait(false);
                last = DateTime.UtcNow;
            }
            catch (Exception ex) when (ex is TimeoutException or DcpException)
            {
                _log.Warn("could not update the sign-in on the server: " + ex.Message);
            }
        }
    }

    /// <summary>Sends a newer token from the token file before the current one expires.</summary>
    private async Task ReauthLoopAsync(TokenProvider tokens, CancellationToken ct)
    {
        bool warned = false;
        while (true)
        {
            await Task.Delay(TimeSpan.FromSeconds(15), ct).ConfigureAwait(false);
            var exp = TokenExpires;
            var now = DateTimeOffset.UtcNow;
            var info = tokens.Current();
            bool newer = info?.Expires is { } e && e > exp;
            if (!newer)
            {
                if (!warned && exp - now < TimeSpan.FromMinutes(5))
                {
                    _log.Warn($"authorization expires at {exp.ToLocalTime():HH:mm:ss}; put a new token into {tokens.Path}");
                    warned = true;
                }
                continue;
            }
            Envelope reply;
            try
            {
                reply = await RequestAsync(new Envelope { Reauth = new Reauth { Token = info!.Token } }, ct).ConfigureAwait(false);
            }
            catch (TimeoutException ex)
            {
                _log.Warn("token renewal: " + ex.Message);
                continue;
            }
            if (reply.MsgCase == Envelope.MsgOneofCase.ReauthAck)
            {
                Interlocked.Exchange(ref _tokenExpiresUnix, reply.ReauthAck.TokenExpiresUnix);
                _log.Info($"authorization renewed until {TokenExpires.ToLocalTime():yyyy-MM-dd HH:mm:ss}");
                warned = false;
            }
            else if (reply.MsgCase == Envelope.MsgOneofCase.Error)
            {
                _log.Warn($"token renewal rejected: {reply.Error.Message}");
                await Task.Delay(TimeSpan.FromMinutes(1), ct).ConfigureAwait(false);
            }
        }
    }

    public async ValueTask DisposeAsync()
    {
        await Files.DisposeAsync().ConfigureAwait(false);
        try
        {
            await _ctrl.DisposeAsync().ConfigureAwait(false);
        }
        catch (Exception)
        {
            // connection already gone
        }
        await _conn.DisposeAsync().ConfigureAwait(false);
        _ctrlLock.Dispose();
        _requestLock.Dispose();
    }
}

/// <summary>The server certificate was rejected.</summary>
public sealed class AuthenticationFailedException : Exception
{
    public AuthenticationFailedException(string message, Exception inner) : base(message, inner)
    {
    }
}
