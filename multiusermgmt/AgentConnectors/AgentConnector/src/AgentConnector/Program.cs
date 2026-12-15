using System.Runtime.InteropServices;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;

namespace AgentConnector;

/// <summary>
/// Entry point. Without arguments the WinUI 3 window opens; with arguments the
/// same executable works as a command-line tool (run, check, speedtest, ...).
/// </summary>
public static class Program
{
    private const int AttachParentProcess = -1;

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool AttachConsole(int processId);

    [STAThread]
    public static int Main(string[] args)
    {
        if (args.Length > 0)
        {
            // This is a GUI-subsystem executable: borrow the parent console for
            // output, unless the output is already redirected (pipe/file).
            if (!Console.IsOutputRedirected)
            {
                AttachConsole(AttachParentProcess);
            }
            return Cli.RunAsync(args).GetAwaiter().GetResult();
        }

        Diag.Install();
        Diag.Write($"starting UI: AgentConnector {Core.BuildInfo.Version}, session {System.Diagnostics.Process.GetCurrentProcess().SessionId}, " +
                   $"interactive {Environment.UserInteractive}, base {AppContext.BaseDirectory}");
        try
        {
            WinRT.ComWrappersSupport.InitializeComWrappers();
            Application.Start(p =>
            {
                var context = new DispatcherQueueSynchronizationContext(DispatcherQueue.GetForCurrentThread());
                SynchronizationContext.SetSynchronizationContext(context);
                _ = new App();
            });
        }
        catch (Exception ex)
        {
            Diag.Write("UI failed: " + ex);
            return 1;
        }
        return 0;
    }
}
