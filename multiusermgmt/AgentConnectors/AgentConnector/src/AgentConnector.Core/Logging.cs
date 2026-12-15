namespace AgentConnector.Core;

public enum LogLevel
{
    Debug,
    Info,
    Warn,
    Error,
}

public interface IAgentLog
{
    void Write(LogLevel level, string message);
}

public static class AgentLogExtensions
{
    public static void Debug(this IAgentLog log, string m) => log.Write(LogLevel.Debug, m);
    public static void Info(this IAgentLog log, string m) => log.Write(LogLevel.Info, m);
    public static void Warn(this IAgentLog log, string m) => log.Write(LogLevel.Warn, m);
    public static void Error(this IAgentLog log, string m) => log.Write(LogLevel.Error, m);
}

/// <summary>Writes log lines to the console (stderr).</summary>
public sealed class ConsoleLog : IAgentLog
{
    private readonly LogLevel _min;
    private readonly object _lock = new();

    public ConsoleLog(LogLevel min = LogLevel.Info)
    {
        _min = min;
    }

    public void Write(LogLevel level, string message)
    {
        if (level < _min)
        {
            return;
        }
        lock (_lock)
        {
            Console.Error.WriteLine($"{DateTime.Now:yyyy-MM-dd HH:mm:ss.fff} {level.ToString().ToUpperInvariant(),-5} {message}");
        }
    }
}
