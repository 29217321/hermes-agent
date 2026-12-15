using System.Collections.ObjectModel;
using System.IO;
using System.ComponentModel;
using System.Runtime.CompilerServices;
using AgentConnector.Core;
using AgentConnector.Core.Config;
using AgentConnector.Core.Files;
using AgentConnector.Core.Platform;
using AgentConnector.Core.Security;
using AgentConnector.Core.Tunnel;
using AgentConnector.Protocol;
using Microsoft.UI;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml.Media;

namespace AgentConnector;

public abstract class Observable : INotifyPropertyChanged
{
    public event PropertyChangedEventHandler? PropertyChanged;

    protected void Raise([CallerMemberName] string? name = null) =>
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(name));

    protected bool Set<T>(ref T field, T value, [CallerMemberName] string? name = null)
    {
        if (EqualityComparer<T>.Default.Equals(field, value))
        {
            return false;
        }
        field = value;
        Raise(name);
        return true;
    }
}

public sealed class RootItem : Observable
{
    private string _path = "";
    private bool _writable;

    public string Path { get => _path; set => Set(ref _path, value); }
    public bool Writable { get => _writable; set => Set(ref _writable, value); }
}

/// <summary>Log sink for the UI: activity list plus a rolling log file.</summary>
public sealed class UiLog : IAgentLog
{
    private readonly Action<string> _add;
    private readonly DispatcherQueue _queue;
    private readonly string _file;
    private readonly object _lock = new();

    public UiLog(Action<string> add, DispatcherQueue queue)
    {
        _add = add;
        _queue = queue;
        string dir = System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "AgentConnector");
        Directory.CreateDirectory(dir);
        _file = System.IO.Path.Combine(dir, "agent.log");
    }

    public void Write(LogLevel level, string message)
    {
        string line = $"{DateTime.Now:HH:mm:ss} {level.ToString().ToUpperInvariant(),-5} {message}";
        lock (_lock)
        {
            try
            {
                if (File.Exists(_file) && new System.IO.FileInfo(_file).Length > 5 << 20)
                {
                    File.Move(_file, _file + ".1", overwrite: true);
                }
                File.AppendAllText(_file, $"{DateTime.Now:yyyy-MM-dd} {line}{Environment.NewLine}");
            }
            catch (Exception)
            {
                // logging must never break the agent
            }
        }
        if (level >= LogLevel.Info)
        {
            _queue.TryEnqueue(() => _add(line));
        }
    }
}

public sealed class MainViewModel : Observable
{
    private readonly DispatcherQueue _queue;
    private readonly DispatcherQueueTimer _timer;
    private readonly UiLog _log;
    private AgentHost? _host;
    private CancellationTokenSource? _cts;
    private Task? _run;

    private string _server = "";
    private string _serverName = "";
    private string _ca = "";
    private string _cert = "";
    private string _key = "";
    private string _thumb = "";
    private string _tokenFile = "";
    private string _newRootPath = "";
    private bool _isRunning;
    private bool _testing;
    private string _stateText = "Stopped";
    private Brush _stateBrush = new SolidColorBrush(Colors.Gray);
    private string _statusMessage = "Not connected";
    private string _sessionInfo = "No session";
    private string _counters = "";
    private string _tokenInfo = "";
    private string _identityInfo = "";
    private string _lastTest = "";

    public MainViewModel(DispatcherQueue queue)
    {
        _queue = queue;
        _log = new UiLog(AddLog, queue);
        _timer = queue.CreateTimer();
        _timer.Interval = TimeSpan.FromSeconds(1);
        _timer.Tick += (_, _) => Refresh();
        _timer.Start();
    }

    public string ConfigPath { get; } = AgentConfig.DefaultPath;
    public string ConfigPathText => "Configuration: " + ConfigPath;
    public ObservableCollection<RootItem> Roots { get; } = new();
    public ObservableCollection<string> Log { get; } = new();
    public IAgentLog Logger => _log;

