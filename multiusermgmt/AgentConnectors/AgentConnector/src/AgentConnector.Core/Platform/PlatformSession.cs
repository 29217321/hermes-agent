using System.Text.Json;
using AgentConnector.Protocol;
using Windows.Security.Credentials;

namespace AgentConnector.Core.Platform;

/// <summary>
/// The platform sign-in (TokenService of the desktop-client design):
/// the refresh token lives in the Windows credential locker (PasswordVault),
/// the access token only in memory, the password is never stored, and no
/// token is ever logged. Refreshes are single-flight.
/// </summary>
public sealed class PlatformSession : IDisposable
{
    private readonly AgentServiceClient _api;
    private readonly IAgentLog _log;
    private readonly SemaphoreSlim _refreshLock = new(1, 1);
    private readonly string _vaultResource;
    private readonly string _profileFile;
    private string? _refreshToken;
    private string? _accessToken;
    private DateTimeOffset _accessExpires;

    public PlatformSession(string baseUrl, IAgentLog log)
    {
        _api = new AgentServiceClient(baseUrl);
        _log = log;
        _vaultResource = "AgentConnector:" + _api.BaseUrl;
        _profileFile = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "AgentConnector", "account.json");
    }

    public string BaseUrl => _api.BaseUrl;
    public string? UserId { get; private set; }
    public string? Email { get; private set; }
    public string? DisplayName { get; private set; }
    public bool IsSignedIn => _refreshToken is not null && UserId is not null;

    /// <summary>False if the refresh token could not be saved (e.g. no user credential store in this logon).</summary>
    public bool Persisted { get; private set; }

    /// <summary>Raised after sign-in, sign-out, or when the sign-in expired.</summary>
    public event Action<string>? Changed;

    public string Describe() => IsSignedIn ? $"{(string.IsNullOrEmpty(DisplayName) ? Email : $"{DisplayName} <{Email}>")} ({UserId})" : "not signed in";

    public async Task LoginAsync(string email, string password, CancellationToken ct)
    {
        var r = await _api.LoginAsync(email.Trim(), password, ct).ConfigureAwait(false);
        if (string.IsNullOrEmpty(r.RefreshToken))
        {
            throw new ApiException(200, "no_refresh_token", "服务器没有返回刷新令牌（缺少 client=desktop？）");
        }
        Apply(r);
        _refreshToken = r.RefreshToken;
        Persisted = SaveRefreshToken(r.User.Id, r.RefreshToken);
        SaveProfile();
        _log.Info($"signed in to the platform as {Describe()}{(Persisted ? "" : " (sign-in not saved: no credential store in this session)")}");
        Changed?.Invoke("signed in");
    }

    /// <summary>Signs in with the saved refresh token, if any. Returns true when signed in.</summary>
    public async Task<bool> TryResumeAsync(CancellationToken ct)
    {
        var saved = LoadRefreshToken();
        if (saved is null)
        {
            return false;
        }
        _refreshToken = saved.Value.Token;
        UserId = saved.Value.UserId;
        LoadProfile();
        try
        {
            await RefreshAsync(ct).ConfigureAwait(false);
            Persisted = true;
            _log.Info($"platform sign-in restored: {Describe()}");
            Changed?.Invoke("signed in");
            return true;
        }
        catch (ApiException ex) when (ex.Status == 401)
        {
            ClearLocal();
            _log.Info("saved platform sign-in has expired");
            return false;
        }
        catch (ApiException ex)
        {
            // Platform unreachable: keep the saved sign-in, the access token comes later.
            _log.Warn("platform sign-in restore deferred: " + ex.Message);
            Changed?.Invoke("signed in");
            return true;
        }
    }

    private void Apply(TokenReply r)
    {
        _accessToken = r.AccessToken;
        _accessExpires = DateTimeOffset.UtcNow.AddSeconds(Math.Max(30, r.ExpiresIn));
        UserId = r.User.Id;
        Email = r.User.Email;
        DisplayName = r.User.DisplayName;
    }

    private async Task RefreshAsync(CancellationToken ct)
    {
        var r = await _api.RefreshAsync(_refreshToken!, ct).ConfigureAwait(false);
        Apply(r);
        SaveProfile();
    }

    /// <summary>
    /// A valid access token (refreshed when it expires within 60 s), or null if
    /// not signed in. A rejected refresh token signs the user out.
    /// </summary>
    public async Task<string?> GetAccessTokenAsync(CancellationToken ct, bool forceRefresh = false)
    {
        if (!IsSignedIn)
        {
            return null;
        }
        if (!forceRefresh && _accessToken is not null && _accessExpires - DateTimeOffset.UtcNow > TimeSpan.FromSeconds(60))
        {
            return _accessToken;
        }
        await _refreshLock.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            if (!forceRefresh && _accessToken is not null && _accessExpires - DateTimeOffset.UtcNow > TimeSpan.FromSeconds(60))
            {
                return _accessToken;
            }
            if (!IsSignedIn)
            {
                return null;
            }
            await RefreshAsync(ct).ConfigureAwait(false);
            return _accessToken;
        }
        catch (ApiException ex) when (ex.Status == 401)
        {
            ClearLocal();
            _log.Warn("platform sign-in expired; please sign in again");
            Changed?.Invoke("expired");
            return null;
        }
        finally
        {
            _refreshLock.Release();
        }
    }

    /// <summary>Credentials for the DesktopConnector server, or null when not signed in.</summary>
    public async Task<PlatformAuth?> GetPlatformAuthAsync(CancellationToken ct)
    {
        string? token;
        try
        {
            token = await GetAccessTokenAsync(ct).ConfigureAwait(false);
        }
        catch (ApiException ex)
        {
            _log.Warn("cannot refresh the platform sign-in now: " + ex.Message);
            token = null;
        }
        if (token is null || UserId is null)
        {
            return null;
        }
        return new PlatformAuth { UserId = UserId, AccessToken = token, Email = Email ?? "", DisplayName = DisplayName ?? "" };
    }

    public async Task LogoutAsync(CancellationToken ct)
    {
        string? rt = _refreshToken;
        ClearLocal();
        if (rt is not null)
        {
            try
            {
                await _api.LogoutAsync(rt, ct).ConfigureAwait(false);
            }
            catch (ApiException ex)
            {
                _log.Warn("platform logout request failed (local sign-in removed anyway): " + ex.Message);
            }
        }
        _log.Info("signed out of the platform");
        Changed?.Invoke("signed out");
    }

    private void ClearLocal()
    {
        _refreshToken = null;
        _accessToken = null;
        UserId = null;
        DeleteRefreshToken();
        try
        {
            File.Delete(_profileFile);
        }
        catch (Exception)
        {
            // best effort
        }
    }

    // ---- storage -----------------------------------------------------------

    private bool SaveRefreshToken(string userId, string token)
    {
        try
        {
            var vault = new PasswordVault();
            DeleteRefreshToken();
            vault.Add(new PasswordCredential(_vaultResource, userId, token));
            return true;
        }
        catch (Exception ex)
        {
            _log.Debug("credential locker unavailable: " + ex.Message);
            return false;
        }
    }

    private (string UserId, string Token)? LoadRefreshToken()
    {
        try
        {
            var vault = new PasswordVault();
            var c = vault.FindAllByResource(_vaultResource).FirstOrDefault();
            if (c is null)
            {
                return null;
            }
            c.RetrievePassword();
            return (c.UserName, c.Password);
        }
        catch (Exception)
        {
            return null; // none saved (FindAllByResource throws when empty) or no locker
        }
    }

    private void DeleteRefreshToken()
    {
        try
        {
            var vault = new PasswordVault();
            foreach (var c in vault.FindAllByResource(_vaultResource))
            {
                vault.Remove(c);
            }
        }
        catch (Exception)
        {
            // nothing saved
        }
    }

    private void SaveProfile()
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(_profileFile)!);
            File.WriteAllText(_profileFile, JsonSerializer.Serialize(new { user_id = UserId, email = Email, display_name = DisplayName, base_url = BaseUrl }));
        }
        catch (Exception)
        {
            // profile is cosmetic
        }
    }

    private void LoadProfile()
    {
        try
        {
            using var doc = JsonDocument.Parse(File.ReadAllText(_profileFile));
            var r = doc.RootElement;
            if (r.TryGetProperty("user_id", out var id) && id.GetString() == UserId)
            {
                Email = r.TryGetProperty("email", out var e) ? e.GetString() : null;
                DisplayName = r.TryGetProperty("display_name", out var d) ? d.GetString() : null;
            }
        }
        catch (Exception)
        {
            // no profile yet
        }
    }

    public void Dispose()
    {
        _api.Dispose();
        _refreshLock.Dispose();
    }
}
