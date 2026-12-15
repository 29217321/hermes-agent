using System.Diagnostics;
using System.Text;
using AgentConnector.Core.Config;
using AgentConnector.Core.Protocol;
using AgentConnector.Core.Security;
using AgentConnector.Protocol;
using Google.Protobuf;

namespace AgentConnector;

/// <summary>Offline checks of the path guard, framing and token parsing.</summary>
internal static class SelfTest
{
    private static int _failed;
    private static int _passed;

    private static void Check(bool ok, string name)
    {
        if (ok)
        {
            _passed++;
        }
        else
        {
            _failed++;
            Console.WriteLine("FAIL  " + name);
        }
    }

    private static ErrorCode? Code(Action a)
    {
        try
        {
            a();
            return null;
        }
        catch (DcpException ex)
        {
            return ex.Code;
        }
    }

    public static int Run()
    {
        string tmp = Path.Combine(Path.GetTempPath(), "ac-selftest-" + Guid.NewGuid().ToString("N")[..8]);
        string rw = Path.Combine(tmp, "share-rw"), ro = Path.Combine(tmp, "share-ro"), outside = Path.Combine(tmp, "outside");
        try
        {
            Directory.CreateDirectory(Path.Combine(rw, "sub"));
            Directory.CreateDirectory(ro);
            Directory.CreateDirectory(outside);
            File.WriteAllText(Path.Combine(rw, "a.txt"), "a");
            File.WriteAllText(Path.Combine(outside, "secret.txt"), "s");
            RunPathTests(rw, ro, outside);
            RunFrameTests();
            RunTokenTests();
            RunPlatformTests();
        }
        finally
        {
            try
            {
                // remove the junction first so Delete does not walk into the outside directory
                string jn = Path.Combine(rw, "jn");
                if (Directory.Exists(jn))
                {
                    Directory.Delete(jn);
                }
                Directory.Delete(tmp, recursive: true);
            }
            catch (Exception ex)
            {
                Console.WriteLine("cleanup: " + ex.Message);
            }
        }
        Console.WriteLine($"selftest: {_passed} passed, {_failed} failed");
        return _failed == 0 ? 0 : 1;
    }

    private static string W(string p) => p.Replace('\\', '/');