    public string Server { get => _server; set => Set(ref _server, value); }
    public string ServerName { get => _serverName; set => Set(ref _serverName, value); }
    public string CaCertificate { get => _ca; set => Set(ref _ca, value); }
    public string ClientCertificate { get => _cert; set => Set(ref _cert, value); }
    public string ClientKey { get => _key; set => Set(ref _key, value); }
    public string Thumbprint { get => _thumb; set => Set(ref _thumb, value); }
    public string TokenFile { get => _tokenFile; set => Set(ref _tokenFile, value); }
    public string NewRootPath { get => _newRootPath; set => Set(ref _newRootPath, value); }

    public bool IsRunning
    {
        get => _isRunning;
        private set
        {
            if (Set(ref _isRunning, value))
            {
                Raise(nameof(CanEdit));
            }
        }
    }

    public bool CanEdit => !IsRunning;

    public bool CanTest
    {
        get => !_testing;
        private set => Set(ref _testing, !value);
    }

    public string StateText { get => _stateText; private set => Set(ref _stateText, value); }
    public Brush StateBrush { get => _stateBrush; private set => Set(ref _stateBrush, value); }
    public string StatusMessage { get => _statusMessage; private set => Set(ref _statusMessage, value); }
    public string SessionInfo { get => _sessionInfo; private set => Set(ref _sessionInfo, value); }
    public string Counters { get => _counters; private set => Set(ref _counters, value); }
    public string TokenInfo { get => _tokenInfo; private set => Set(ref _tokenInfo, value); }
    public string IdentityInfo { get => _identityInfo; private set => Set(ref _identityInfo, value); }

    public string LastTest
    {
        get => _lastTest;
        private set
        {
            if (Set(ref _lastTest, value))
            {
                Raise(nameof(HasLastTest));
            }
        }
    }

    public bool HasLastTest => _lastTest.Length > 0;

    // ---- platform sign-in ---------------------------------------------------

    private PlatformSession? _platform;
    private string _agentServiceUrl = AgentServiceClient.DefaultBaseUrl;
    private bool _showLogin = true;
    private bool _loginBusy;
    private string _loginEmail = "";
    private string _loginError = "";
    private string _loginStatus = "";
    private string _accountText = "未登录（tmp_user）";
    private string _bindingInfo = "";

    public string AgentServiceUrl { get => _agentServiceUrl; set => Set(ref _agentServiceUrl, value); }
    public string LoginEmail { get => _loginEmail; set => Set(ref _loginEmail, value); }
    public bool ShowLogin { get => _showLogin; private set => Set(ref _showLogin, value); }

    public bool LoginBusy
    {
        get => _loginBusy;
        private set
        {
            if (Set(ref _loginBusy, value))
            {
                Raise(nameof(LoginIdle));
            }
        }
    }

    public bool LoginIdle => !_loginBusy;

    public string LoginError
    {
        get => _loginError;
        private set
        {
            if (Set(ref _loginError, value))
            {
                Raise(nameof(HasLoginError));
            }
        }
    }

    public bool HasLoginError => _loginError.Length > 0;
    public string LoginStatus { get => _loginStatus; private set => Set(ref _loginStatus, value); }
    public string AccountText { get => _accountText; private set => Set(ref _accountText, value); }
    public string AccountButtonText => _platform is { IsSignedIn: true } ? "退出登录" : "登录";
    public string BindingInfo { get => _bindingInfo; private set => Set(ref _bindingInfo, value); }
    public bool ShowEmailNotVerifiedLink { get; private set; }

    private PlatformSession PlatformFor(string url)
    {
        string norm = AgentServiceClient.ValidateBaseUrl(url);
        if (_platform is null || _platform.BaseUrl != norm)
        {
            if (_platform is not null)
            {
                _platform.Changed -= OnPlatformChanged;
                _platform.Dispose();
            }
            _platform = new PlatformSession(norm, _log);
            _platform.Changed += OnPlatformChanged;
        }
        return _platform;
    }

    private void OnPlatformChanged(string what) => _queue.TryEnqueue(() =>
    {
        UpdateAccount();
        if (what == "expired")
        {
            LoginError = "登录已失效，请重新登录";
            ShowLogin = true;
        }
        if (_host is not null)
        {
            _ = _host.NotifySignInChangedAsync(CancellationToken.None);
        }
    });

