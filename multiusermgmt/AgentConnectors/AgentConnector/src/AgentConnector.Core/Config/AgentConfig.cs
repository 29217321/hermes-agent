using System.Text.Json;
using System.Text.Json.Serialization;

namespace AgentConnector.Core.Config;

public sealed class RootConfig
{
    public string Path { get; set; } = "";
    public bool Writable { get; set; }
}

/// <summary>Agent configuration, stored as JSON (default %APPDATA%\AgentConnector\config.json).</summary>
public sealed class AgentConfig
{
    /// <summary>Server address "host:port" (UDP). Port defaults to 443.</summary>
    public string Server { get; set; } = "";

    /// <summary>Name expected in the server certificate; defaults to the host part of <see cref="Server"/>.</summary>
    public string? ServerName { get; set; }

    /// <summary>PEM file of the deployment CA (trust anchor for the server certificate).</summary>
    public string CaCertificate { get; set; } = "";

    /// <summary>Device certificate PEM (used when no thumbprint is set).</summary>
    public string? ClientCertificate { get; set; }

    /// <summary>Device private key PEM (used when no thumbprint is set).</summary>
    public string? ClientKey { get; set; }

    /// <summary>Thumbprint of the device certificate in CurrentUser\My (preferred: key stays in the Windows key store).</summary>
    public string? ClientCertificateThumbprint { get; set; }

    /// <summary>Optional file holding a DCP JWT (only for servers that require one). Re-read when it changes.</summary>
    public string TokenFile { get; set; } = "";

    /// <summary>Agent platform (AgentService) used for user sign-in.</summary>
    public string AgentServiceUrl { get; set; } = Platform.AgentServiceClient.DefaultBaseUrl;

    public List<RootConfig> Roots { get; set; } = new();

    public int MaxListEntries { get; set; } = 5000;

    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        WriteIndented = true,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        ReadCommentHandling = JsonCommentHandling.Skip,
        AllowTrailingCommas = true,
    };

    public static string DefaultPath => System.IO.Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "AgentConnector", "config.json");

    public static AgentConfig Load(string path) =>
        JsonSerializer.Deserialize<AgentConfig>(File.ReadAllText(path), JsonOptions)
        ?? throw new InvalidDataException($"{path}: empty configuration");

    public void Save(string path)
    {
        Directory.CreateDirectory(System.IO.Path.GetDirectoryName(System.IO.Path.GetFullPath(path))!);
        string tmp = path + ".tmp";
        File.WriteAllText(tmp, JsonSerializer.Serialize(this, JsonOptions));
        File.Move(tmp, path, overwrite: true);
    }

    public (string Host, int Port) ParseServer()
    {
        string s = Server.Trim();
        if (s.Length == 0)
        {
            throw new InvalidDataException("server address is empty");
        }
        if (s.StartsWith('['))
        {
            int end = s.IndexOf(']');
            if (end < 0)
            {
                throw new InvalidDataException("bad IPv6 server address");
            }
            string host6 = s[1..end];
            string rest = s[(end + 1)..];
            return (host6, rest.StartsWith(':') ? ParsePort(rest[1..]) : 443);
        }
        int colon = s.LastIndexOf(':');
        if (colon > 0 && s.IndexOf(':') == colon)
        {
            return (s[..colon], ParsePort(s[(colon + 1)..]));
        }
        return (s, 443);
    }

    private static int ParsePort(string p) =>
        int.TryParse(p, out int port) && port is > 0 and < 65536 ? port : throw new InvalidDataException($"bad port '{p}'");

    /// <summary>Returns a list of problems; empty when the configuration is usable.</summary>
    public List<string> Validate()
    {
        var errors = new List<string>();
        try
        {
            ParseServer();
        }
        catch (Exception ex)
        {
            errors.Add(ex.Message);
        }
        if (!File.Exists(CaCertificate))
        {
            errors.Add($"CA certificate not found: '{CaCertificate}'");
        }
        if (string.IsNullOrWhiteSpace(ClientCertificateThumbprint))
        {
            if (!File.Exists(ClientCertificate))
            {
                errors.Add($"device certificate not found: '{ClientCertificate}'");
            }
            if (!File.Exists(ClientKey))
            {
                errors.Add($"device key not found: '{ClientKey}'");
            }
        }
        try
        {
            Platform.AgentServiceClient.ValidateBaseUrl(AgentServiceUrl);
        }
        catch (ArgumentException ex)
        {
            errors.Add("platform address: " + ex.Message);
        }
        if (Roots.Count == 0)
        {
            errors.Add("no shared folders configured");
        }
        return errors;
    }
}
