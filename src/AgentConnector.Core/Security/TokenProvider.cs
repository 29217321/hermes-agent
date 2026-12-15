using System.Text;
using System.Text.Json;

namespace AgentConnector.Core.Security;

/// <summary>Decoded (not verified) JWT claims, for scheduling and display. The server verifies the token.</summary>
public sealed record TokenInfo(string Token, string? Subject, string? Device, DateTimeOffset? Expires, DateTimeOffset? IssuedAt)
{
    public bool IsExpired(TimeSpan margin) => Expires is null || Expires.Value - margin <= DateTimeOffset.UtcNow;
}

/// <summary>Reads the user token from a file and re-reads it when the file changes.</summary>
public sealed class TokenProvider
{
    private readonly string _path;
    private DateTime _mtime;
    private TokenInfo? _cached;
    private readonly object _lock = new();

    public TokenProvider(string path)
    {
        _path = path;
    }

    public string Path => _path;

    public TokenInfo? Current()
    {
        lock (_lock)
        {
            try
            {
                var mtime = File.GetLastWriteTimeUtc(_path);
                if (_cached is null || mtime != _mtime)
                {
                    string tok = File.ReadAllText(_path).Trim();
                    _cached = tok.Length == 0 ? null : Parse(tok);
                    _mtime = mtime;
                }
            }
            catch (Exception)
            {
                // Missing or unreadable file: keep the cached token (the file may
                // be in the middle of being rewritten); null if there is none.
            }
            return _cached;
        }
    }

    public static TokenInfo Parse(string token)
    {
        string? sub = null, dev = null;
        DateTimeOffset? exp = null, iat = null;
        string[] parts = token.Split('.');
        if (parts.Length == 3)
        {
            try
            {
                using var doc = JsonDocument.Parse(Base64UrlDecode(parts[1]));
                var root = doc.RootElement;
                if (root.TryGetProperty("sub", out var s) && s.ValueKind == JsonValueKind.String) sub = s.GetString();
                if (root.TryGetProperty("dev", out var d) && d.ValueKind == JsonValueKind.String) dev = d.GetString();
                if (root.TryGetProperty("exp", out var e) && e.TryGetInt64(out long ev)) exp = DateTimeOffset.FromUnixTimeSeconds(ev);
                if (root.TryGetProperty("iat", out var i) && i.TryGetInt64(out long iv)) iat = DateTimeOffset.FromUnixTimeSeconds(iv);
            }
            catch (Exception)
            {
                // not a JWT we can read; the server will reject it
            }
        }
        return new TokenInfo(token, sub, dev, exp, iat);
    }

    private static byte[] Base64UrlDecode(string s)
    {
        var sb = new StringBuilder(s.Replace('-', '+').Replace('_', '/'));
        while (sb.Length % 4 != 0)
        {
            sb.Append('=');
        }
        return Convert.FromBase64String(sb.ToString());
    }
}
