using System.Buffers;
using System.Collections.Concurrent;
using System.Diagnostics;
using System.Net.Quic;
using System.Security.Cryptography;
using AgentConnector.Core.Protocol;
using AgentConnector.Core.Security;
using AgentConnector.Protocol;
using Google.Protobuf;
using Microsoft.Win32.SafeHandles;
using PbFileInfo = AgentConnector.Protocol.FileInfo;

namespace AgentConnector.Core.Files;

/// <summary>
/// Serves the server's file RPCs (one QUIC stream each) against the shared
/// folders. Every path goes through <see cref="PathGuard"/> first.
/// </summary>
public sealed class FileService : IAsyncDisposable
{
    private readonly PathGuard _guard;
    private readonly int _maxEntries;
    private readonly IAgentLog _log;
    private readonly ConcurrentDictionary<string, Transfer> _transfers = new();

    private long _requests;
    private long _bytesSent;
    private long _bytesReceived;
    private long _denied;

    public FileService(PathGuard guard, int maxEntries, IAgentLog log)
    {
        _guard = guard;
        _maxEntries = Math.Clamp(maxEntries, 1, 100_000);
        _log = log;
    }

    public long Requests => Interlocked.Read(ref _requests);
    public long BytesSent => Interlocked.Read(ref _bytesSent);
    public long BytesReceived => Interlocked.Read(ref _bytesReceived);
    public long Denied => Interlocked.Read(ref _denied);

    private sealed class Transfer
    {
        public required string Id { get; init; }
        public required ResolvedPath Target { get; init; }
        public required string TempPath { get; init; }
        public required SafeFileHandle Handle { get; init; }
        public required ulong Size { get; init; }
        public required byte[] BeginSha { get; init; }
        public required bool Overwrite { get; init; }
        public long Received;
    }

    public static long ToUnixNanos(DateTime utc) => (utc.Ticks - DateTime.UnixEpoch.Ticks) * 100;

    private static PbFileInfo Info(string canonical, FileSystemInfo fsi)
    {
        var attrs = fsi.Attributes;
        int slash = canonical.LastIndexOf('/');
        return new PbFileInfo
        {
            Name = slash == canonical.Length - 1 ? canonical : canonical[(slash + 1)..],
            Path = canonical,
            IsDir = fsi is DirectoryInfo,
            Size = fsi is System.IO.FileInfo f ? (ulong)f.Length : 0,
            MtimeUnixNano = ToUnixNanos(fsi.LastWriteTimeUtc),
            ReadOnly = (attrs & FileAttributes.ReadOnly) != 0,
            Hidden = (attrs & FileAttributes.Hidden) != 0,
            IsLink = (attrs & FileAttributes.ReparsePoint) != 0,
        };
    }

    private static bool IsTransportAbort(Exception ex) =>
        ex is QuicException { QuicError: QuicError.StreamAborted or QuicError.ConnectionAborted or QuicError.OperationAborted or QuicError.ConnectionIdle or QuicError.ConnectionTimeout }
        || ex is OperationCanceledException or ObjectDisposedException;

