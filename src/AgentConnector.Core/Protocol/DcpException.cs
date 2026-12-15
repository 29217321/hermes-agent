using AgentConnector.Protocol;

namespace AgentConnector.Core.Protocol;

/// <summary>An error with a DCP error code; sent to the server as an Error frame.</summary>
public sealed class DcpException : Exception
{
    public ErrorCode Code { get; }

    public DcpException(ErrorCode code, string message) : base(message)
    {
        Code = code;
    }

    public static DcpException NotFound(string m) => new(ErrorCode.NotFound, m);
    public static DcpException Denied(string m) => new(ErrorCode.PermissionDenied, m);
    public static DcpException Invalid(string m) => new(ErrorCode.InvalidArgument, m);

    /// <summary>Maps local exceptions to DCP error codes.</summary>
    public static DcpException From(Exception ex)
    {
        switch (ex)
        {
            case DcpException d:
                return d;
            case FileNotFoundException:
            case DirectoryNotFoundException:
                return NotFound("not found");
            case UnauthorizedAccessException:
                return Denied("access denied");
            case PathTooLongException:
                return Invalid("path too long");
            case IOException io:
                int win32 = io.HResult & 0xFFFF;
                return win32 switch
                {
                    5 => Denied("access denied"),
                    32 or 33 => new DcpException(ErrorCode.Io, "the file is in use by another process"),
                    80 or 183 => new DcpException(ErrorCode.AlreadyExists, "file already exists"),
                    39 or 112 => new DcpException(ErrorCode.ResourceExhausted, "not enough disk space"),
                    _ => new DcpException(ErrorCode.Io, io.Message),
                };
            default:
                return new DcpException(ErrorCode.Internal, "internal error");
        }
    }

    public static Envelope ToEnvelope(DcpException ex) =>
        new() { Error = new Error { Code = ex.Code, Message = ex.Message } };
}
