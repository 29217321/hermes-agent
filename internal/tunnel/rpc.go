package tunnel

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"sync"
	"time"

	"github.com/quic-go/quic-go"

	"desktopconnector/internal/chunk"
	"desktopconnector/internal/pb"
	"desktopconnector/internal/wire"
)

const (
	metaTimeout   = 30 * time.Second // ListDirectory / StatFile
	chunkTimeout  = 60 * time.Second // one chunk RPC
	commitTimeout = 10 * time.Minute // hashing a large file on the agent
	chunkRetries  = 2
)

// ErrChecksumMismatch: the body did not match the caller-supplied SHA-256.
var ErrChecksumMismatch = errors.New("checksum mismatch")

// ErrShortBody: the request body ended before the declared size.
var ErrShortBody = errors.New("request body shorter than declared size")

// call sends one request frame, closes the send side and reads one response.
func (ss *Session) call(ctx context.Context, timeout time.Duration, req *pb.Envelope) (*pb.Envelope, error) {
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	st, release, err := ss.openRPC(ctx)
	if err != nil {
		return nil, err
	}
	defer release()
	if err := wire.Write(st, req); err != nil {
		return nil, ss.streamErr(ctx, err)
	}
	st.Close()
	resp, err := wire.Read(st)
	if err != nil {
		return nil, ss.streamErr(ctx, err)
	}
	if err := wire.AsError(resp); err != nil {
		return nil, err
	}
	return resp, nil
}