    /// <summary>Handles one server-opened stream.</summary>
    public async Task HandleStreamAsync(QuicStream stream, CancellationToken ct)
    {
        Interlocked.Increment(ref _requests);
        string what = "?";
        try
        {
            var req = await Frame.ReadAsync(stream, ct).ConfigureAwait(false);
            if (req is null)
            {
                return;
            }
            what = req.MsgCase.ToString();
            Envelope? resp;
            try
            {
                resp = req.MsgCase switch
                {
                    Envelope.MsgOneofCase.ListDirectory => List(req.ListDirectory),
                    Envelope.MsgOneofCase.StatFile => Stat(req.StatFile),
                    Envelope.MsgOneofCase.PullFile => await PullAsync(stream, req.PullFile, ct).ConfigureAwait(false),
                    Envelope.MsgOneofCase.PushFile when req.PushFile.Single => await PushSingleAsync(stream, req.PushFile, ct).ConfigureAwait(false),
                    Envelope.MsgOneofCase.PushFile => await PushTransferAsync(stream, req.PushFile, ct).ConfigureAwait(false),
                    Envelope.MsgOneofCase.PushChunk => await PushChunkAsync(req.PushChunk, ct).ConfigureAwait(false),
                    _ => throw DcpException.Invalid($"unsupported request {req.MsgCase}"),
                };
            }
            catch (Exception ex) when (!IsTransportAbort(ex))
            {
                var dex = DcpException.From(ex);
                if (dex.Code == ErrorCode.PermissionDenied)
                {
                    Interlocked.Increment(ref _denied);
                    _log.Warn($"denied {what}: {dex.Message}");
                }
                else if (dex.Code == ErrorCode.Internal)
                {
                    _log.Error($"{what} failed: {ex}");
                }
                else
                {
                    _log.Info($"{what}: {dex.Code}: {dex.Message}");
                }
                await Frame.WriteAsync(stream, DcpException.ToEnvelope(dex), ct).ConfigureAwait(false);
                stream.Abort(QuicAbortDirection.Read, Frame.StreamRejected);
                stream.CompleteWrites();
                return;
            }
            if (resp is not null)
            {
                await Frame.WriteAsync(stream, resp, ct).ConfigureAwait(false);
            }
            stream.CompleteWrites();
        }
        catch (Exception ex) when (IsTransportAbort(ex) || ex is IOException or InvalidDataException)
        {
            _log.Debug($"stream {stream.Id} ({what}) ended: {ex.Message}");
        }
        catch (Exception ex)
        {
            _log.Error($"stream {stream.Id} ({what}) failed: {ex}");
        }
        finally
        {
            try
            {
                await stream.DisposeAsync().ConfigureAwait(false);
            }
            catch (Exception)
            {
                // the connection is gone
            }
        }
    }

    private Envelope List(ListDirectoryRequest req)
    {
        var rp = _guard.Resolve(req.Path, write: false);
        var di = new DirectoryInfo(rp.FullPath);
        if (!di.Exists)
        {
            throw File.Exists(rp.FullPath)
                ? new DcpException(ErrorCode.NotDirectory, "not a directory")
                : DcpException.NotFound("directory not found");
        }
        int limit = req.MaxEntries > 0 ? Math.Min((int)req.MaxEntries, _maxEntries) : _maxEntries;
        var opts = new EnumerationOptions
        {
            IgnoreInaccessible = true,
            AttributesToSkip = 0,
            RecurseSubdirectories = false,
            ReturnSpecialDirectories = false,
        };
        var items = new List<FileSystemInfo>();
        bool truncated = false;
        foreach (var e in di.EnumerateFileSystemInfos("*", opts))
        {
            if (items.Count >= limit)
            {
                truncated = true;
                break;
            }
            items.Add(e);
        }
        items.Sort((a, b) => string.Compare(a.Name, b.Name, StringComparison.OrdinalIgnoreCase));
        var res = new ListDirectoryResponse { Dir = Info(rp.Canonical, di), Truncated = truncated };
        int budget = Frame.MaxFrameSize - (64 << 10);
        int used = res.CalculateSize();
        foreach (var e in items)
        {
            var fi = Info(PathGuard.Join(rp.Canonical, e.Name), e);
            int sz = fi.CalculateSize() + 4;
            if (used + sz > budget)
            {
                res.Truncated = true;
                break;
            }
            used += sz;
            res.Entries.Add(fi);
        }
        _log.Debug($"list {rp.Canonical}: {res.Entries.Count} entries{(res.Truncated ? " (truncated)" : "")}");
        return new Envelope { ListDirectoryResult = res };
    }

    private Envelope Stat(StatFileRequest req)
    {
        var rp = _guard.Resolve(req.Path, write: false);
        FileSystemInfo fsi = Directory.Exists(rp.FullPath) ? new DirectoryInfo(rp.FullPath) : new System.IO.FileInfo(rp.FullPath);
        if (!fsi.Exists)
        {
            throw DcpException.NotFound("not found");
        }
        return new Envelope { StatFileResult = new StatFileResponse { Info = Info(rp.Canonical, fsi) } };
    }

