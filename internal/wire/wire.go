// Package wire implements DCP framing (4-byte big-endian length prefix +
// protobuf Envelope) and the error model shared by server and agent.
package wire

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"strings"

	"google.golang.org/protobuf/proto"

	"desktopconnector/internal/pb"
)

const (
	// ALPN is the QUIC application protocol identifier.
	ALPN = "dcp/1"
	// ProtocolVersion is sent in Hello.
	ProtocolVersion = 1
	// MaxFrameSize bounds one frame: the largest chunk (1 MiB) plus headroom.
	MaxFrameSize = 1<<20 + 64<<10
	// MaxDataPerFrame is the largest DataChunk payload a sender puts in a frame.
	MaxDataPerFrame = 256 << 10
)

// QUIC connection close codes (application error space).
const (
	CloseNoError            = 0x0
	CloseUnauthenticated    = 0x101
	CloseTokenExpired       = 0x102
	CloseReplaced           = 0x103
	CloseProtocolError      = 0x104
	CloseShutdown           = 0x105
	CloseUnsupportedVersion = 0x106
)

// QUIC stream reset codes.
const (
	StreamCancelled = 0x201
	StreamAborted   = 0x202
	StreamRejected  = 0x203
)

// ErrFrameTooLarge is returned for frames above MaxFrameSize.
var ErrFrameTooLarge = errors.New("wire: frame exceeds maximum size")

// Write serializes env as one frame.
func Write(w io.Writer, env *pb.Envelope) error {
	size := proto.Size(env)
	if size > MaxFrameSize {
		return ErrFrameTooLarge
	}
	buf := make([]byte, 4, 4+size)
	buf, err := proto.MarshalOptions{}.MarshalAppend(buf, env)
	if err != nil {
		return fmt.Errorf("wire: marshal: %w", err)
	}
	binary.BigEndian.PutUint32(buf[:4], uint32(len(buf)-4))
	_, err = w.Write(buf)
	return err
}

// Read reads one frame. It returns io.EOF only if the stream ended cleanly
// before the first byte of a frame.
func Read(r io.Reader) (*pb.Envelope, error) {
	var hdr [4]byte
	if _, err := io.ReadFull(r, hdr[:]); err != nil {
		return nil, err
	}
	n := binary.BigEndian.Uint32(hdr[:])
	if n > MaxFrameSize {
		return nil, ErrFrameTooLarge
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(r, buf); err != nil {
		if errors.Is(err, io.EOF) {
			err = io.ErrUnexpectedEOF
		}
		return nil, err
	}
	env := &pb.Envelope{}
	if err := proto.Unmarshal(buf, env); err != nil {
		return nil, fmt.Errorf("wire: unmarshal: %w", err)
	}
	return env, nil
}

// RemoteError is an application error carried in an Error frame.
type RemoteError struct {
	Code    pb.ErrorCode
	Message string
}

func (e *RemoteError) Error() string {
	name := strings.TrimPrefix(e.Code.String(), "ERROR_CODE_")
	return fmt.Sprintf("%s: %s", strings.ToLower(name), e.Message)
}

// Errorf builds a RemoteError.
func Errorf(code pb.ErrorCode, format string, args ...any) *RemoteError {
	return &RemoteError{Code: code, Message: fmt.Sprintf(format, args...)}
}

// CodeOf returns the error code of a RemoteError in err's chain, or
// ERROR_CODE_UNSPECIFIED.
func CodeOf(err error) pb.ErrorCode {
	var re *RemoteError
	if errors.As(err, &re) {
		return re.Code
	}
	return pb.ErrorCode_ERROR_CODE_UNSPECIFIED
}

// ErrorEnvelope converts err into an Error frame. Non-RemoteErrors become
// INTERNAL with a generic message so local details do not leak.
func ErrorEnvelope(err error) *pb.Envelope {
	var re *RemoteError
	if !errors.As(err, &re) {
		re = &RemoteError{Code: pb.ErrorCode_ERROR_CODE_INTERNAL, Message: "internal error"}
	}
	return &pb.Envelope{Msg: &pb.Envelope_Error{Error: &pb.Error{Code: re.Code, Message: re.Message}}}
}

// AsError returns a RemoteError if env is an Error frame, else nil.
func AsError(env *pb.Envelope) error {
	if e := env.GetError(); e != nil {
		return &RemoteError{Code: e.GetCode(), Message: e.GetMessage()}
	}
	return nil
}

// Unexpected builds the error for a frame of the wrong type.
func Unexpected(env *pb.Envelope, want string) error {
	if err := AsError(env); err != nil {
		return err
	}
	return fmt.Errorf("wire: unexpected frame %T, want %s", env.GetMsg(), want)
}
