using System.Buffers;
using System.Buffers.Binary;
using AgentConnector.Protocol;
using Google.Protobuf;

namespace AgentConnector.Core.Protocol;

/// <summary>
/// DCP framing: 4-byte big-endian length, then a serialized <see cref="Envelope"/>.
/// Constants must match the Go server (internal/wire).
/// </summary>
public static class Frame
{
    public const string Alpn = "dcp/1";
    public const uint ProtocolVersion = 1;
    public const int MaxFrameSize = (1 << 20) + (64 << 10);
    public const int MaxDataPerFrame = 256 << 10;

    // QUIC connection close codes.
    public const long CloseNoError = 0x0;
    public const long CloseUnauthenticated = 0x101;
    public const long CloseTokenExpired = 0x102;
    public const long CloseReplaced = 0x103;
    public const long CloseProtocolError = 0x104;
    public const long CloseShutdown = 0x105;
    public const long CloseUnsupportedVersion = 0x106;

    // QUIC stream reset codes.
    public const long StreamCancelled = 0x201;
    public const long StreamAborted = 0x202;
    public const long StreamRejected = 0x203;

    public static async ValueTask WriteAsync(Stream stream, Envelope env, CancellationToken ct)
    {
        int size = env.CalculateSize();
        if (size > MaxFrameSize)
        {
            throw new InvalidDataException($"frame of {size} bytes exceeds the maximum");
        }
        byte[] buf = ArrayPool<byte>.Shared.Rent(size + 4);
        try
        {
            BinaryPrimitives.WriteUInt32BigEndian(buf, (uint)size);
            env.WriteTo(buf.AsSpan(4, size));
            await stream.WriteAsync(buf.AsMemory(0, size + 4), ct).ConfigureAwait(false);
        }
        finally
        {
            ArrayPool<byte>.Shared.Return(buf);
        }
    }

    /// <summary>Reads one frame; returns null if the stream ended cleanly between frames.</summary>
    public static async ValueTask<Envelope?> ReadAsync(Stream stream, CancellationToken ct)
    {
        byte[] hdr = new byte[4];
        int n = await stream.ReadAtLeastAsync(hdr, 4, throwOnEndOfStream: false, ct).ConfigureAwait(false);
        if (n == 0)
        {
            return null;
        }
        if (n < 4)
        {
            throw new EndOfStreamException("truncated frame header");
        }
        uint len = BinaryPrimitives.ReadUInt32BigEndian(hdr);
        if (len > MaxFrameSize)
        {
            throw new InvalidDataException($"frame of {len} bytes exceeds the maximum");
        }
        byte[] body = new byte[len];
        await stream.ReadExactlyAsync(body, ct).ConfigureAwait(false);
        return Envelope.Parser.ParseFrom(body);
    }
}