    private async Task<Envelope?> PullAsync(QuicStream stream, PullFileRequest req, CancellationToken ct)
    {
        var rp = _guard.Resolve(req.Path, write: false);
        if (Directory.Exists(rp.FullPath))
        {
            throw new DcpException(ErrorCode.IsDirectory, "is a directory");
        }
        using var h = File.OpenHandle(rp.FullPath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete, FileOptions.Asynchronous);
        long size = RandomAccess.GetLength(h);
        if (req.ExpectMtimeUnixNano != 0 &&
            ((ulong)size != req.ExpectSize || ToUnixNanos(File.GetLastWriteTimeUtc(h)) != req.ExpectMtimeUnixNano))
        {
            throw new DcpException(ErrorCode.FileChanged, "file changed since it was examined");
        }
        ulong off = req.Offset, n = req.Length;
        if (off > (ulong)size)
        {
            throw DcpException.Invalid("offset beyond end of file");
        }
        if (n == 0 || off + n > (ulong)size)
        {
            n = (ulong)size - off;
        }
        byte[] buf = ArrayPool<byte>.Shared.Rent((int)Math.Max(1, Math.Min(n, Frame.MaxDataPerFrame)));
        try
        {
            ulong sent = 0;
            while (sent < n)
            {
                int k = (int)Math.Min((ulong)Math.Min(buf.Length, Frame.MaxDataPerFrame), n - sent);
                int m = await RandomAccess.ReadAsync(h, buf.AsMemory(0, k), (long)(off + sent), ct).ConfigureAwait(false);
                if (m == 0)
                {
                    break;
                }
                var data = new DataChunk { Offset = off + sent, Data = UnsafeByteOperations.UnsafeWrap(buf.AsMemory(0, m)) };
                await Frame.WriteAsync(stream, new Envelope { Data = data }, ct).ConfigureAwait(false);
                sent += (ulong)m;
                Interlocked.Add(ref _bytesSent, m);
            }
            bool eof = off + sent >= (ulong)size;
            await Frame.WriteAsync(stream, new Envelope { PullFileEnd = new PullFileEnd { Bytes = sent, Eof = eof } }, ct).ConfigureAwait(false);
            _log.Debug($"pull {rp.Canonical} {off}+{sent}");
        }
        finally
        {
            ArrayPool<byte>.Shared.Return(buf);
        }
        return null;
    }

    private (ResolvedPath Target, string TempPath, string Id) PrepareTarget(PushFileBegin req)
    {
        var rp = _guard.Resolve(req.Path, write: true);
        if (rp.IsRoot)
        {
            throw DcpException.Invalid("cannot write to the shared folder itself");
        }
        string parent = Path.GetDirectoryName(rp.FullPath)!;
        if (!Directory.Exists(parent))
        {
            throw File.Exists(parent)
                ? new DcpException(ErrorCode.NotDirectory, "parent is not a directory")
                : DcpException.NotFound("parent directory does not exist");
        }
        if (Directory.Exists(rp.FullPath))
        {
            throw new DcpException(ErrorCode.IsDirectory, "target is a directory");
        }
        if (!req.Overwrite && File.Exists(rp.FullPath))
        {
            throw new DcpException(ErrorCode.AlreadyExists, "file exists (use overwrite)");
        }
        if (req.Sha256.Length is not (0 or 32))
        {
            throw DcpException.Invalid("sha256 must be 32 bytes");
        }
        try
        {
            long free = new DriveInfo(rp.FullPath[..3]).AvailableFreeSpace;
            if ((ulong)free < req.TotalSize)
            {
                throw new DcpException(ErrorCode.ResourceExhausted, "not enough free disk space");
            }
        }
        catch (Exception ex) when (ex is not DcpException)
        {
            // free space unknown: let the write fail if it must
        }
        string id = Convert.ToHexString(RandomNumberGenerator.GetBytes(12)).ToLowerInvariant();
        return (rp, Path.Combine(parent, ".~dcp-" + id + ".part"), id);
    }

