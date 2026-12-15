using System.IO;
using AgentConnector.Core;
using AgentConnector.Core.Config;
using AgentConnector.Core.Platform;
using AgentConnector.Core.Security;
using AgentConnector.Core.Tunnel;

namespace AgentConnector;

/// <summary>Command-line mode of AgentConnector.exe.</summary>
public static class Cli
{
    private const string Usage = """
        AgentConnector - DesktopConnector agent

        Without arguments the desktop window opens. Command-line mode:
          AgentConnector run [--config FILE] [--exit-after SECONDS] [--verbose] [--email E --password-stdin]
          AgentConnector check [--config FILE]
          AgentConnector speedtest [--config FILE] [--streams N] [--seconds S]
          AgentConnector login [--config FILE] [--email E] [--password-stdin]
          AgentConnector logout [--config FILE]
          AgentConnector whoami [--config FILE]
          AgentConnector version
          AgentConnector init-config [--config FILE]
          AgentConnector import-cert --cert DEVICE.crt --key DEVICE.key
          AgentConnector selftest

        The default configuration file is %APPDATA%\AgentConnector\config.json.
        From cmd.exe use "start /wait AgentConnector ..." so that the prompt waits.
        """;

    public static async Task<int> RunAsync(string[] args)
    {
        if (args[0] is "-h" or "--help" or "help" or "/?")
        {
            Console.WriteLine(Usage);
            return 0;
        }
        try
        {
            return args[0] switch
            {
                "run" => await RunAgentAsync(args).ConfigureAwait(false),
                "check" => Check(args),
                "speedtest" => await SpeedTestAsync(args).ConfigureAwait(false),
                "version" or "--version" => Version(),
                "login" => await LoginAsync(args).ConfigureAwait(false),
                "logout" => await LogoutAsync(args).ConfigureAwait(false),
                "whoami" => await WhoAmIAsync(args).ConfigureAwait(false),
                "init-config" => InitConfig(args),
                "import-cert" => ImportCert(args),
                "selftest" => SelfTest.Run(),
                _ => Fail($"unknown command '{args[0]}'\n\n{Usage}"),
            };
        }
        catch (Exception ex)
        {
            return Fail(ex.Message);
        }
    }

    private static int Fail(string message)
    {
        Console.Error.WriteLine("error: " + message);
        return 1;
    }

    private static string? Opt(string[] args, string name)
    {
        int i = Array.IndexOf(args, name);
        return i >= 0 && i + 1 < args.Length ? args[i + 1] : null;
    }

    private static string ConfigPath(string[] args) => Opt(args, "--config") ?? AgentConfig.DefaultPath;

    public static string ClientVersionText()
    {
        return $"""
            AgentConnector {BuildInfo.Version}
              source:     {BuildInfo.SourceHash}
              built:      {BuildInfo.BuildTime}
              runtime:    {BuildInfo.Runtime}
              WinAppSDK:  {UiInfo.WindowsAppSdkVersion}
              packaging:  {BuildInfo.Packaging}
              protocol:   {BuildInfo.ProtocolVersion}
              os:         {BuildInfo.OS}
              executable: {BuildInfo.ExecutablePath}
            """;
    }

    private static int Version()
    {
        Console.WriteLine(ClientVersionText());
        return 0;
    }

    private static async Task<int> RunAgentAsync(string[] args)
    {
        var cfg = AgentConfig.Load(ConfigPath(args));
        var log = new ConsoleLog(args.Contains("--verbose") ? LogLevel.Debug : LogLevel.Info);
        using var cts = new CancellationTokenSource();
        Console.CancelKeyPress += (_, e) =>
        {
            e.Cancel = true;
            cts.Cancel();
        };
        if (Opt(args, "--exit-after") is { } s && int.TryParse(s, out int secs))
        {
            cts.CancelAfter(TimeSpan.FromSeconds(secs));
        }
        log.Info($"AgentConnector {BuildInfo.Version} ({BuildInfo.Packaging}), {BuildInfo.Runtime}");
        using var platform = await OpenPlatformAsync(cfg, args, log, cts.Token).ConfigureAwait(false);
        var host = new AgentHost(cfg, log, platform);
        if (platform is not null)
        {
            platform.Changed += what => _ = host.NotifySignInChangedAsync(CancellationToken.None);
        }
        var counters = Task.Run(async () =>
        {
            while (!cts.IsCancellationRequested)
            {
                try
                {
                    await Task.Delay(TimeSpan.FromSeconds(60), cts.Token).ConfigureAwait(false);
                }
                catch (OperationCanceledException)
                {
                    return;
                }
                if (host.Files is { } f)
                {
                    log.Info($"counters: requests={f.Requests} sent={f.BytesSent} received={f.BytesReceived} denied={f.Denied}");
                }
            }
        });
        await host.RunAsync(cts.Token).ConfigureAwait(false);
        await counters.ConfigureAwait(false);
        return host.Status.State == AgentState.Failed ? 1 : 0;
    }

