using System.IO;

namespace AgentConnector;

/// <summary>
/// Startup diagnostics written to %LOCALAPPDATA%\AgentConnector\agent.log.
/// Set AGENTCONNECTOR_DIAG=1 to also record first-chance exceptions.
/// </summary>
public static class Diag
{
    private static readonly object Lock = new();

    public static string LogFile { get; } = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "AgentConnector", "agent.log");

    public static bool Verbose { get; } = Environment.GetEnvironmentVariable("AGENTCONNECTOR_DIAG") == "1";

    public static void Write(string message)
    {
        lock (Lock)
        {
            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(LogFile)!);
                File.AppendAllText(LogFile, $"{DateTime.Now:yyyy-MM-dd HH:mm:ss.fff} DIAG  {message}{Environment.NewLine}");
            }
            catch (Exception)
            {
                // diagnostics must never throw
            }
        }
    }

    public static void Install()
    {
        AppDomain.CurrentDomain.UnhandledException += (_, e) => Write("unhandled (AppDomain): " + e.ExceptionObject);
        TaskScheduler.UnobservedTaskException += (_, e) => Write("unobserved task: " + e.Exception);
        if (Verbose)
        {
            AppDomain.CurrentDomain.FirstChanceException += (_, e) =>
                Write($"first chance: {e.Exception.GetType().FullName}: {e.Exception.Message} (HRESULT 0x{e.Exception.HResult:x8})");
        }
    }
}
