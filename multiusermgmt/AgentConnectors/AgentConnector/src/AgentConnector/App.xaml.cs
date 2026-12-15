using Microsoft.UI.Xaml;

namespace AgentConnector;

public partial class App : Application
{
    private Window? _window;

    public App()
    {
        UnhandledException += (_, e) => Diag.Write($"unhandled (XAML): {e.Message} {e.Exception}");
        DebugSettings.XamlResourceReferenceFailed += (_, e) => Diag.Write("XAML resource reference failed: " + e.Message);
        DebugSettings.BindingFailed += (_, e) => Diag.Write("binding failed: " + e.Message);
        Diag.Write("App: InitializeComponent");
        InitializeComponent();
    }

    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
        try
        {
            if (Environment.GetEnvironmentVariable("AGENTCONNECTOR_PROBE") == "1")
            {
                // Diagnostics: a bare WinUI window, to tell environment problems from app problems.
                Diag.Write("App: creating bare probe window");
                _window = new Window { Content = new Microsoft.UI.Xaml.Controls.TextBlock { Text = "probe" } };
                _window.Activate();
                Diag.Write("App: probe window activated");
                return;
            }
            Diag.Write("App: creating main window");
            _window = new MainWindow();
            _window.Activate();
            Diag.Write("App: main window activated");
        }
        catch (Exception ex)
        {
            Diag.Write("App: main window failed: " + ex);
            throw;
        }
    }
}
