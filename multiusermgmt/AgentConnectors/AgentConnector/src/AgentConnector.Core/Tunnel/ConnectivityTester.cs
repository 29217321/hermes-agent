using System.Diagnostics;
using System.Text;
using AgentConnector.Core.Config;
using AgentConnector.Core.Platform;
using AgentConnector.Core.Security;
using AgentConnector.Protocol;

namespace AgentConnector.Core.Tunnel;

public sealed record ConnectivityOptions(int Streams = 4, double Seconds = 4, int Pings = 10);

public sealed record RttStats(int Samples, double MinMs, double AvgMs, double MaxMs, double JitterMs)
{
    public static RttStats From(IReadOnlyList<TimeSpan> s)
    {
        var ms = s.Select(x => x.TotalMilliseconds).ToArray();
        double jitter = ms.Length > 1 ? ms.Zip(ms.Skip(1), (a, b) => Math.Abs(a - b)).Average() : 0;
        return new RttStats(ms.Length, ms.Min(), ms.Average(), ms.Max(), jitter);
    }
}

/// <summary>Outcome of a connectivity test.</summary>
public sealed class ConnectivityReport
{
    public bool Success { get; set; }
    public string Summary { get; set; } = "";
    public bool TemporaryConnection { get; set; }
    public string? RemoteEndPoint { get; set; }
    public TimeSpan? Handshake { get; set; }
    public TimeSpan? Hello { get; set; }
    public ServerInfo? Server { get; set; }
    public UserBinding? Binding { get; set; }
    public RttStats? Rtt { get; set; }
    public SpeedTestOutcome? Download { get; set; }
    public SpeedTestOutcome? Upload { get; set; }
    public List<string> Notes { get; } = new();
    public DateTimeOffset Time { get; } = DateTimeOffset.Now;

    public static string Rate(SpeedTestOutcome? o) => o is null ? "-"
        : $"{o.Mbps:0.0} Mbit/s ({o.Mbps / 8:0.0} MB/s, {FileSize(o.Bytes)} in {o.Elapsed.TotalSeconds:0.0} s, {o.Streams} streams{(o.Errors.Count > 0 ? $", {o.Errors.Count} failed" : "")})";

    private static string FileSize(long n) => Files.FileService.FormatSize((ulong)Math.Max(0, n));

    /// <summary>Plain-text report (console and log).</summary>
    public string ToText()
    {
        var sb = new StringBuilder();
        sb.AppendLine($"result        {(Success ? "OK" : "FAILED")}: {Summary}");
        if (RemoteEndPoint is not null)
        {
            sb.AppendLine($"server        {RemoteEndPoint}{(TemporaryConnection ? " (temporary test connection)" : " (live session)")}");
        }
        if (Server is not null)
        {
            sb.AppendLine($"server build  {Server.Version} ({Server.Commit}, built {Server.BuildTime}, {Server.GoVersion}, quic-go {Server.QuicVersion}, {Server.OsArch})");
        }
        if (Binding is not null)
        {
            sb.AppendLine($"server user   {Binding.UserId}{(Binding.Verified ? " (verified)" : "")}{(Binding.Email.Length > 0 ? " " + Binding.Email : "")}");
            sb.AppendLine($"server data   {Binding.DataDir}");
            if (Binding.Note.Length > 0)
            {
                sb.AppendLine($"user note     {Binding.Note}");
            }
        }
        if (Handshake is not null)
        {
            sb.AppendLine($"handshake     QUIC+TLS {Handshake.Value.TotalMilliseconds:0.0} ms, hello {Hello?.TotalMilliseconds:0.0} ms");
        }
        if (Rtt is not null)
        {
            sb.AppendLine($"round trip    min {Rtt.MinMs:0.00} / avg {Rtt.AvgMs:0.00} / max {Rtt.MaxMs:0.00} ms, jitter {Rtt.JitterMs:0.00} ms ({Rtt.Samples} pings)");
        }
        if (Download is not null)
        {
            sb.AppendLine($"download      {Rate(Download)}");
        }
        if (Upload is not null)
        {
            sb.AppendLine($"upload        {Rate(Upload)}");
        }
        foreach (var n in Notes)
        {
            sb.AppendLine($"note          {n}");
        }
        return sb.ToString();
    }
}

/// <summary>
/// Connectivity test: server info, round-trip latency on the control stream,
/// then download and upload throughput over parallel QUIC streams.
/// </summary>
public static class ConnectivityTester
{
    /// <summary>Tests over an existing, running connection.</summary>
    public static async Task<ConnectivityReport> RunAsync(TunnelClient client, ConnectivityOptions opt,
        IProgress<string>? progress, CancellationToken ct)
    {
        var r = new ConnectivityReport
        {
            RemoteEndPoint = client.RemoteEndPoint, Handshake = client.HandshakeTime, Hello = client.HelloTime, Binding = client.Binding,
        };
        await MeasureAsync(client, r, opt, progress, ct).ConfigureAwait(false);
        return r;
    }