    private void UpdateAccount()
    {
        AccountText = _platform is { IsSignedIn: true } p
            ? $"{(string.IsNullOrEmpty(p.DisplayName) ? p.Email : p.DisplayName)}（{p.Email}）"
            : "未登录（tmp_user）";
        Raise(nameof(AccountButtonText));
    }

    /// <summary>At startup: restore a saved sign-in; otherwise the login panel stays open.</summary>
    public async Task InitPlatformAsync()
    {
        try
        {
            var p = PlatformFor(AgentServiceUrl);
            LoginBusy = true;
            LoginStatus = "正在恢复登录…";
            if (await p.TryResumeAsync(CancellationToken.None))
            {
                ShowLogin = false;
            }
        }
        catch (Exception ex)
        {
            LoginError = ex.Message;
        }
        finally
        {
            LoginBusy = false;
            LoginStatus = "";
            UpdateAccount();
        }
    }

    public async Task SignInAsync(string password)
    {
        LoginError = "";
        ShowEmailNotVerifiedLink = false;
        Raise(nameof(ShowEmailNotVerifiedLink));
        if (LoginEmail.Trim().Length == 0 || password.Length == 0)
        {
            LoginError = "请输入邮箱和密码";
            return;
        }
        LoginBusy = true;
        LoginStatus = "正在登录…";
        try
        {
            var p = PlatformFor(AgentServiceUrl);
            await p.LoginAsync(LoginEmail, password, CancellationToken.None);
            ShowLogin = false;
            Save();
        }
        catch (ApiException ex)
        {
            LoginError = AgentServiceClient.LoginErrorText(ex);
            ShowEmailNotVerifiedLink = ex.Code == "email_not_verified";
            Raise(nameof(ShowEmailNotVerifiedLink));
        }
        catch (ArgumentException ex)
        {
            LoginError = ex.Message;
        }
        finally
        {
            LoginBusy = false;
            LoginStatus = "";
            UpdateAccount();
        }
    }

    public void ContinueWithoutSignIn()
    {
        LoginError = "";
        ShowLogin = false;
        AddLog("Continuing without signing in: the server keeps this client's data under tmp_user.");
    }

    public void ShowLoginPanel()
    {
        LoginError = "";
        ShowLogin = true;
    }

    public async Task SignOutAsync()
    {
        if (_platform is null)
        {
            return;
        }
        await _platform.LogoutAsync(CancellationToken.None);
        UpdateAccount();
        ShowLogin = true;
    }

    public string RegisterUrl(bool register) =>
        AgentServiceClient.ValidateBaseUrl(AgentServiceUrl) + (register ? "/#/register" : "/");

    /// <summary>Live connection, if connected.</summary>
    public TunnelClient? Client => _host?.Status.State == AgentState.Connected ? _host.Client : null;

    /// <summary>Server info from the live connection or the last test.</summary>
    public ServerInfo? LastServerInfo { get; private set; }

    public void AddLog(string line)
    {
        Log.Add(line);
        while (Log.Count > 1000)
        {
            Log.RemoveAt(0);
        }
    }

    public void Load()
    {
        if (!File.Exists(ConfigPath))
        {
            AddLog($"No configuration yet: fill in the fields and press Save ({ConfigPath}).");
            return;
        }
        try
        {
            var c = AgentConfig.Load(ConfigPath);
            Server = c.Server;
            ServerName = c.ServerName ?? "";
            CaCertificate = c.CaCertificate;
            ClientCertificate = c.ClientCertificate ?? "";
            ClientKey = c.ClientKey ?? "";
            Thumbprint = c.ClientCertificateThumbprint ?? "";
            TokenFile = c.TokenFile;
            AgentServiceUrl = c.AgentServiceUrl;
            Roots.Clear();
            foreach (var r in c.Roots)
            {
                Roots.Add(new RootItem { Path = r.Path, Writable = r.Writable });
            }
        }
        catch (Exception ex)
        {
            AddLog("Could not read the configuration: " + ex.Message);
        }
    }

    private static string? NullIfEmpty(string s) => string.IsNullOrWhiteSpace(s) ? null : s.Trim();

