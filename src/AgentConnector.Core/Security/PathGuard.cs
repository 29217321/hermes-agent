using AgentConnector.Core.Config;
using AgentConnector.Core.Protocol;

namespace AgentConnector.Core.Security;

/// <summary>A shared root directory.</summary>
/// <param name="FullPath">Windows form, e.g. C:\Users\alice\Share (no trailing separator except "C:\").</param>
/// <param name="Canonical">Wire form, e.g. C:/Users/alice/Share.</param>
public sealed record SharedRoot(string FullPath, string Canonical, bool Writable);

/// <summary>A request path that passed all checks.</summary>
public sealed record ResolvedPath(SharedRoot Root, string FullPath, string Canonical)
{
    public bool IsRoot => FullPath.Length == Root.FullPath.Length;
}

/// <summary>
/// Client-side path checks. The server checks paths too, but the agent never
/// relies on that: every request path is normalized and must lie inside a
/// shared root. Rejected: relative and drive-relative paths, UNC and device
/// paths (\\server, \\?\, \\.\), "..", alternate data streams (":"), reserved
/// device names (CON, NUL, COM1...), trailing dots/spaces, and any symbolic
/// link or junction below a root.
/// </summary>
public sealed class PathGuard
{
    private static readonly HashSet<string> Reserved = BuildReserved();
    private readonly SharedRoot[] _roots;

    public IReadOnlyList<SharedRoot> Roots => _roots;

    /// <summary>Roots that could not be used, with the reason.</summary>
    public IReadOnlyList<string> Rejected { get; }

    public PathGuard(IEnumerable<RootConfig> roots)
    {
        var list = new List<SharedRoot>();
        var rejected = new List<string>();
        foreach (var r in roots)
        {
            try
            {
                if (string.IsNullOrWhiteSpace(r.Path))
                {
                    throw new ArgumentException("empty path");
                }
                string full = Path.GetFullPath(r.Path);
                if (full.StartsWith(@"\\", StringComparison.Ordinal))
                {
                    throw new ArgumentException("network and device paths cannot be shared");
                }
                if (full.Length > 3)
                {
                    full = full.TrimEnd('\\');
                }
                if (!Directory.Exists(full))
                {
                    throw new DirectoryNotFoundException("directory does not exist");
                }
                var (canonical, _) = Normalize(full);
                if (list.Any(x => x.FullPath.Equals(full, StringComparison.OrdinalIgnoreCase)))
                {
                    continue;
                }
                list.Add(new SharedRoot(full, canonical, r.Writable));
            }
            catch (Exception ex)
            {
                rejected.Add($"{r.Path}: {ex.Message}");
            }
        }
        _roots = list.ToArray();
        Rejected = rejected;
    }

    private static HashSet<string> BuildReserved()
    {
        var set = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$" };
        foreach (var d in "0123456789\u00b9\u00b2\u00b3")
        {
            set.Add("COM" + d);
            set.Add("LPT" + d);
        }
        return set;
    }

    /// <summary>Normalizes a wire path ("C:/a/b" or "C:\a\b") to canonical form and its segments.</summary>
    public static (string Canonical, string[] Segments) Normalize(string path)
    {
        if (string.IsNullOrEmpty(path) || path.Length > 4096)
        {
            throw DcpException.Invalid("empty or overlong path");
        }
        if (path.Contains('\0'))
        {
            throw DcpException.Invalid("NUL in path");
        }
        string s = path.Replace('\\', '/');
        if (s.StartsWith("//", StringComparison.Ordinal))
        {
            throw DcpException.Denied("UNC and device paths are not allowed");
        }
        if (s.Length < 2 || !char.IsAsciiLetter(s[0]) || s[1] != ':')
        {
            throw DcpException.Denied("only absolute drive paths are allowed");
        }
        if (s.Length > 2 && s[2] != '/')
        {
            throw DcpException.Invalid("drive-relative paths are not allowed");
        }
        var segs = new List<string>();
        foreach (var seg in s[2..].Split('/'))
        {
            if (seg.Length == 0 || seg == ".")
            {
                continue;
            }
            if (seg == "..")
            {
                throw DcpException.Denied("parent directory references are not allowed");
            }
            CheckSegment(seg);
            segs.Add(seg);
        }
        string canonical = char.ToUpperInvariant(s[0]) + ":/" + string.Join('/', segs);
        return (canonical, segs.ToArray());
    }

    private static void CheckSegment(string seg)
    {
        foreach (char c in seg)
        {
            if (c < 0x20 || c == 0x7f)
            {
                throw DcpException.Invalid("control character in path");
            }
            if (c is '<' or '>' or ':' or '"' or '|' or '?' or '*')
            {
                throw DcpException.Denied($"reserved character '{c}' in path (alternate data streams and wildcards are not allowed)");
            }
        }
        if (seg.EndsWith('.') || seg.EndsWith(' '))
        {
            throw DcpException.Denied("path components must not end with a dot or space");
        }
        string baseName = seg;
        int dot = baseName.IndexOf('.');
        if (dot >= 0)
        {
            baseName = baseName[..dot];
        }
        if (Reserved.Contains(baseName.TrimEnd(' ')))
        {
            throw DcpException.Denied($"reserved device name '{seg}'");
        }
    }

    /// <summary>Validates a request path. Throws <see cref="DcpException"/> when it is not allowed.</summary>
    public ResolvedPath Resolve(string wirePath, bool write)
    {
        var (canonical, segments) = Normalize(wirePath);
        string full = char.ToUpperInvariant(canonical[0]) + @":\" + string.Join('\\', segments);
        string check = Path.GetFullPath(full);
        if (!string.Equals(check, full, StringComparison.OrdinalIgnoreCase))
        {
            throw DcpException.Denied("path normalization changed the path");
        }
        SharedRoot? best = null;
        foreach (var root in _roots)
        {
            if (IsWithin(full, root.FullPath) && (best is null || root.FullPath.Length > best.FullPath.Length))
            {
                best = root;
            }
        }
        if (best is null)
        {
            throw DcpException.Denied("path is outside the shared folders");
        }
        if (write && !best.Writable)
        {
            throw DcpException.Denied("the shared folder is read-only");
        }
        CheckNoReparsePoints(best.FullPath, full);
        return new ResolvedPath(best, full, canonical);
    }

    public static bool IsWithin(string full, string root)
    {
        if (full.Equals(root, StringComparison.OrdinalIgnoreCase))
        {
            return true;
        }
        string r = root.EndsWith('\\') ? root : root + "\\";
        return full.StartsWith(r, StringComparison.OrdinalIgnoreCase);
    }

    private static void CheckNoReparsePoints(string root, string full)
    {
        if (full.Length <= root.Length)
        {
            return;
        }
        string rel = full[(root.EndsWith('\\') ? root.Length : root.Length + 1)..];
        string cur = root;
        foreach (var seg in rel.Split('\\'))
        {
            cur = Path.Combine(cur, seg);
            FileAttributes attrs;
            try
            {
                attrs = File.GetAttributes(cur);
            }
            catch (Exception e) when (e is FileNotFoundException or DirectoryNotFoundException)
            {
                return; // does not exist (yet): nothing below can be a link either
            }
            if ((attrs & FileAttributes.ReparsePoint) != 0)
            {
                throw DcpException.Denied("symbolic links and junctions inside shared folders are not followed");
            }
        }
    }

    /// <summary>Joins a canonical directory path and an entry name.</summary>
    public static string Join(string canonicalDir, string name) =>
        canonicalDir.EndsWith('/') ? canonicalDir + name : canonicalDir + "/" + name;
}
