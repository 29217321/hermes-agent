using System.Reflection;
using System.Runtime.InteropServices;

namespace AgentConnector.Core;

/// <summary>Version and build details of the client.</summary>
public static class BuildInfo
{
    private static readonly Assembly Asm = typeof(BuildInfo).Assembly;

    private static string? Metadata(string key) =>
        (Assembly.GetEntryAssembly() ?? Asm).GetCustomAttributes<AssemblyMetadataAttribute>().FirstOrDefault(a => a.Key == key)?.Value
        ?? Asm.GetCustomAttributes<AssemblyMetadataAttribute>().FirstOrDefault(a => a.Key == key)?.Value;

    /// <summary>Product version, e.g. "0.2.0".</summary>
    public static string Version =>
        Asm.GetCustomAttribute<AssemblyInformationalVersionAttribute>()?.InformationalVersion.Split('+')[0]
        ?? Asm.GetName().Version?.ToString(3) ?? "0.0.0";

    /// <summary>Content hash of the sources the build was made from.</summary>
    public static string SourceHash => Metadata("SourceHash") ?? "unknown";

    public static string BuildTime => Metadata("BuildTime") ?? "unknown";

    public static string Runtime => RuntimeInformation.FrameworkDescription;

    public static string OS => $"{RuntimeInformation.OSDescription} ({RuntimeInformation.OSArchitecture})";

    /// <summary>
    /// True when running from a single-file bundle: either assemblies have no
    /// file location, or (IncludeAllContentForSelfExtract) the app runs from the
    /// extraction directory instead of the executable's directory.
    /// </summary>
    public static bool SingleFile
    {
        get
        {
            if (string.IsNullOrEmpty(Asm.Location))
            {
                return true;
            }
            string? exeDir = Path.GetDirectoryName(Environment.ProcessPath);
            return exeDir is not null && !string.Equals(Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory),
                Path.TrimEndingDirectorySeparator(exeDir), StringComparison.OrdinalIgnoreCase);
        }
    }

    /// <summary>True when the .NET runtime is part of the application (not a shared install).</summary>
    public static bool SelfContained =>
        string.Equals(Path.TrimEndingDirectorySeparator(RuntimeEnvironment.GetRuntimeDirectory()),
            Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory), StringComparison.OrdinalIgnoreCase);

    public static string Packaging =>
        (SingleFile ? "single file" : "loose files") + (SelfContained ? ", self-contained" : ", framework-dependent") +
        (SingleFile && !string.IsNullOrEmpty(Asm.Location) ? $" (extracted to {AppContext.BaseDirectory.TrimEnd('\\')})" : "");

    /// <summary>Windows App SDK package version the executable was built with.</summary>
    public static string WindowsAppSdk => Metadata("WindowsAppSdk") ?? "unknown";

    public static string ExecutablePath => Environment.ProcessPath ?? "?";

    public static uint ProtocolVersion => Protocol.Frame.ProtocolVersion;
}
