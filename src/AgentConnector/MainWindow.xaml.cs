using AgentConnector.Core;
using AgentConnector.Core.Tunnel;
using AgentConnector.Protocol;
using Microsoft.UI.Text;
using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.Windows.Storage.Pickers;

namespace AgentConnector;

public sealed partial class MainWindow : Window
{
    private bool _closing;

    public MainViewModel Vm { get; }

    public MainWindow()
    {
        Vm = new MainViewModel(DispatcherQueue);
        InitializeComponent();
        AppWindow.Resize(new Windows.Graphics.SizeInt32(1180, 820));
        AppWindow.Closing += OnAppWindowClosing;
        Vm.Load();
        Vm.DescribeIdentity();
        _ = Vm.InitPlatformAsync();
        Vm.Log.CollectionChanged += (_, _) =>
        {
            if (Vm.Log.Count > 0)
            {
                LogList.ScrollIntoView(Vm.Log[^1]);
            }
        };
    }

    // ---- platform sign-in ----------------------------------------------------

    private async void OnSignIn(object sender, RoutedEventArgs e)
    {
        string pw = LoginPassword.Password;
        LoginPassword.Password = ""; // never keep the password around
        await Vm.SignInAsync(pw);
    }

    private void OnPasswordKeyDown(object sender, Microsoft.UI.Xaml.Input.KeyRoutedEventArgs e)
    {
        if (e.Key == Windows.System.VirtualKey.Enter && Vm.LoginIdle)
        {
            e.Handled = true;
            OnSignIn(sender, new RoutedEventArgs());
        }
    }

    private void OnSkipSignIn(object sender, RoutedEventArgs e) => Vm.ContinueWithoutSignIn();

    private async void OnAccountButton(object sender, RoutedEventArgs e)
    {
        if (Vm.AccountButtonText == "登录")
        {
            Vm.ShowLoginPanel();
            return;
        }
        var dlg = new ContentDialog
        {
            Title = "退出登录",
            Content = "退出后，服务器会把这台电脑的数据改存到 tmp_user 下，直到你再次登录。",
            PrimaryButtonText = "退出登录",
            CloseButtonText = "取消",
            DefaultButton = ContentDialogButton.Close,
            XamlRoot = Content.XamlRoot,
        };
        if (await dlg.ShowAsync() == ContentDialogResult.Primary)
        {
            await Vm.SignOutAsync();
        }
    }