    /// <summary>
    /// Platform sign-in for run/speedtest: --email with --password-stdin signs
    /// in now (kept in memory if the credential locker is unavailable);
    /// otherwise the saved sign-in is restored. Not signed in = tmp_user.
    /// </summary>
    private static async Task<PlatformSession?> OpenPlatformAsync(AgentConfig cfg, string[] args, IAgentLog log, CancellationToken ct)
    {
        var ps = new PlatformSession(cfg.AgentServiceUrl, log);
        try
        {
            if (Opt(args, "--email") is { } email)
            {
                await ps.LoginAsync(email, ReadPassword(args), ct).ConfigureAwait(false);
            }
            else if (!await ps.TryResumeAsync(ct).ConfigureAwait(false))
            {
                log.Info("not signed in to the platform (run 'AgentConnector login'); the server files this client under tmp_user");
            }
            return ps;
        }
        catch (ApiException ex)
        {
            log.Warn("platform sign-in failed: " + AgentServiceClient.LoginErrorText(ex) + "; continuing as tmp_user");
            return ps;
        }
    }

    private static string ReadPassword(string[] args)
    {
        if (args.Contains("--password-stdin") || Console.IsInputRedirected)
        {
            return Console.In.ReadLine() ?? "";
        }
        Console.Error.Write("Password: ");
        var sb = new System.Text.StringBuilder();
        while (true)
        {
            var k = Console.ReadKey(intercept: true);
            if (k.Key == ConsoleKey.Enter)
            {
                break;
            }
            if (k.Key == ConsoleKey.Backspace)
            {
                if (sb.Length > 0)
                {
                    sb.Length--;
                }
                continue;
            }
            sb.Append(k.KeyChar);
        }
        Console.Error.WriteLine();
        return sb.ToString();
    }

    private static async Task<int> LoginAsync(string[] args)
    {
        var cfg = LoadConfigOrDefault(args);
        string email = Opt(args, "--email") ?? Prompt("Email: ");
        using var ps = new PlatformSession(cfg.AgentServiceUrl, new ConsoleLog(LogLevel.Warn));
        try
        {
            await ps.LoginAsync(email, ReadPassword(args), CancellationToken.None).ConfigureAwait(false);
        }
        catch (ApiException ex)
        {
            return Fail(AgentServiceClient.LoginErrorText(ex) + (ex.Code == "email_not_verified" ? $" ({ps.BaseUrl}/#/register)" : ""));
        }
        Console.WriteLine($"signed in: {ps.Describe()}");
        Console.WriteLine(ps.Persisted ? "the sign-in is saved in the Windows credential locker" : "warning: the sign-in could not be saved (no credential locker in this logon session)");
        return 0;
    }

    private static async Task<int> LogoutAsync(string[] args)
    {
        var cfg = LoadConfigOrDefault(args);
        using var ps = new PlatformSession(cfg.AgentServiceUrl, new ConsoleLog(LogLevel.Warn));
        await ps.TryResumeAsync(CancellationToken.None).ConfigureAwait(false);
        await ps.LogoutAsync(CancellationToken.None).ConfigureAwait(false);
        Console.WriteLine("signed out");
        return 0;
    }

    private static async Task<int> WhoAmIAsync(string[] args)
    {
        var cfg = LoadConfigOrDefault(args);
        using var ps = new PlatformSession(cfg.AgentServiceUrl, new ConsoleLog(LogLevel.Warn));
        bool ok = await ps.TryResumeAsync(CancellationToken.None).ConfigureAwait(false);
        Console.WriteLine(ok ? $"signed in: {ps.Describe()} at {ps.BaseUrl}" : $"not signed in at {ps.BaseUrl} (the server files this client under tmp_user)");
        return ok ? 0 : 1;
    }

    private static AgentConfig LoadConfigOrDefault(string[] args)
    {
        string path = ConfigPath(args);
        return File.Exists(path) ? AgentConfig.Load(path) : new AgentConfig();
    }

    private static string Prompt(string text)
    {
        Console.Error.Write(text);
        return Console.In.ReadLine()?.Trim() ?? "";
    }

    private static async Task<int> SpeedTestAsync(string[] args)
    {
        var cfg = AgentConfig.Load(ConfigPath(args));
        var opt = new ConnectivityOptions(
            Streams: int.TryParse(Opt(args, "--streams"), out int n) ? Math.Clamp(n, 1, 16) : 4,
            Seconds: double.TryParse(Opt(args, "--seconds"), System.Globalization.CultureInfo.InvariantCulture, out double sec) ? Math.Clamp(sec, 0.5, 30) : 4);
        var progress = new Progress<string>(m => Console.Error.WriteLine("  " + m));
        using var cts = new CancellationTokenSource();
        Console.CancelKeyPress += (_, e) =>
        {
            e.Cancel = true;
            cts.Cancel();
        };
        using var platform = await OpenPlatformAsync(cfg, args, new ConsoleLog(LogLevel.Warn), cts.Token).ConfigureAwait(false);
        var auth = platform is { IsSignedIn: true } ? await platform.GetPlatformAuthAsync(cts.Token).ConfigureAwait(false) : null;
        var report = await ConnectivityTester.RunStandaloneAsync(cfg, new ConsoleLog(LogLevel.Warn), opt, progress, cts.Token, auth).ConfigureAwait(false);
        Console.WriteLine($"client build  {BuildInfo.Version} ({BuildInfo.Packaging}, {BuildInfo.Runtime})");
        Console.Write(report.ToText());
        return report.Success ? 0 : 1;
    }