    public AgentConfig ToConfig() => new()
    {
        Server = Server.Trim(),
        ServerName = NullIfEmpty(ServerName),
        CaCertificate = CaCertificate.Trim(),
        ClientCertificate = NullIfEmpty(ClientCertificate),
        ClientKey = NullIfEmpty(ClientKey),
        ClientCertificateThumbprint = NullIfEmpty(Thumbprint),
        TokenFile = TokenFile.Trim(),
        AgentServiceUrl = AgentServiceUrl.Trim(),
        Roots = Roots.Where(r => !string.IsNullOrWhiteSpace(r.Path)).Select(r => new RootConfig { Path = r.Path.Trim(), Writable = r.Writable }).ToList(),
    };

    public bool Save()
    {
        try
        {
            ToConfig().Save(ConfigPath);
            AddLog("Configuration saved.");
            return true;
        }
        catch (Exception ex)
        {
            AddLog("Save failed: " + ex.Message);
            return false;
        }
    }

    public void AddRoot()
    {
        string p = NewRootPath.Trim().Trim('"');
        if (p.Length == 0)
        {
            return;
        }
        if (!Directory.Exists(p))
        {
            AddLog($"Folder does not exist: {p}");
            return;
        }
        Roots.Add(new RootItem { Path = p, Writable = false });
        NewRootPath = "";
    }

    public void Connect()
    {
        if (IsRunning || !Save())
        {
            return;
        }
        var cfg = ToConfig();
        var problems = cfg.Validate();
        if (problems.Count > 0)
        {
            foreach (var p in problems)
            {
                AddLog("Problem: " + p);
            }
            ApplyStatus(new AgentStatus(AgentState.Failed, "configuration incomplete"));
            return;
        }
        _host = new AgentHost(cfg, _log, PlatformFor(cfg.AgentServiceUrl));
        _host.StatusChanged += s => _queue.TryEnqueue(() => ApplyStatus(s));
        _cts = new CancellationTokenSource();
        IsRunning = true;
        var token = _cts.Token;
        var host = _host;
        _run = Task.Run(() => host.RunAsync(token));
        _run.ContinueWith(_ => _queue.TryEnqueue(() => IsRunning = false), TaskScheduler.Default);
    }

    public async Task DisconnectAsync()
    {
        _cts?.Cancel();
        if (_run is not null)
        {
            try
            {
                await _run.WaitAsync(TimeSpan.FromSeconds(10));
            }
            catch (Exception)
            {
                // shutting down anyway
            }
        }
    }

    private static SolidColorBrush Rgb(byte r, byte g, byte b) => new(ColorHelper.FromArgb(255, r, g, b));

    private void ApplyStatus(AgentStatus s)
    {
        StateText = s.State == AgentState.WaitingForToken ? "Waiting for token" : s.State.ToString();
        StateBrush = s.State switch
        {
            AgentState.Connected => Rgb(0x0F, 0x7B, 0x0F),
            AgentState.Connecting or AgentState.Reconnecting => Rgb(0xC2, 0x6A, 0x00),
            AgentState.WaitingForToken => Rgb(0x8E, 0x6C, 0x00),
            AgentState.Failed => Rgb(0xC4, 0x2B, 0x1C),
            _ => new SolidColorBrush(Colors.Gray),
        };
        StatusMessage = s.Message;
        if (s.State == AgentState.Connected && s.Session is { } a)
        {
            if (a.Server is not null)
            {
                LastServerInfo = a.Server;
            }
            SessionInfo = $"Device {a.ClientId} · server {a.Server?.Version ?? "?"} · session {a.SessionId}\n" +
                          $"Shared: {string.Join(", ", a.Roots.Select(r => r.Path + (r.Writable ? " (rw)" : " (ro)")))}";
            if (s.Binding is { } b)
            {
                string who = b.UserId == "tmp_user" ? "tmp_user (not signed in)"
                    : $"{(b.DisplayName.Length > 0 ? b.DisplayName : b.Email)} · {b.UserId}{(b.Verified ? " · verified by the platform" : " · NOT verified")}";
                BindingInfo = $"Server user: {who}\nServer data folder: {b.DataDir}" + (b.Note.Length > 0 ? $"\nNote: {b.Note}" : "");
            }
        }
        else if (s.State is AgentState.Stopped or AgentState.Failed)
        {
            SessionInfo = "No session";
            BindingInfo = "";
        }
    }