    /// <summary>
    /// Opens a temporary connection with the given configuration, tests, and
    /// closes it. Use only while the agent itself is not connected: the
    /// server keeps one session per device.
    /// </summary>
    public static async Task<ConnectivityReport> RunStandaloneAsync(AgentConfig cfg, IAgentLog log, ConnectivityOptions opt,
        IProgress<string>? progress, CancellationToken ct, PlatformAuth? platform = null)
    {
        var r = new ConnectivityReport { TemporaryConnection = true };
        try
        {
            progress?.Report("Checking the configuration…");
            var problems = cfg.Validate();
            if (problems.Count > 0)
            {
                return Fail(r, "configuration: " + string.Join("; ", problems));
            }
            var guard = new PathGuard(cfg.Roots);
            if (guard.Roots.Count == 0)
            {
                return Fail(r, "no usable shared folders: " + string.Join("; ", guard.Rejected));
            }
            using var ca = CertificateLoader.LoadCa(cfg.CaCertificate);
            using var cert = CertificateLoader.LoadClientCertificate(cfg);
            TokenProvider? tokens = null;
            string? dcpToken = null;
            if (!string.IsNullOrWhiteSpace(cfg.TokenFile))
            {
                tokens = new TokenProvider(cfg.TokenFile);
                var tok = tokens.Current();
                if (tok is null || tok.IsExpired(TimeSpan.Zero))
                {
                    return Fail(r, tok is null ? $"no DCP token in {cfg.TokenFile}" : $"DCP token expired at {tok.Expires?.ToLocalTime():yyyy-MM-dd HH:mm}");
                }
                dcpToken = tok.Token;
            }
            progress?.Report($"Connecting to {cfg.Server} (QUIC, UDP)…");
            var client = await TunnelClient.ConnectAsync(cfg, cert, ca, guard, dcpToken, platform, log, ct).ConfigureAwait(false);
            await using (client.ConfigureAwait(false))
            {
                r.RemoteEndPoint = client.RemoteEndPoint;
                r.Handshake = client.HandshakeTime;
                r.Hello = client.HelloTime;
                using var stop = CancellationTokenSource.CreateLinkedTokenSource(ct);
                var run = client.RunAsync(tokens, null, stop.Token);
                r.Binding = client.Binding;
                try
                {
                    await MeasureAsync(client, r, opt, progress, ct).ConfigureAwait(false);
                }
                finally
                {
                    stop.Cancel();
                    await run.ConfigureAwait(false);
                }
            }
            return r;
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested)
        {
            return Fail(r, "cancelled");
        }
        catch (Exception ex)
        {
            string msg = ex is AuthenticationFailedException ? "server certificate rejected: " + ex.Message
                : TunnelClient.Describe(ex) ?? ex.Message;
            return Fail(r, msg);
        }
    }

    private static ConnectivityReport Fail(ConnectivityReport r, string message)
    {
        r.Success = false;
        r.Summary = message;
        return r;
    }

    private static async Task MeasureAsync(TunnelClient client, ConnectivityReport r, ConnectivityOptions opt,
        IProgress<string>? progress, CancellationToken ct)
    {
        try
        {
            progress?.Report("Reading server version…");
            r.Server = await client.RequestServerInfoAsync(ct).ConfigureAwait(false);
            if (r.Server.ProtocolVersion != BuildInfo.ProtocolVersion)
            {
                r.Notes.Add($"protocol version differs: client {BuildInfo.ProtocolVersion}, server {r.Server.ProtocolVersion}");
            }

            progress?.Report($"Measuring round-trip time ({opt.Pings} pings)…");
            r.Rtt = RttStats.From(await client.MeasureRttAsync(opt.Pings, ct).ConfigureAwait(false));

            if (r.Server.SpeedTestMaxMs == 0)
            {
                r.Notes.Add("bandwidth test is disabled on the server");
            }
            else
            {
                double seconds = Math.Min(opt.Seconds, r.Server.SpeedTestMaxMs / 1000.0);
                int streams = (int)Math.Min(opt.Streams, Math.Max(1, r.Server.SpeedTestMaxStreams));
                var duration = TimeSpan.FromSeconds(seconds);
                r.Download = await RunDirectionAsync(client, SpeedTestDirection.Download, streams, duration, progress, ct).ConfigureAwait(false);
                r.Upload = await RunDirectionAsync(client, SpeedTestDirection.Upload, streams, duration, progress, ct).ConfigureAwait(false);
            }
            bool speedFailed = (r.Download?.Bytes ?? 1) == 0 || (r.Upload?.Bytes ?? 1) == 0;
            r.Success = !speedFailed;
            r.Summary = r.Download is null
                ? $"connected, round trip {r.Rtt.AvgMs:0.0} ms"
                : $"round trip {r.Rtt.AvgMs:0.0} ms, download {r.Download.Mbps:0.0} Mbit/s, upload {r.Upload!.Mbps:0.0} Mbit/s";
            if (speedFailed)
            {
                r.Summary = "bandwidth test failed: " + string.Join("; ", (r.Download?.Errors ?? Array.Empty<string>()).Concat(r.Upload?.Errors ?? Array.Empty<string>()).Distinct());
            }
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested)
        {
            r.Success = false;
            r.Summary = "cancelled";
        }
        catch (Exception ex)
        {
            r.Success = false;
            r.Summary = TunnelClient.Describe(ex) ?? ex.Message;
        }
    }

    private static async Task<SpeedTestOutcome> RunDirectionAsync(TunnelClient client, SpeedTestDirection dir, int streams,
        TimeSpan duration, IProgress<string>? progress, CancellationToken ct)
    {
        string name = dir == SpeedTestDirection.Download ? "Download" : "Upload";
        long bytes = 0;
        var sw = Stopwatch.StartNew();
        using var ticker = new Timer(_ =>
        {
            double s = Math.Max(0.001, sw.Elapsed.TotalSeconds);
            progress?.Report($"{name} test ({streams} streams, {duration.TotalSeconds:0} s): {Interlocked.Read(ref bytes) * 8 / 1e6 / s:0.0} Mbit/s so far");
        }, null, 500, 500);
        progress?.Report($"{name} test ({streams} streams, {duration.TotalSeconds:0} s)…");
        return await client.SpeedTestAsync(dir, streams, duration, n => Interlocked.Add(ref bytes, n), ct).ConfigureAwait(false);
    }
}