    private static void RunPathTests(string rw, string ro, string outside)
    {
        var guard = new PathGuard(new[]
        {
            new RootConfig { Path = rw, Writable = true },
            new RootConfig { Path = ro + "\\", Writable = false },
            new RootConfig { Path = Path.Combine(rw, "missing"), Writable = true },
        });
        Check(guard.Roots.Count == 2 && guard.Rejected.Count == 1, "roots: missing directory rejected");

        var r = guard.Resolve(W(Path.Combine(rw, "a.txt")), write: false);
        Check(r.FullPath.Equals(Path.Combine(rw, "a.txt"), StringComparison.OrdinalIgnoreCase), "resolve file in root");
        Check(guard.Resolve(W(rw).ToUpperInvariant() + "/A.TXT", write: true).Root.Writable, "case-insensitive match, writable");
        Check(guard.Resolve(Path.Combine(rw, "a.txt"), write: false) is not null, "backslash form accepted");
        Check(guard.Resolve(W(rw), write: false).IsRoot, "root itself is flagged");
        Check(guard.Resolve(W(Path.Combine(rw, "new", "deep.txt")), write: true) is not null, "non-existent path inside root");

        var denied = new Dictionary<string, (string Path, bool Write)>
        {
            ["outside root"] = (W(Path.Combine(outside, "secret.txt")), false),
            ["parent traversal"] = (W(rw) + "/../outside/secret.txt", false),
            ["traversal via sub"] = (W(rw) + "/sub/../../outside/secret.txt", false),
            ["sibling prefix"] = (W(rw) + "x/a.txt", false),
            ["UNC"] = (@"\\server\share\a.txt", false),
            ["device namespace"] = (@"\\?\" + Path.Combine(rw, "a.txt"), false),
            ["dot device"] = (@"\\.\PhysicalDrive0", false),
            ["ADS"] = (W(rw) + "/a.txt:hidden", false),
            ["ADS $DATA"] = (W(rw) + "/a.txt::$DATA", false),
            ["CON"] = (W(rw) + "/CON", false),
            ["nul.txt"] = (W(rw) + "/nul.txt", false),
            ["COM1.log"] = (W(rw) + "/com1.log", false),
            ["trailing dot"] = (W(rw) + "/a.txt.", false),
            ["trailing space"] = (W(rw) + "/a.txt ", false),
            ["wildcard"] = (W(rw) + "/*.txt", false),
            ["relative"] = ("a.txt", false),
            ["posix"] = ("/etc/passwd", false),
            ["write read-only root"] = (W(Path.Combine(ro, "x.txt")), true),
        };
        foreach (var (name, (p, write)) in denied)
        {
            var code = Code(() => guard.Resolve(p, write));
            Check(code is ErrorCode.PermissionDenied or ErrorCode.InvalidArgument, $"deny {name}: got {code?.ToString() ?? "allowed"} for {p}");
        }
        Check(Code(() => guard.Resolve("C:relative", false)) == ErrorCode.InvalidArgument, "drive-relative path");
        Check(Code(() => guard.Resolve(W(rw) + "/a\u0001b", false)) == ErrorCode.InvalidArgument, "control character");

        // A junction inside the root that points outside must not be followed.
        string jn = Path.Combine(rw, "jn");
        using var proc = Process.Start(new ProcessStartInfo("cmd.exe", $"/c mklink /J \"{jn}\" \"{outside}\"")
        {
            RedirectStandardOutput = true,
            UseShellExecute = false,
            CreateNoWindow = true,
        })!;
        proc.WaitForExit();
        if (Directory.Exists(jn))
        {
            Check(Code(() => guard.Resolve(W(jn) + "/secret.txt", false)) == ErrorCode.PermissionDenied, "junction escape (read)");
            Check(Code(() => guard.Resolve(W(jn) + "/new.txt", true)) == ErrorCode.PermissionDenied, "junction escape (write)");
            Check(Code(() => guard.Resolve(W(jn), false)) == ErrorCode.PermissionDenied, "junction itself");
        }
        else
        {
            Console.WriteLine("SKIP  junction tests (mklink /J failed)");
        }
    }

    private static void RunFrameTests()
    {
        var data = new byte[1 << 20];
        Random.Shared.NextBytes(data);
        var ms = new MemoryStream();
        Frame.WriteAsync(ms, new Envelope { PushChunk = new PushChunk { TransferId = "t", Offset = 7, Data = ByteString.CopyFrom(data) } }, default).AsTask().Wait();
        Frame.WriteAsync(ms, new Envelope { Ping = new Ping { UnixNano = 42 } }, default).AsTask().Wait();
        ms.Position = 0;
        var a = Frame.ReadAsync(ms, default).AsTask().Result;
        var b = Frame.ReadAsync(ms, default).AsTask().Result;
        var c = Frame.ReadAsync(ms, default).AsTask().Result;
        Check(a?.PushChunk?.Data.Span.SequenceEqual(data) == true && a.PushChunk.Offset == 7, "frame: 1 MiB chunk round trip");
        Check(b?.Ping?.UnixNano == 42, "frame: second frame");
        Check(c is null, "frame: clean end of stream");

        var big = new Envelope { PushChunk = new PushChunk { Data = ByteString.CopyFrom(new byte[Frame.MaxFrameSize]) } };
        bool threw = false;
        try
        {
            Frame.WriteAsync(new MemoryStream(), big, default).AsTask().Wait();
        }
        catch (AggregateException ex) when (ex.InnerException is InvalidDataException)
        {
            threw = true;
        }
        Check(threw, "frame: oversize rejected on write");

        var bad = new MemoryStream(new byte[] { 0x7f, 0xff, 0xff, 0xff });
        threw = false;
        try
        {
            Frame.ReadAsync(bad, default).AsTask().Wait();
        }
        catch (AggregateException ex) when (ex.InnerException is InvalidDataException)
        {
            threw = true;
        }
        Check(threw, "frame: oversize rejected on read");
    }

    private static void RunPlatformTests()
    {
        static bool Rejected(string url)
        {
            try
            {
                Core.Platform.AgentServiceClient.ValidateBaseUrl(url);
                return false;
            }
            catch (ArgumentException)
            {
                return true;
            }
        }
        Check(Core.Platform.AgentServiceClient.ValidateBaseUrl("https://cloudtools.ltd/AgentService/") == "https://cloudtools.ltd/AgentService", "platform: https URL normalized");
        Check(!Rejected("http://127.0.0.1:18080") && !Rejected("http://localhost:8080"), "platform: http to this computer allowed (development)");
        Check(Rejected("http://cloudtools.ltd/AgentService") && Rejected("http://10.0.0.5:8080") && Rejected("ftp://x") && Rejected("not a url"),
            "platform: plain http to other hosts refused");
        var e = Core.Platform.AgentServiceClient.ToApiException(401, "{\"detail\":{\"code\":\"invalid_credentials\",\"message\":\"x\"}}");
        Check(e.Code == "invalid_credentials" && Core.Platform.AgentServiceClient.LoginErrorText(e) == "邮箱或密码不正确", "platform: invalid_credentials text");
        e = Core.Platform.AgentServiceClient.ToApiException(422, "{\"detail\":{\"code\":\"invalid_request\",\"message\":\"邮箱格式不正确\",\"fields\":[\"email\"]}}");
        Check(e.Fields.Count == 1 && e.Fields[0] == "email" && e.Message == "邮箱格式不正确", "platform: 422 fields and message");
        e = Core.Platform.AgentServiceClient.ToApiException(502, "<html>Bad Gateway</html>");
        Check(e.Message == "请求失败（HTTP 502）", "platform: non-JSON error");
    }

    private static void RunTokenTests()
    {
        static string B64(string s) => Convert.ToBase64String(Encoding.UTF8.GetBytes(s)).TrimEnd('=').Replace('+', '-').Replace('/', '_');
        string tok = B64("{\"alg\":\"ES256\"}") + "." + B64("{\"sub\":\"alice\",\"dev\":\"win-01\",\"exp\":1900000000,\"iat\":1899996400}") + ".sig";
        var info = TokenProvider.Parse(tok);
        Check(info.Subject == "alice" && info.Device == "win-01" && info.Expires?.ToUnixTimeSeconds() == 1900000000, "token: claims parsed");
        Check(TokenProvider.Parse("garbage").Expires is null, "token: garbage tolerated");
    }
}