    private static SafeFileHandle CreateTemp(string tempPath, ulong size)
    {
        var h = File.OpenHandle(tempPath, FileMode.CreateNew, FileAccess.ReadWrite, FileShare.None,
            FileOptions.Asynchronous, preallocationSize: (long)size);
        try
        {
            File.SetAttributes(tempPath, FileAttributes.Hidden);
        }
        catch (Exception)
        {
            // cosmetic only
        }
        return h;
    }

    private static void Discard(SafeFileHandle h, string tempPath)
    {
        h.Dispose();
        try
        {
            File.Delete(tempPath);
        }
        catch (Exception)
        {
            // best effort
        }
    }

    /// <summary>Verifies, flushes and atomically moves the temp file into place. Closes the handle.</summary>
    private static Envelope Finish(SafeFileHandle h, string tempPath, ResolvedPath target, bool overwrite,
        byte[] sum, byte[] beginSha, ByteString commitSha)
    {
        if (commitSha.Length != 32)
        {
            throw DcpException.Invalid("commit needs a 32-byte sha256");
        }
        if (!commitSha.Span.SequenceEqual(sum) || (beginSha.Length != 0 && !beginSha.AsSpan().SequenceEqual(sum)))
        {
            throw new DcpException(ErrorCode.ChecksumMismatch, "sha256 of the received data does not match");
        }
        using (var fs = new FileStream(h, FileAccess.ReadWrite, 1, isAsync: true))
        {
            fs.Flush(flushToDisk: true);
        }
        File.SetAttributes(tempPath, FileAttributes.Normal);
        File.Move(tempPath, target.FullPath, overwrite);
        var fi = new System.IO.FileInfo(target.FullPath);
        return new Envelope { PushFileResult = new PushFileResult { Info = Info(target.Canonical, fi), Sha256 = ByteString.CopyFrom(sum) } };
    }

    private async Task<Envelope> PushSingleAsync(QuicStream stream, PushFileBegin req, CancellationToken ct)
    {
        var (target, temp, _) = PrepareTarget(req);
        var sw = Stopwatch.StartNew();
        var h = CreateTemp(temp, req.TotalSize);
        bool ok = false;
        try
        {
            using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
            ulong written = 0;
            while (true)
            {
                var env = await Frame.ReadAsync(stream, ct).ConfigureAwait(false)
                    ?? throw DcpException.Invalid("stream ended before commit");
                if (env.MsgCase == Envelope.MsgOneofCase.Data)
                {
                    var d = env.Data;
                    if (d.Offset != written || written + (ulong)d.Data.Length > req.TotalSize)
                    {
                        throw DcpException.Invalid("bad data offset");
                    }
                    await RandomAccess.WriteAsync(h, d.Data.Memory, (long)written, ct).ConfigureAwait(false);
                    hash.AppendData(d.Data.Span);
                    written += (ulong)d.Data.Length;
                    Interlocked.Add(ref _bytesReceived, d.Data.Length);
                }
                else if (env.MsgCase == Envelope.MsgOneofCase.PushFileCommit)
                {
                    if (written != req.TotalSize)
                    {
                        throw DcpException.Invalid($"received {written} of {req.TotalSize} bytes");
                    }
                    var result = Finish(h, temp, target, req.Overwrite, hash.GetHashAndReset(), req.Sha256.ToByteArray(), env.PushFileCommit.Sha256);
                    ok = true;
                    _log.Info($"received {target.Canonical} ({FormatSize(written)}, {sw.ElapsedMilliseconds} ms)");
                    return result;
                }
                else
                {
                    throw DcpException.Invalid($"unexpected {env.MsgCase} in push");
                }
            }
        }
        finally
        {
            if (!ok)
            {
                Discard(h, temp);
            }
        }
    }