    private void Refresh()
    {
        if (_host?.Files is { } f)
        {
            Counters = $"Requests {f.Requests:N0} · sent {FileService.FormatSize((ulong)f.BytesSent)} · received {FileService.FormatSize((ulong)f.BytesReceived)} · denied {f.Denied:N0}";
        }
        if (!string.IsNullOrWhiteSpace(TokenFile))
        {
            var t = new TokenProvider(TokenFile.Trim()).Current();
            TokenInfo = t is null
                ? "No token found in this file."
                : $"User {t.Subject ?? "?"} · device {t.Device ?? "?"} · expires {t.Expires?.ToLocalTime():yyyy-MM-dd HH:mm}" +
                  (t.IsExpired(TimeSpan.Zero) ? " (EXPIRED)" : $" (in {Remaining(t.Expires!.Value)})");
        }
        else
        {
            TokenInfo = "";
        }
    }

    private static string Remaining(DateTimeOffset exp)
    {
        var d = exp - DateTimeOffset.UtcNow;
        return d.TotalHours >= 1 ? $"{(int)d.TotalHours} h {d.Minutes} min" : $"{Math.Max(0, (int)d.TotalMinutes)} min";
    }

    public void DescribeIdentity()
    {
        try
        {
            using var cert = CertificateLoader.LoadClientCertificate(ToConfig());
            IdentityInfo = $"Device id {CertificateLoader.DeviceId(cert)}, valid until {cert.NotAfter:yyyy-MM-dd}.";
        }
        catch (Exception ex)
        {
            IdentityInfo = "Device certificate: " + ex.Message;
        }
    }

    public void ImportCertificate()
    {
        try
        {
            string thumb = CertificateLoader.ImportToStore(ClientCertificate.Trim(), ClientKey.Trim());
            Thumbprint = thumb;
            AddLog($"Imported the device certificate into CurrentUser\\My ({thumb}); the key file is no longer needed.");
            DescribeIdentity();
        }
        catch (Exception ex)
        {
            AddLog("Import failed: " + ex.Message);
        }
    }

    /// <summary>Fresh server info from the live connection, or the last one seen.</summary>
    public async Task<ServerInfo?> GetServerInfoAsync(CancellationToken ct)
    {
        if (Client is { } c)
        {
            try
            {
                LastServerInfo = await c.RequestServerInfoAsync(ct);
            }
            catch (Exception ex)
            {
                AddLog("Server info: " + ex.Message);
            }
        }
        return LastServerInfo;
    }

    /// <summary>
    /// Connectivity test: over the live session when connected, otherwise over
    /// a temporary connection made with the current settings.
    /// </summary>
    public async Task<ConnectivityReport> RunConnectivityTestAsync(IProgress<string> progress, CancellationToken ct)
    {
        CanTest = false;
        try
        {
            var opt = new ConnectivityOptions();
            ConnectivityReport report;
            if (Client is { } c)
            {
                report = await ConnectivityTester.RunAsync(c, opt, progress, ct);
            }
            else if (IsRunning)
            {
                report = new ConnectivityReport
                {
                    Summary = "The agent is not connected right now (it is reconnecting or waiting for a token). " +
                              "Wait until it is connected, or press Disconnect to test with a temporary connection.",
                };
            }
            else
            {
                var auth = _platform is { IsSignedIn: true } p ? await p.GetPlatformAuthAsync(ct) : null;
                report = await Task.Run(() => ConnectivityTester.RunStandaloneAsync(ToConfig(), _log, opt, progress, ct, auth), ct);
            }
            if (report.Server is not null)
            {
                LastServerInfo = report.Server;
            }
            LastTest = $"{report.Time:HH:mm:ss} {(report.Success ? "OK" : "FAILED")}: {report.Summary}";
            _log.Write(report.Success ? LogLevel.Info : LogLevel.Warn, "connectivity test: " + report.Summary);
            return report;
        }
        finally
        {
            CanTest = true;
        }
    }
}