    private static int Check(string[] args)
    {
        string path = ConfigPath(args);
        var cfg = AgentConfig.Load(path);
        Console.WriteLine($"config      {path}");
        var problems = cfg.Validate();
        foreach (var p in problems)
        {
            Console.WriteLine($"PROBLEM     {p}");
        }
        var (host, port) = cfg.ParseServer();
        Console.WriteLine($"server      {host}:{port} (UDP), certificate name {cfg.ServerName ?? host}");
        var guard = new PathGuard(cfg.Roots);
        foreach (var r in guard.Roots)
        {
            Console.WriteLine($"share       {r.FullPath} -> {r.Canonical} {(r.Writable ? "read-write" : "read-only")}");
        }
        foreach (var r in guard.Rejected)
        {
            Console.WriteLine($"PROBLEM     shared folder ignored: {r}");
        }
        if (problems.Count == 0)
        {
            using var cert = CertificateLoader.LoadClientCertificate(cfg);
            Console.WriteLine($"device      {CertificateLoader.DeviceId(cert)} (valid until {cert.NotAfter:yyyy-MM-dd}, thumbprint {cert.Thumbprint})");
            using var ca = CertificateLoader.LoadCa(cfg.CaCertificate);
            Console.WriteLine($"ca          {ca.Subject} (valid until {ca.NotAfter:yyyy-MM-dd})");
            if (!string.IsNullOrWhiteSpace(cfg.TokenFile))
            {
                var tok = new TokenProvider(cfg.TokenFile).Current();
                Console.WriteLine(tok is null
                    ? $"PROBLEM     no DCP token in {cfg.TokenFile}"
                    : $"dcp token   user {tok.Subject}, device {tok.Device}, expires {tok.Expires?.ToLocalTime():yyyy-MM-dd HH:mm:ss}{(tok.IsExpired(TimeSpan.Zero) ? " (EXPIRED)" : "")}");
            }
        }
        Console.WriteLine($"platform    {cfg.AgentServiceUrl}");
        return problems.Count == 0 && guard.Rejected.Count == 0 ? 0 : 1;
    }

    private static int InitConfig(string[] args)
    {
        string path = ConfigPath(args);
        if (File.Exists(path))
        {
            return Fail($"{path} already exists");
        }
        string dir = Path.GetDirectoryName(Path.GetFullPath(path))!;
        new AgentConfig
        {
            Server = "dc.example.com:443",
            CaCertificate = Path.Combine(dir, "ca.crt"),
            ClientCertificate = Path.Combine(dir, "device.crt"),
            ClientKey = Path.Combine(dir, "device.key"),
            Roots = { new RootConfig { Path = Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments), Writable = false } },
        }.Save(path);
        Console.WriteLine($"wrote {path}");
        return 0;
    }

    private static int ImportCert(string[] args)
    {
        string? cert = Opt(args, "--cert"), key = Opt(args, "--key");
        if (cert is null || key is null)
        {
            return Fail("--cert and --key are required");
        }
        string thumb = CertificateLoader.ImportToStore(cert, key);
        Console.WriteLine($"imported into CurrentUser\\My (private key not exportable); thumbprint {thumb}");
        Console.WriteLine("set \"clientCertificateThumbprint\" in the configuration and delete the key file.");
        return 0;
    }
}

/// <summary>Information that needs the Windows App SDK (safe to call without UI).</summary>
public static class UiInfo
{
    /// <summary>Package version built against, plus the runtime actually loaded.</summary>
    public static string WindowsAppSdkVersion
    {
        get
        {
            string runtime = "";
            try
            {
                runtime = Microsoft.Windows.ApplicationModel.WindowsAppRuntime.RuntimeInfo.AsString;
            }
            catch (Exception)
            {
                // not available in this mode
            }
            if (string.IsNullOrEmpty(runtime))
            {
                string dll = Path.Combine(AppContext.BaseDirectory, "Microsoft.WindowsAppRuntime.dll");
                runtime = File.Exists(dll) ? System.Diagnostics.FileVersionInfo.GetVersionInfo(dll).FileVersion ?? "" : "";
            }
            string where = File.Exists(Path.Combine(AppContext.BaseDirectory, "Microsoft.WindowsAppRuntime.dll")) ? "self-contained" : "framework package";
            return $"{BuildInfo.WindowsAppSdk} ({where}{(runtime.Length > 0 ? ", runtime " + runtime : "")})";
        }
    }
}