// streamErr turns transport errors into friendlier ones.
func (ss *Session) streamErr(ctx context.Context, err error) error {
	select {
	case <-ss.closed:
		return ErrSessionClosed
	default:
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return err
}

// ListDirectory lists a directory on the agent.
func (ss *Session) ListDirectory(ctx context.Context, path string, maxEntries uint32) (*pb.ListDirectoryResponse, error) {
	resp, err := ss.call(ctx, metaTimeout, &pb.Envelope{Msg: &pb.Envelope_ListDirectory{
		ListDirectory: &pb.ListDirectoryRequest{Path: path, MaxEntries: maxEntries}}})
	if err != nil {
		return nil, err
	}
	r := resp.GetListDirectoryResult()
	if r == nil {
		return nil, wire.Unexpected(resp, "ListDirectoryResponse")
	}
	return r, nil
}

// StatFile returns metadata of a file or directory.
func (ss *Session) StatFile(ctx context.Context, path string) (*pb.FileInfo, error) {
	resp, err := ss.call(ctx, metaTimeout, &pb.Envelope{Msg: &pb.Envelope_StatFile{StatFile: &pb.StatFileRequest{Path: path}}})
	if err != nil {
		return nil, err
	}
	r := resp.GetStatFileResult()
	if r == nil || r.GetInfo() == nil {
		return nil, wire.Unexpected(resp, "StatFileResponse")
	}
	return r.GetInfo(), nil
}

// pullOnce fetches [off, off+n) into buf over one stream.
func (ss *Session) pullOnce(ctx context.Context, path string, off, n uint64, expect *pb.FileInfo, buf *bytes.Buffer) error {
	ctx, cancel := context.WithTimeout(ctx, chunkTimeout)
	defer cancel()
	st, release, err := ss.openRPC(ctx)
	if err != nil {
		return err
	}
	defer release()
	req := &pb.PullFileRequest{Path: path, Offset: off, Length: n}
	if expect != nil {
		req.ExpectSize, req.ExpectMtimeUnixNano = expect.GetSize(), expect.GetMtimeUnixNano()
	}
	if err := wire.Write(st, &pb.Envelope{Msg: &pb.Envelope_PullFile{PullFile: req}}); err != nil {
		return ss.streamErr(ctx, err)
	}
	st.Close()
	var got uint64
	for {
		env, err := wire.Read(st)
		if err != nil {
			return ss.streamErr(ctx, err)
		}
		switch m := env.GetMsg().(type) {
		case *pb.Envelope_Data:
			if m.Data.GetOffset() != off+got {
				return fmt.Errorf("pull: out-of-order data at %d, want %d", m.Data.GetOffset(), off+got)
			}
			got += uint64(len(m.Data.GetData()))
			if got > n {
				return fmt.Errorf("pull: agent sent more than requested")
			}
			buf.Write(m.Data.GetData())
		case *pb.Envelope_PullFileEnd:
			if m.PullFileEnd.GetBytes() != got {
				return fmt.Errorf("pull: end reports %d bytes, received %d", m.PullFileEnd.GetBytes(), got)
			}
			if got != n {
				return wire.Errorf(pb.ErrorCode_ERROR_CODE_FILE_CHANGED, "file ended at %d, expected %d bytes", off+got, off+n)
			}
			return nil
		default:
			return wire.Unexpected(env, "DataChunk or PullFileEnd")
		}
	}
}

func retryable(err error) bool {
	var re *wire.RemoteError
	if errors.As(err, &re) || errors.Is(err, ErrSessionClosed) || errors.Is(err, context.Canceled) {
		return false
	}
	var se *quic.StreamError
	var ae *quic.ApplicationError
	if errors.As(err, &ae) {
		return false // connection closed
	}
	return errors.As(err, &se) || errors.Is(err, context.DeadlineExceeded) || errors.Is(err, io.ErrUnexpectedEOF)
}

func (ss *Session) pullChunk(ctx context.Context, path string, off, n uint64, expect *pb.FileInfo, buf *bytes.Buffer) error {
	var err error
	for attempt := 0; attempt <= chunkRetries; attempt++ {
		buf.Reset()
		start := time.Now()
		if err = ss.pullOnce(ctx, path, off, n, expect, buf); err == nil {
			ss.pullCtl.Observe(int(n), time.Since(start))
			return nil
		}
		if ctx.Err() != nil || !retryable(err) {
			return err
		}
		ss.srv.log.Warn("pull chunk retry", "client", ss.ClientID, "offset", off, "len", n, "attempt", attempt+1, "err", err)
	}
	return err
}

// Pull streams [off, off+length) of a file to w. Ranges below 1 MiB go in a
// single request; larger ranges are split into adaptive chunks fetched over
// up to Parallel concurrent streams and written to w in order. expect, if
// non-nil, makes the agent fail with FILE_CHANGED when the file changed.
func (ss *Session) Pull(ctx context.Context, path string, off, length uint64, expect *pb.FileInfo, w io.Writer) error {
	if length == 0 {
		return nil
	}
	if length < chunk.SmallFile {
		var buf bytes.Buffer
		buf.Grow(int(length))
		if err := ss.pullChunk(ctx, path, off, length, expect, &buf); err != nil {
			return err
		}
		_, err := w.Write(buf.Bytes())
		return err
	}
	type job struct {
		off, n uint64
		buf    bytes.Buffer
		done   chan struct{}
		err    error
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	end, next := off+length, off
	var queue []*job
	for len(queue) > 0 || next < end {
		for len(queue) < ss.srv.cfg.Parallel && next < end {
			n := min(uint64(ss.pullCtl.Size()), end-next)
			j := &job{off: next, n: n, done: make(chan struct{})}
			next += n
			queue = append(queue, j)
			go func() {
				defer close(j.done)
				j.buf.Grow(int(j.n))
				j.err = ss.pullChunk(ctx, path, j.off, j.n, expect, &j.buf)
			}()
		}
		j := queue[0]
		select {
		case <-j.done:
		case <-ctx.Done():
			return ctx.Err()
		}
		if j.err != nil {
			return j.err
		}
		if _, err := w.Write(j.buf.Bytes()); err != nil {
			return err
		}
		queue = queue[1:]
	}
	return nil
}

// Push writes size bytes read from body to path on the agent. wantSHA (32
// bytes or nil) is the caller's checksum; it is verified before the agent
// commits the file. Small files (< 1 MiB) go in one stream; larger files are
// sent as adaptive chunks over up to Parallel concurrent streams.
func (ss *Session) Push(ctx context.Context, path string, size uint64, overwrite bool, wantSHA []byte, body io.Reader) (*pb.PushFileResult, error) {
	if size < chunk.SmallFile {
		data := make([]byte, size)
		if _, err := io.ReadFull(body, data); err != nil {
			return nil, fmt.Errorf("%w: %v", ErrShortBody, err)
		}
		sum := sha256.Sum256(data)
		if wantSHA != nil && !bytes.Equal(sum[:], wantSHA) {
			return nil, ErrChecksumMismatch
		}
		start := time.Now()
		res, err := ss.pushSingle(ctx, path, data, sum[:], overwrite)
		if err == nil && size > 0 {
			ss.pushCtl.Observe(len(data), time.Since(start))
		}
		return res, err
	}
	return ss.pushChunked(ctx, path, size, overwrite, wantSHA, body)
}

func (ss *Session) pushSingle(ctx context.Context, path string, data, sum []byte, overwrite bool) (*pb.PushFileResult, error) {
	ctx, cancel := context.WithTimeout(ctx, chunkTimeout)
	defer cancel()
	st, release, err := ss.openRPC(ctx)
	if err != nil {
		return nil, err
	}
	defer release()
	frames := []*pb.Envelope{{Msg: &pb.Envelope_PushFile{PushFile: &pb.PushFileBegin{
		Path: path, TotalSize: uint64(len(data)), Sha256: sum, Overwrite: overwrite, Single: true}}}}
	for off := 0; off < len(data); off += wire.MaxDataPerFrame {
		end := min(off+wire.MaxDataPerFrame, len(data))
		frames = append(frames, &pb.Envelope{Msg: &pb.Envelope_Data{Data: &pb.DataChunk{Offset: uint64(off), Data: data[off:end]}}})
	}
	frames = append(frames, &pb.Envelope{Msg: &pb.Envelope_PushFileCommit{PushFileCommit: &pb.PushFileCommit{Sha256: sum}}})
	var werr error
	for _, f := range frames {
		if werr = wire.Write(st, f); werr != nil {
			break
		}
	}
	st.Close()
	// Read the result even after a write error: the agent may have rejected
	// the request early (Error frame, then STOP_SENDING).
	resp, err := wire.Read(st)
	if err != nil {
		if werr != nil {
			err = werr
		}
		return nil, ss.streamErr(ctx, err)
	}
	if err := wire.AsError(resp); err != nil {
		return nil, err
	}
	if r := resp.GetPushFileResult(); r != nil {
		return r, nil
	}
	return nil, wire.Unexpected(resp, "PushFileResult")
}

func (ss *Session) pushChunkOnce(ctx context.Context, id string, off uint64, data []byte) error {
	ctx, cancel := context.WithTimeout(ctx, chunkTimeout)
	defer cancel()
	resp, err := ss.callNoTimeout(ctx, &pb.Envelope{Msg: &pb.Envelope_PushChunk{PushChunk: &pb.PushChunk{TransferId: id, Offset: off, Data: data}}})
	if err != nil {
		return err
	}
	ack := resp.GetChunkAck()
	if ack == nil {
		return wire.Unexpected(resp, "ChunkAck")
	}
	if ack.GetOffset() != off || int(ack.GetLength()) != len(data) {
		return fmt.Errorf("push: ack for %d+%d, sent %d+%d", ack.GetOffset(), ack.GetLength(), off, len(data))
	}
	return nil
}

func (ss *Session) callNoTimeout(ctx context.Context, req *pb.Envelope) (*pb.Envelope, error) {
	st, release, err := ss.openRPC(ctx)
	if err != nil {
		return nil, err
	}
	defer release()
	if err := wire.Write(st, req); err != nil {
		return nil, ss.streamErr(ctx, err)
	}
	st.Close()
	resp, err := wire.Read(st)
	if err != nil {
		return nil, ss.streamErr(ctx, err)
	}
	if err := wire.AsError(resp); err != nil {
		return nil, err
	}
	return resp, nil
}

func (ss *Session) pushChunked(ctx context.Context, path string, size uint64, overwrite bool, wantSHA []byte, body io.Reader) (*pb.PushFileResult, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	// Transfer stream: lives for the whole transfer. Resetting it aborts.
	xs, release, err := ss.openRPC(ctx)
	if err != nil {
		return nil, err
	}
	defer release()
	abort := func() { xs.CancelWrite(wire.StreamAborted) }
	if err := wire.Write(xs, &pb.Envelope{Msg: &pb.Envelope_PushFile{PushFile: &pb.PushFileBegin{
		Path: path, TotalSize: size, Sha256: wantSHA, Overwrite: overwrite, Single: false}}}); err != nil {
		return nil, ss.streamErr(ctx, err)
	}
	xs.SetReadDeadline(time.Now().Add(chunkTimeout))
	env, err := wire.Read(xs)
	if err != nil {
		return nil, ss.streamErr(ctx, err)
	}
	acc := env.GetPushFileAccepted()
	if acc == nil {
		return nil, wire.Unexpected(env, "PushFileAccepted")
	}
	xs.SetReadDeadline(time.Time{})
	id := acc.GetTransferId()

	var (
		h        = sha256.New()
		wg       sync.WaitGroup
		sem      = make(chan struct{}, ss.srv.cfg.Parallel)
		errOnce  sync.Once
		firstErr error
	)
	fail := func(err error) {
		errOnce.Do(func() { firstErr = err; cancel() })
	}
	var off uint64
loop:
	for off < size {
		n := min(uint64(ss.pushCtl.Size()), size-off)
		buf := make([]byte, n)
		if _, err := io.ReadFull(body, buf); err != nil {
			fail(fmt.Errorf("%w: %v", ErrShortBody, err))
			break
		}
		h.Write(buf)
		select {
		case sem <- struct{}{}:
		case <-ctx.Done():
			break loop
		}
		wg.Add(1)
		go func(off uint64, buf []byte) {
			defer wg.Done()
			defer func() { <-sem }()
			var err error
			for attempt := 0; attempt <= chunkRetries; attempt++ {
				start := time.Now()
				if err = ss.pushChunkOnce(ctx, id, off, buf); err == nil {
					ss.pushCtl.Observe(len(buf), time.Since(start))
					return
				}
				if ctx.Err() != nil || !retryable(err) {
					break
				}
				ss.srv.log.Warn("push chunk retry", "client", ss.ClientID, "offset", off, "len", len(buf), "attempt", attempt+1, "err", err)
			}
			fail(err)
		}(off, buf)
		off += n
	}
	wg.Wait()
	if firstErr == nil && ctx.Err() != nil {
		firstErr = ctx.Err()
	}
	if firstErr != nil {
		abort()
		return nil, firstErr
	}
	sum := h.Sum(nil)
	if wantSHA != nil && !bytes.Equal(sum, wantSHA) {
		abort()
		return nil, ErrChecksumMismatch
	}
	if err := wire.Write(xs, &pb.Envelope{Msg: &pb.Envelope_PushFileCommit{PushFileCommit: &pb.PushFileCommit{Sha256: sum}}}); err != nil {
		return nil, ss.streamErr(ctx, err)
	}
	xs.Close()
	xs.SetReadDeadline(time.Now().Add(commitTimeout))
	env, err = wire.Read(xs)
	if err != nil {
		return nil, ss.streamErr(ctx, err)
	}
	if err := wire.AsError(env); err != nil {
		return nil, err
	}
	res := env.GetPushFileResult()
	if res == nil {
		return nil, wire.Unexpected(env, "PushFileResult")
	}
	return res, nil
}
