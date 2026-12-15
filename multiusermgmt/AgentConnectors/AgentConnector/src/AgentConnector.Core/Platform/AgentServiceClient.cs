using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace AgentConnector.Core.Platform;

/// <summary>Error from AgentService: {"detail":{"code","message","fields"}}.</summary>
public sealed class ApiException : Exception
{
    public int Status { get; }
    public string Code { get; }
    public IReadOnlyList<string> Fields { get; }

    public ApiException(int status, string code, string message, IReadOnlyList<string>? fields = null) : base(message)
    {
        Status = status;
        Code = code;
        Fields = fields ?? Array.Empty<string>();
    }
}

public sealed class PlatformUser
{
    [JsonPropertyName("id")] public string Id { get; set; } = "";
    [JsonPropertyName("email")] public string Email { get; set; } = "";
    [JsonPropertyName("display_name")] public string? DisplayName { get; set; }
}

public sealed class TokenReply
{
    [JsonPropertyName("access_token")] public string AccessToken { get; set; } = "";
    [JsonPropertyName("expires_in")] public int ExpiresIn { get; set; }
    [JsonPropertyName("refresh_token")] public string? RefreshToken { get; set; }
    [JsonPropertyName("refresh_expires_in")] public int RefreshExpiresIn { get; set; }
    [JsonPropertyName("user")] public PlatformUser User { get; set; } = new();
}

/// <summary>
/// Sign-in endpoints of the agent platform (AgentService), desktop variant:
/// POST /api/auth/login (with "client":"desktop"), /api/auth/refresh,
/// /api/auth/logout. Only HTTPS is allowed, except http to the local machine
/// for development.
/// </summary>
public sealed class AgentServiceClient : IDisposable
{
    public const string DefaultBaseUrl = "https://cloudtools.ltd/AgentService";

    private static readonly JsonSerializerOptions Json = new() { PropertyNameCaseInsensitive = true };
    private readonly HttpClient _http;

    public string BaseUrl { get; }

    public AgentServiceClient(string baseUrl)
    {
        BaseUrl = ValidateBaseUrl(baseUrl);
        _http = new HttpClient { Timeout = TimeSpan.FromSeconds(30) };
        _http.DefaultRequestHeaders.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
        _http.DefaultRequestHeaders.UserAgent.ParseAdd("AgentConnector/" + BuildInfo.Version);
    }

    /// <summary>Normalizes the base URL; https only, or http to localhost.</summary>
    public static string ValidateBaseUrl(string url)
    {
        url = (url ?? "").Trim().TrimEnd('/');
        if (!Uri.TryCreate(url, UriKind.Absolute, out var u))
        {
            throw new ArgumentException($"not a valid URL: '{url}'");
        }
        bool local = u.IsLoopback;
        if (u.Scheme != Uri.UriSchemeHttps && !(u.Scheme == Uri.UriSchemeHttp && local))
        {
            throw new ArgumentException("the platform address must use https:// (http:// only to this computer for development)");
        }
        return url;
    }

    public async Task<TokenReply> LoginAsync(string email, string password, CancellationToken ct) =>
        (await PostAsync<TokenReply>("/api/auth/login", new { email, password, client = "desktop" }, ct).ConfigureAwait(false))!;

    public async Task<TokenReply> RefreshAsync(string refreshToken, CancellationToken ct) =>
        (await PostAsync<TokenReply>("/api/auth/refresh", new { refresh_token = refreshToken }, ct).ConfigureAwait(false))!;

    public async Task LogoutAsync(string refreshToken, CancellationToken ct) =>
        await PostAsync<object>("/api/auth/logout", new { refresh_token = refreshToken }, ct).ConfigureAwait(false);

    private async Task<T?> PostAsync<T>(string path, object body, CancellationToken ct) where T : class
    {
        using var content = new StringContent(JsonSerializer.Serialize(body), Encoding.UTF8, "application/json");
        HttpResponseMessage resp;
        try
        {
            resp = await _http.PostAsync(BaseUrl + path, content, ct).ConfigureAwait(false);
        }
        catch (HttpRequestException ex)
        {
            throw new ApiException(0, "network_error", "无法连接服务器：" + ex.Message);
        }
        catch (TaskCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiException(0, "timeout", "连接服务器超时，请稍后再试");
        }
        using (resp)
        {
            string text = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            if (resp.IsSuccessStatusCode)
            {
                if (resp.StatusCode == HttpStatusCode.NoContent || typeof(T) == typeof(object))
                {
                    return null;
                }
                return JsonSerializer.Deserialize<T>(text, Json) ?? throw new ApiException((int)resp.StatusCode, "bad_reply", "服务器返回了无法识别的内容");
            }
            throw ToApiException((int)resp.StatusCode, text);
        }
    }

    public static ApiException ToApiException(int status, string body)
    {
        try
        {
            using var doc = JsonDocument.Parse(body);
            if (doc.RootElement.TryGetProperty("detail", out var d) && d.ValueKind == JsonValueKind.Object)
            {
                string code = d.TryGetProperty("code", out var c) ? c.GetString() ?? "" : "";
                string msg = d.TryGetProperty("message", out var m) ? m.GetString() ?? "" : "";
                var fields = d.TryGetProperty("fields", out var f) && f.ValueKind == JsonValueKind.Array
                    ? f.EnumerateArray().Select(x => x.GetString() ?? "").ToList()
                    : null;
                return new ApiException(status, code, msg.Length > 0 ? msg : $"请求失败（HTTP {status}）", fields);
            }
        }
        catch (JsonException)
        {
            // not JSON, e.g. a gateway error page
        }
        return new ApiException(status, "http_error", $"请求失败（HTTP {status}）");
    }

    /// <summary>Text to show for a failed sign-in, following the platform's error codes.</summary>
    public static string LoginErrorText(ApiException ex) => ex.Code switch
    {
        "invalid_credentials" => "邮箱或密码不正确",
        "account_locked" => ex.Message,
        "email_not_verified" => ex.Message.Length > 0 ? ex.Message : "邮箱尚未验证，请先在网页完成注册验证",
        "account_disabled" => ex.Message.Length > 0 ? ex.Message : "账户已停用",
        _ => ex.Message,
    };

    public void Dispose() => _http.Dispose();
}