    private async Task<Envelope> PushTransferAsync(QuicStream stream, PushFileBegin req, CancellationToken ct)
    {
        var (target, temp, id) = PrepareTarget(req);
        var sw = Stopwatch.StartNew();
        var t = new Transfer
        {
            Id = id,
            Target = target,
            TempPath = temp,
            Handle = CreateTemp(temp, req.TotalSize),
            Size = req.TotalSize,
            BeginSha = req.Sha256.ToByteArray(),
            Overwrite = req.Overwrite,
        };
        _transfers[id] = t;
        bool ok = false;
        try
        {
            await Frame.WriteAsync(stream, new Envelope { PushFileAccepted = new PushFileAccepted { TransferId = id } }, ct).ConfigureAwait(false);
            // Wait for the commit. If the server resets this stream, the read throws and the transfer is discarded.
            var env = await Frame.ReadAsync(stream, ct).ConfigureAwait(false)
                ?? throw DcpException.Invalid("transfer stream ended before commit");
            if (env.MsgCase != Envelope.MsgOneofCase.PushFileCommit)
            {
                throw DcpException.Invalid($"unexpected {env.MsgCase} on transfer stream");
            }
            long received = Interlocked.Read(ref t.Received);
            if ((ulong)received != t.Size)
            {
                throw DcpException.Invalid($"received {received} of {t.Size} bytes");
            }
            byte[] sum = await HashFileAsync(t.Handle, t.Size, ct).ConfigureAwait(false);
            var result = Finish(t.Handle, temp, target, t.Overwrite, sum, t.BeginSha, env.PushFileCommit.Sha256);
            ok = true;
            _log.Info($"received {target.Canonical} ({FormatSize(t.Size)}, {sw.ElapsedMilliseconds} ms)");
            return result;
        }
        finally
        {
            _transfers.TryRemove(id, out _);
            if (!ok)
            {
                Discard(t.Handle, temp);
                _log.Info($"transfer of {target.Canonical} aborted");
            }
        }
    }

    private static async Task<byte[]> HashFileAsync(SafeFileHandle h, ulong size, CancellationToken ct)
    {
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        byte[] buf = ArrayPool<byte>.Shared.Rent(1 << 20);
        try
        {
            long off = 0;
            while ((ulong)off < size)
            {
                int m = await RandomAccess.ReadAsync(h, buf.AsMemory(0, (int)Math.Min((ulong)buf.Length, size - (ulong)off)), off, ct).ConfigureAwait(false);
                if (m == 0)
                {
                    break;
                }
                hash.AppendData(buf, 0, m);
                off += m;
            }
            return hash.GetHashAndReset();
        }
        finally
        {
            ArrayPool<byte>.Shared.Return(buf);
        }
    }

    private async Task<Envelope> PushChunkAsync(PushChunk req, CancellationToken ct)
    {
        if (!_transfers.TryGetValue(req.TransferId, out var t))
        {
            throw DcpException.NotFound("unknown transfer");
        }
        var data = req.Data;
        if (req.Offset + (ulong)data.Length > t.Size)
        {
            throw DcpException.Invalid("chunk beyond the declared size");
        }
        await RandomAccess.WriteAsync(t.Handle, data.Memory, (long)req.Offset, ct).ConfigureAwait(false);
        Interlocked.Add(ref t.Received, data.Length);
        Interlocked.Add(ref _bytesReceived, data.Length);
        return new Envelope { ChunkAck = new ChunkAck { Offset = req.Offset, Length = (uint)data.Length } };
    }

    public static string FormatSize(ulong n) => n switch
    {
        >= 1UL << 30 => $"{n / (double)(1UL << 30):0.##} GiB",
        >= 1UL << 20 => $"{n / (double)(1UL << 20):0.##} MiB",
        >= 1UL << 10 => $"{n / 1024.0:0.##} KiB",
        _ => $"{n} B",
    };

    public ValueTask DisposeAsync()
    {
        foreach (var t in _transfers.Values)
        {
            Discard(t.Handle, t.TempPath);
        }
        _transfers.Clear();
        return ValueTask.CompletedTask;
    }
}