    private void OpenBrowser(string url)
    {
        try
        {
            System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(url) { UseShellExecute = true });
        }
        catch (Exception ex)
        {
            Vm.AddLog("Cannot open the browser: " + ex.Message);
        }
    }

    private void OnOpenWeb(object sender, RoutedEventArgs e) => OpenBrowser(Vm.RegisterUrl(register: false));

    private void OnOpenRegister(object sender, RoutedEventArgs e) => OpenBrowser(Vm.RegisterUrl(register: true));

    private void OnSave(object sender, RoutedEventArgs e)
    {
        Vm.Save();
        Vm.DescribeIdentity();
    }

    private void OnConnect(object sender, RoutedEventArgs e) => Vm.Connect();

    private async void OnDisconnect(object sender, RoutedEventArgs e) => await Vm.DisconnectAsync();

    private void OnImportCert(object sender, RoutedEventArgs e) => Vm.ImportCertificate();

    private void OnAddRoot(object sender, RoutedEventArgs e) => Vm.AddRoot();

    private void OnRemoveRoot(object sender, RoutedEventArgs e)
    {
        if (RootsList.SelectedItem is RootItem r)
        {
            Vm.Roots.Remove(r);
        }
    }

    private async void OnBrowseFile(object sender, RoutedEventArgs e)
    {
        string kind = (string)((FrameworkElement)sender).Tag;
        try
        {
            var picker = new FileOpenPicker(AppWindow.Id);
            picker.FileTypeFilter.Add("*");
            var result = await picker.PickSingleFileAsync();
            if (result is null)
            {
                return;
            }
            switch (kind)
            {
                case "ca":
                    Vm.CaCertificate = result.Path;
                    break;
                case "cert":
                    Vm.ClientCertificate = result.Path;
                    break;
                case "key":
                    Vm.ClientKey = result.Path;
                    break;
                case "token":
                    Vm.TokenFile = result.Path;
                    break;
            }
            Vm.DescribeIdentity();
        }
        catch (Exception ex)
        {
            Vm.AddLog("File picker: " + ex.Message + " (type the path instead)");
        }
    }

    private async void OnBrowseFolder(object sender, RoutedEventArgs e)
    {
        try
        {
            var picker = new FolderPicker(AppWindow.Id);
            var result = await picker.PickSingleFolderAsync();
            if (result is not null)
            {
                Vm.NewRootPath = result.Path;
            }
        }
        catch (Exception ex)
        {
            Vm.AddLog("Folder picker: " + ex.Message + " (type the path instead)");
        }
    }

    private async void OnAppWindowClosing(AppWindow sender, AppWindowClosingEventArgs args)
    {
        if (_closing || !Vm.IsRunning)
        {
            return;
        }
        args.Cancel = true;
        _closing = true;
        await Vm.DisconnectAsync();
        Close();
    }

    // ---- dialogs ------------------------------------------------------------

    private static TextBlock Heading(string text) =>
        new() { Text = text, FontWeight = FontWeights.SemiBold, FontSize = 15, Margin = new Thickness(0, 6, 0, 2) };

    /// <summary>Two-column key/value grid.</summary>
    private static Grid Table(IEnumerable<(string Key, string Value)> rows)
    {
        var g = new Grid { ColumnSpacing = 16, RowSpacing = 4 };
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        int i = 0;
        foreach (var (k, v) in rows)
        {
            g.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            var key = new TextBlock { Text = k, Opacity = 0.7 };
            var val = new TextBlock { Text = v, TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true };
            Grid.SetRow(key, i);
            Grid.SetRow(val, i);
            Grid.SetColumn(val, 1);
            g.Children.Add(key);
            g.Children.Add(val);
            i++;
        }
        return g;
    }

    private static IEnumerable<(string, string)> ClientRows() =>
    [
        ("Version", BuildInfo.Version),
        ("Source", BuildInfo.SourceHash),
        ("Built", BuildInfo.BuildTime),
        (".NET runtime", BuildInfo.Runtime),
        ("Windows App SDK", UiInfo.WindowsAppSdkVersion),
        ("Packaging", BuildInfo.Packaging),
        ("Protocol", BuildInfo.ProtocolVersion.ToString()),
        ("OS", BuildInfo.OS),
    ];

    private static IEnumerable<(string, string)> ServerRows(ServerInfo s)
    {
        var started = DateTimeOffset.FromUnixTimeSeconds(s.StartedUnix);
        var up = DateTimeOffset.UtcNow - started;
        return
        [
            ("Version", s.Version),
            ("Source", s.Commit),
            ("Built", s.BuildTime),
            ("Go / quic-go", $"{s.GoVersion} / {s.QuicVersion}"),
            ("Platform", s.OsArch),
            ("Protocol", s.ProtocolVersion == BuildInfo.ProtocolVersion ? $"{s.ProtocolVersion} (compatible)" : $"{s.ProtocolVersion} (client speaks {BuildInfo.ProtocolVersion})"),
            ("Running since", $"{started.ToLocalTime():yyyy-MM-dd HH:mm} ({(int)up.TotalDays} d {up.Hours} h {up.Minutes} min)"),
            ("Speed test", s.SpeedTestMaxMs == 0 ? "disabled" : $"up to {s.SpeedTestMaxMs / 1000.0:0.#} s, {s.SpeedTestMaxStreams} streams"),
        ];
    }

    private async void OnVersion(object sender, RoutedEventArgs e)
    {
        var serverPanel = new StackPanel { Spacing = 4 };
        serverPanel.Children.Add(new ProgressRing { IsActive = true, Width = 24, Height = 24, HorizontalAlignment = HorizontalAlignment.Left });
        var panel = new StackPanel { Spacing = 4, MinWidth = 520 };
        panel.Children.Add(Heading("Client (AgentConnector)"));
        panel.Children.Add(Table(ClientRows()));
        panel.Children.Add(Heading("Server (DesktopConnector)"));
        panel.Children.Add(serverPanel);
        var dlg = new ContentDialog
        {
            Title = "Version",
            Content = new ScrollViewer { Content = panel, MaxHeight = 560 },
            CloseButtonText = "Close",
            DefaultButton = ContentDialogButton.Close,
            XamlRoot = Content.XamlRoot,
        };
        var show = dlg.ShowAsync();
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var info = await Vm.GetServerInfoAsync(cts.Token);
        serverPanel.Children.Clear();
        if (info is null)
        {
            serverPanel.Children.Add(new TextBlock
            {
                Text = "Unknown: not connected yet. Connect, or run the connectivity test, to read the server version.",
                TextWrapping = TextWrapping.Wrap,
                Opacity = 0.8,
            });
        }
        else
        {
            serverPanel.Children.Add(Table(ServerRows(info)));
            if (Vm.Client is null)
            {
                serverPanel.Children.Add(new TextBlock { Text = "(from the last connection)", Opacity = 0.6 });
            }
        }
        await show;
    }

    private async void OnConnectivityTest(object sender, RoutedEventArgs e)
    {
        var status = new TextBlock { Text = "Starting…", TextWrapping = TextWrapping.Wrap };
        var bar = new ProgressBar { IsIndeterminate = true };
        var results = new StackPanel { Spacing = 4 };
        var panel = new StackPanel { Spacing = 12, MinWidth = 560 };
        panel.Children.Add(status);
        panel.Children.Add(bar);
        panel.Children.Add(results);
        var dlg = new ContentDialog
        {
            Title = "Connectivity test",
            Content = panel,
            CloseButtonText = "Close",
            DefaultButton = ContentDialogButton.Close,
            XamlRoot = Content.XamlRoot,
        };
        using var cts = new CancellationTokenSource();
        dlg.Closing += (_, _) => cts.Cancel();
        var show = dlg.ShowAsync();
        var progress = new Progress<string>(m => status.Text = m);
        ConnectivityReport report;
        try
        {
            report = await Vm.RunConnectivityTestAsync(progress, cts.Token);
        }
        catch (Exception ex)
        {
            report = new ConnectivityReport { Summary = ex.Message };
        }
        bar.Visibility = Visibility.Collapsed;
        status.Text = (report.Success ? "✔ " : "✖ ") + report.Summary;
        status.FontWeight = FontWeights.SemiBold;
        var rows = new List<(string, string)>();
        if (report.RemoteEndPoint is not null)
        {
            rows.Add(("Server", report.RemoteEndPoint + (report.TemporaryConnection ? "  (temporary test connection)" : "  (live session)")));
        }
        if (report.Server is not null)
        {
            rows.Add(("Server version", $"{report.Server.Version} ({report.Server.OsArch}, quic-go {report.Server.QuicVersion})"));
        }
        rows.Add(("Client version", $"{BuildInfo.Version} ({BuildInfo.Packaging})"));
        if (report.Handshake is not null)
        {
            rows.Add(("Handshake", $"QUIC + TLS 1.3 {report.Handshake.Value.TotalMilliseconds:0.0} ms, authorization {report.Hello?.TotalMilliseconds:0.0} ms"));
        }
        if (report.Rtt is { } rtt)
        {
            rows.Add(("Round trip", $"min {rtt.MinMs:0.00} · avg {rtt.AvgMs:0.00} · max {rtt.MaxMs:0.00} ms, jitter {rtt.JitterMs:0.00} ms"));
        }
        if (report.Download is not null)
        {
            rows.Add(("Download", ConnectivityReport.Rate(report.Download)));
        }
        if (report.Upload is not null)
        {
            rows.Add(("Upload", ConnectivityReport.Rate(report.Upload)));
        }
        foreach (var n in report.Notes)
        {
            rows.Add(("Note", n));
        }
        results.Children.Add(Table(rows));
        if (report.Download is not null && report.Upload is not null)
        {
            double top = Math.Max(1, Math.Max(report.Download.Mbps, report.Upload.Mbps));
            results.Children.Add(Heading("Bandwidth"));
            foreach (var (name, o) in new[] { ("Download", report.Download), ("Upload", report.Upload) })
            {
                var row = new Grid { ColumnSpacing = 12 };
                row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(80) });
                row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
                row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(110) });
                var label = new TextBlock { Text = name, VerticalAlignment = VerticalAlignment.Center };
                var pb = new ProgressBar { Maximum = top, Value = o.Mbps, VerticalAlignment = VerticalAlignment.Center, MinHeight = 8 };
                var val = new TextBlock { Text = $"{o.Mbps:0.0} Mbit/s", VerticalAlignment = VerticalAlignment.Center, HorizontalAlignment = HorizontalAlignment.Right };
                Grid.SetColumn(pb, 1);
                Grid.SetColumn(val, 2);
                row.Children.Add(label);
                row.Children.Add(pb);
                row.Children.Add(val);
                results.Children.Add(row);
            }
        }
        await show;
    }
}
