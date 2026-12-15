// Package agent is a reference implementation of the DCP agent (client) in
// Go. The production agent is the Windows AgentConnector (C#); this one runs
// on Linux for integration tests and as a protocol reference. File access
// goes through os.Root, so symlinks cannot escape a root.
package agent

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/quic-go/quic-go"

	"desktopconnector/internal/pathsec"
	"desktopconnector/internal/pb"
	"desktopconnector/internal/wire"
)

// Root is a local directory shared with the server.
type Root struct {
	Path     string
	Writable bool
}

// Config configures an agent.
type Config struct {
	ServerAddr string
	TLS        *tls.Config            // client certificate, RootCAs, ServerName
	Token      func() (string, error) // optional DCP token
	// Platform returns the signed-in platform user (nil = not signed in).
	Platform   func() *pb.PlatformAuth
	Roots      []Root
	Version    string
	MaxEntries int
	Logger     *slog.Logger
}

type localRoot struct {
	canon    string
	root     *os.Root
	writable bool
}

type transfer struct {
	id        string
	lr        *localRoot
	tempRel   string
	rel       string
	f         *os.File
	size      uint64
	received  atomic.Uint64
	beginSHA  []byte
	overwrite bool
}

// Agent is one agent instance.
type Agent struct {
	cfg   Config
	log   *slog.Logger
	roots []*localRoot

	mu        sync.Mutex
	transfers map[string]*transfer

	conn     *quic.Conn
	ctrl     *quic.Stream
	ctrlMu   sync.Mutex
	replies  chan *pb.Envelope
	ack      *pb.HelloAck
	rpcCount atomic.Uint64
}

// New opens the roots.
func New(cfg Config) (*Agent, error) {
	if cfg.Logger == nil {
		cfg.Logger = slog.Default()
	}
	if cfg.MaxEntries <= 0 {
		cfg.MaxEntries = 5000
	}
	a := &Agent{cfg: cfg, log: cfg.Logger, transfers: map[string]*transfer{}, replies: make(chan *pb.Envelope, 4)}
	for _, r := range cfg.Roots {
		abs, err := filepath.Abs(r.Path)
		if err != nil {
			return nil, err
		}
		if real, err := filepath.EvalSymlinks(abs); err == nil {
			abs = real
		}
		canon, _, err := pathsec.Normalize(filepath.ToSlash(abs))
		if err != nil {
			return nil, fmt.Errorf("root %s: %w", r.Path, err)
		}
		root, err := os.OpenRoot(abs)
		if err != nil {
			return nil, err
		}
		a.roots = append(a.roots, &localRoot{canon: canon, root: root, writable: r.Writable})
	}
	if len(a.roots) == 0 {
		return nil, errors.New("agent: at least one root is required")
	}
	return a, nil
}

// HelloAck returns the server's answer to Hello (after Connect).
func (a *Agent) HelloAck() *pb.HelloAck { return a.ack }

// RPCCount is the number of RPC streams served.
func (a *Agent) RPCCount() uint64 { return a.rpcCount.Load() }

// Connect dials the server and performs the Hello exchange.
func (a *Agent) Connect(ctx context.Context) error {
	tc := a.cfg.TLS.Clone()
	tc.MinVersion = tls.VersionTLS13
	tc.NextProtos = []string{wire.ALPN}
	conn, err := quic.DialAddr(ctx, a.cfg.ServerAddr, tc, &quic.Config{
		HandshakeIdleTimeout:  10 * time.Second,
		MaxIdleTimeout:        60 * time.Second,
		KeepAlivePeriod:       15 * time.Second,
		MaxIncomingStreams:    256,
		MaxIncomingUniStreams: -1,
	})
	if err != nil {
		return err
	}
	ctrl, err := conn.OpenStreamSync(ctx)
	if err != nil {
		conn.CloseWithError(wire.CloseProtocolError, "")
		return err
	}
	var token string
	if a.cfg.Token != nil {
		if token, err = a.cfg.Token(); err != nil {
			conn.CloseWithError(wire.CloseNoError, "")
			return err
		}
	}
	host, _ := os.Hostname()
	hello := &pb.Hello{ProtocolVersion: wire.ProtocolVersion, AgentVersion: a.cfg.Version, Hostname: host,
		Os: runtime.GOOS + "/" + runtime.GOARCH, Token: token}
	if a.cfg.Platform != nil {
		hello.Platform = a.cfg.Platform()
	}
	for _, r := range a.roots {
		hello.Roots = append(hello.Roots, &pb.Root{Path: r.canon, Writable: r.writable})
	}
	if err := wire.Write(ctrl, &pb.Envelope{Msg: &pb.Envelope_Hello{Hello: hello}}); err != nil {
		conn.CloseWithError(wire.CloseProtocolError, "")
		return err
	}
	ctrl.SetReadDeadline(time.Now().Add(15 * time.Second))
	env, err := wire.Read(ctrl)
	if err != nil {
		conn.CloseWithError(wire.CloseProtocolError, "")
		return fmt.Errorf("hello: %w", err)
	}
	ack := env.GetHelloAck()
	if ack == nil {
		conn.CloseWithError(wire.CloseProtocolError, "")
		return fmt.Errorf("hello: %w", wire.Unexpected(env, "HelloAck"))
	}
	ctrl.SetReadDeadline(time.Time{})
	a.conn, a.ctrl, a.ack = conn, ctrl, ack
	a.log.Info("connected", "client_id", ack.GetClientId(), "session", ack.GetSessionId(), "roots", len(ack.GetRoots()),
		"rejected_roots", ack.GetRejectedRoots())
	return nil
}

// Serve handles server RPCs until the connection closes.
func (a *Agent) Serve(ctx context.Context) error {
	go a.readControl()
	stop := context.AfterFunc(ctx, func() { a.conn.CloseWithError(wire.CloseNoError, "agent stopping") })
	defer stop()
	for {
		st, err := a.conn.AcceptStream(ctx)
		if err != nil {
			a.abortAllTransfers()
			return context.Cause(a.conn.Context())
		}
		go a.serveStream(st)
	}
}

// Close closes the connection.
func (a *Agent) Close() {
	if a.conn != nil {
		a.conn.CloseWithError(wire.CloseNoError, "agent closing")
	}
}

func (a *Agent) readControl() {
	for {
		env, err := wire.Read(a.ctrl)
		if err != nil {
			return
		}
		switch m := env.GetMsg().(type) {
		case *pb.Envelope_Goodbye:
			a.log.Info("server goodbye", "reason", m.Goodbye.GetReason())
		case *pb.Envelope_Pong:
		default:
			select {
			case a.replies <- env:
			default:
			}
		}
	}
}

// SignIn sends a platform sign-in (or refreshed token) on the control stream
// and returns the server's binding. SignOut (p == nil) reverts to tmp_user.
func (a *Agent) SignIn(ctx context.Context, p *pb.PlatformAuth) (*pb.UserBinding, error) {
	env := &pb.Envelope{Msg: &pb.Envelope_UserLogout{UserLogout: &pb.UserLogout{}}}
	if p != nil {
		env = &pb.Envelope{Msg: &pb.Envelope_UserAuth{UserAuth: &pb.UserAuth{Platform: p}}}
	}
	a.ctrlMu.Lock()
	err := wire.Write(a.ctrl, env)
	a.ctrlMu.Unlock()
	if err != nil {
		return nil, err
	}
	select {
	case reply := <-a.replies:
		if b := reply.GetUserBinding(); b != nil {
			return b, nil
		}
		return nil, wire.Unexpected(reply, "UserBinding")
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// RequestInfo asks the server for its current ServerInfo.
func (a *Agent) RequestInfo(ctx context.Context) (*pb.ServerInfo, error) {
	a.ctrlMu.Lock()
	err := wire.Write(a.ctrl, &pb.Envelope{Msg: &pb.Envelope_InfoRequest{InfoRequest: &pb.InfoRequest{}}})
	a.ctrlMu.Unlock()
	if err != nil {
		return nil, err
	}
	select {
	case env := <-a.replies:
		if i := env.GetServerInfo(); i != nil {
			return i, nil
		}
		return nil, wire.Unexpected(env, "ServerInfo")
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// SpeedResult aggregates one speed test over several streams.
type SpeedResult struct {
	Streams int
	Bytes   uint64        // counted by the agent (download) or the server (upload)
	Elapsed time.Duration // wall time of the whole test (download) / longest stream (upload, server-measured)
	Errors  []error
}

// Mbps is the throughput in megabits per second.
func (r SpeedResult) Mbps() float64 {
	if r.Elapsed <= 0 {
		return 0
	}
	return float64(r.Bytes) * 8 / 1e6 / r.Elapsed.Seconds()
}

// SpeedTest runs a download or upload test over parallel agent-opened streams.
func (a *Agent) SpeedTest(ctx context.Context, dir pb.SpeedTestDirection, streams int, dur time.Duration) SpeedResult {
	type one struct {
		bytes   uint64
		elapsed time.Duration
		err     error
	}
	res := make([]one, streams)
	var wg sync.WaitGroup
	start := time.Now()
	for i := range res {
		wg.Add(1)
		go func(o *one) {
			defer wg.Done()
			o.bytes, o.elapsed, o.err = a.speedStream(ctx, dir, dur)
		}(&res[i])
	}
	wg.Wait()
	wall := time.Since(start)
	out := SpeedResult{Streams: streams}
	for _, o := range res {
		if o.err != nil {
			out.Errors = append(out.Errors, o.err)
			continue
		}
		out.Bytes += o.bytes
		if dir == pb.SpeedTestDirection_SPEED_TEST_DIRECTION_UPLOAD {
			out.Elapsed = max(out.Elapsed, o.elapsed)
		}
	}
	if dir == pb.SpeedTestDirection_SPEED_TEST_DIRECTION_DOWNLOAD {
		out.Elapsed = wall
	}
	return out
}

// speedStream returns bytes and elapsed: agent-counted for download,
// server-reported for upload.
func (a *Agent) speedStream(ctx context.Context, dir pb.SpeedTestDirection, dur time.Duration) (uint64, time.Duration, error) {
	st, err := a.conn.OpenStreamSync(ctx)
	if err != nil {
		return 0, 0, err
	}
	defer st.CancelRead(wire.StreamCancelled)
	if err := wire.Write(st, &pb.Envelope{Msg: &pb.Envelope_SpeedTest{SpeedTest: &pb.SpeedTestRequest{
		Direction: dir, DurationMs: uint32(dur.Milliseconds())}}}); err != nil {
		return 0, 0, err
	}
	if dir == pb.SpeedTestDirection_SPEED_TEST_DIRECTION_UPLOAD {
		payload := make([]byte, wire.MaxDataPerFrame)
		rand.Read(payload)
		start := time.Now()
		for off := uint64(0); time.Since(start) < dur; off += uint64(len(payload)) {
			if err := wire.Write(st, &pb.Envelope{Msg: &pb.Envelope_Data{Data: &pb.DataChunk{Offset: off, Data: payload}}}); err != nil {
				return 0, 0, err
			}
		}
	}
	st.Close()
	var got uint64
	for {
		env, err := wire.Read(st)
		if err != nil {
			return 0, 0, err
		}
		switch m := env.GetMsg().(type) {
		case *pb.Envelope_Data:
			got += uint64(len(m.Data.GetData()))
		case *pb.Envelope_SpeedTestResult:
			if dir == pb.SpeedTestDirection_SPEED_TEST_DIRECTION_UPLOAD {
				return m.SpeedTestResult.GetBytes(), time.Duration(m.SpeedTestResult.GetElapsedNs()), nil
			}
			return got, 0, nil
		default:
			return 0, 0, wire.Unexpected(env, "DataChunk or SpeedTestResult")
		}
	}
}

// Reauth sends a fresh token on the control stream.
func (a *Agent) Reauth(ctx context.Context, token string) (time.Time, error) {
	a.ctrlMu.Lock()
	err := wire.Write(a.ctrl, &pb.Envelope{Msg: &pb.Envelope_Reauth{Reauth: &pb.Reauth{Token: token}}})
	a.ctrlMu.Unlock()
	if err != nil {
		return time.Time{}, err
	}
	select {
	case env := <-a.replies:
		if r := env.GetReauthAck(); r != nil {
			return time.Unix(r.GetTokenExpiresUnix(), 0), nil
		}
		return time.Time{}, wire.Unexpected(env, "ReauthAck")
	case <-ctx.Done():
		return time.Time{}, ctx.Err()
	}
}

func (a *Agent) abortAllTransfers() {
	a.mu.Lock()
	ts := make([]*transfer, 0, len(a.transfers))
	for _, t := range a.transfers {
		ts = append(ts, t)
	}
	a.transfers = map[string]*transfer{}
	a.mu.Unlock()
	for _, t := range ts {
		t.f.Close()
		t.lr.root.Remove(t.tempRel)
	}
}

// ---- path resolution ----------------------------------------------------

func (a *Agent) resolve(p string, write bool) (*localRoot, string, string, error) {
	canon, fl, err := pathsec.Normalize(p)
	if err != nil {
		return nil, "", "", wire.Errorf(pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED, "%v", err)
	}
	var best *localRoot
	for _, r := range a.roots {
		if pathsec.Within(canon, r.canon, fl) && (best == nil || len(r.canon) > len(best.canon)) {
			best = r
		}
	}
	if best == nil {
		return nil, "", "", wire.Errorf(pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED, "path is outside the shared roots")
	}
	if write && !best.writable {
		return nil, "", "", wire.Errorf(pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED, "root is read-only")
	}
	rel := strings.TrimPrefix(strings.TrimPrefix(canon, best.canon), "/")
	if rel == "" {
		rel = "."
	}
	return best, rel, canon, nil
}

func mapErr(err error) error {
	var re *wire.RemoteError
	switch {
	case err == nil:
		return nil
	case errors.As(err, &re):
		return err
	case errors.Is(err, fs.ErrNotExist):
		return wire.Errorf(pb.ErrorCode_ERROR_CODE_NOT_FOUND, "not found")
	case errors.Is(err, fs.ErrPermission):
		return wire.Errorf(pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED, "access denied")
	case strings.Contains(err.Error(), "escapes from parent"):
		return wire.Errorf(pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED, "path escapes the root")
	}
	return wire.Errorf(pb.ErrorCode_ERROR_CODE_IO, "%v", errors.Unwrap(err))
}

func info(canon string, fi fs.FileInfo) *pb.FileInfo {
	return &pb.FileInfo{
		Name:          pathsec.Base(canon),
		Path:          canon,
		IsDir:         fi.IsDir(),
		Size:          uint64(max(fi.Size(), 0)),
		MtimeUnixNano: fi.ModTime().UnixNano(),
		ReadOnly:      fi.Mode().Perm()&0o200 == 0,
		Hidden:        strings.HasPrefix(fi.Name(), "."),
		IsLink:        fi.Mode()&fs.ModeSymlink != 0,
	}
}

func join(dir, name string) string {
	if strings.HasSuffix(dir, "/") {
		return dir + name
	}
	return dir + "/" + name
}

// ---- RPC dispatch -------------------------------------------------------

func (a *Agent) serveStream(st *quic.Stream) {
	a.rpcCount.Add(1)
	env, err := wire.Read(st)
	if err != nil {
		st.CancelRead(wire.StreamRejected)
		st.CancelWrite(wire.StreamRejected)
		return
	}
	var resp *pb.Envelope
	switch m := env.GetMsg().(type) {
	case *pb.Envelope_ListDirectory:
		resp, err = a.list(m.ListDirectory)
	case *pb.Envelope_StatFile:
		resp, err = a.stat(m.StatFile)
	case *pb.Envelope_PullFile:
		err = a.pull(st, m.PullFile)
	case *pb.Envelope_PushFile:
		if m.PushFile.GetSingle() {
			resp, err = a.pushSingle(st, m.PushFile)
		} else {
			resp, err = a.pushTransfer(st, m.PushFile)
		}
	case *pb.Envelope_PushChunk:
		resp, err = a.pushChunk(m.PushChunk)
	default:
		err = wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "unsupported request %T", env.GetMsg())
	}
	if err != nil {
		err = mapErr(err)
		a.log.Debug("rpc error", "err", err)
		wire.Write(st, wire.ErrorEnvelope(err))
		st.CancelRead(wire.StreamRejected)
	} else if resp != nil {
		wire.Write(st, resp)
	}
	st.Close()
}

func (a *Agent) list(req *pb.ListDirectoryRequest) (*pb.Envelope, error) {
	lr, rel, canon, err := a.resolve(req.GetPath(), false)
	if err != nil {
		return nil, err
	}
	f, err := lr.root.Open(rel)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	fi, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !fi.IsDir() {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_NOT_DIRECTORY, "not a directory")
	}
	limit := a.cfg.MaxEntries
	if m := int(req.GetMaxEntries()); m > 0 && m < limit {
		limit = m
	}
	ents, err := f.ReadDir(limit + 1)
	if err != nil && !errors.Is(err, io.EOF) {
		return nil, err
	}
	res := &pb.ListDirectoryResponse{Dir: info(canon, fi)}
	if len(ents) > limit {
		ents, res.Truncated = ents[:limit], true
	}
	sort.Slice(ents, func(i, j int) bool { return ents[i].Name() < ents[j].Name() })
	for _, e := range ents {
		ei, err := e.Info()
		if err != nil {
			continue
		}
		res.Entries = append(res.Entries, info(join(canon, e.Name()), ei))
	}
	return &pb.Envelope{Msg: &pb.Envelope_ListDirectoryResult{ListDirectoryResult: res}}, nil
}

func (a *Agent) stat(req *pb.StatFileRequest) (*pb.Envelope, error) {
	lr, rel, canon, err := a.resolve(req.GetPath(), false)
	if err != nil {
		return nil, err
	}
	fi, err := lr.root.Stat(rel)
	if err != nil {
		return nil, err
	}
	return &pb.Envelope{Msg: &pb.Envelope_StatFileResult{StatFileResult: &pb.StatFileResponse{Info: info(canon, fi)}}}, nil
}

func (a *Agent) pull(st *quic.Stream, req *pb.PullFileRequest) error {
	lr, rel, _, err := a.resolve(req.GetPath(), false)
	if err != nil {
		return err
	}
	f, err := lr.root.Open(rel)
	if err != nil {
		return err
	}
	defer f.Close()
	fi, err := f.Stat()
	if err != nil {
		return err
	}
	if fi.IsDir() {
		return wire.Errorf(pb.ErrorCode_ERROR_CODE_IS_DIRECTORY, "is a directory")
	}
	if req.GetExpectMtimeUnixNano() != 0 &&
		(uint64(fi.Size()) != req.GetExpectSize() || fi.ModTime().UnixNano() != req.GetExpectMtimeUnixNano()) {
		return wire.Errorf(pb.ErrorCode_ERROR_CODE_FILE_CHANGED, "file changed since it was examined")
	}
	off, n := req.GetOffset(), req.GetLength()
	size := uint64(fi.Size())
	if off > size {
		return wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "offset beyond end of file")
	}
	if n == 0 || off+n > size {
		n = size - off
	}
	buf := make([]byte, min(n, wire.MaxDataPerFrame))
	var sent uint64
	eof := false
	for sent < n {
		k := min(uint64(len(buf)), n-sent)
		m, rerr := f.ReadAt(buf[:k], int64(off+sent))
		if m > 0 {
			if err := wire.Write(st, &pb.Envelope{Msg: &pb.Envelope_Data{Data: &pb.DataChunk{Offset: off + sent, Data: buf[:m]}}}); err != nil {
				return err
			}
			sent += uint64(m)
		}
		if errors.Is(rerr, io.EOF) {
			eof = true
			break
		}
		if rerr != nil {
			return rerr
		}
	}
	if off+sent >= size {
		eof = true
	}
	return wire.Write(st, &pb.Envelope{Msg: &pb.Envelope_PullFileEnd{PullFileEnd: &pb.PullFileEnd{Bytes: sent, Eof: eof}}})
}

// ---- push ---------------------------------------------------------------

func randomID() string {
	var b [12]byte
	rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

// preparePush validates the target and creates the temporary file.
func (a *Agent) preparePush(req *pb.PushFileBegin) (*transfer, error) {
	lr, rel, _, err := a.resolve(req.GetPath(), true)
	if err != nil {
		return nil, err
	}
	if rel == "." {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "cannot write to the root directory")
	}
	parent := filepath.ToSlash(filepath.Dir(rel))
	pfi, err := lr.root.Stat(parent)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_NOT_FOUND, "parent directory does not exist")
		}
		return nil, err
	}
	if !pfi.IsDir() {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_NOT_DIRECTORY, "parent is not a directory")
	}
	if fi, err := lr.root.Lstat(rel); err == nil {
		if fi.IsDir() {
			return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_IS_DIRECTORY, "target is a directory")
		}
		if !req.GetOverwrite() {
			return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_ALREADY_EXISTS, "file exists (use overwrite)")
		}
	}
	if len(req.GetSha256()) != 0 && len(req.GetSha256()) != sha256.Size {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "sha256 must be 32 bytes")
	}
	id := randomID()
	tempRel := filepath.ToSlash(filepath.Join(parent, ".~dcp-"+id+".part"))
	f, err := lr.root.OpenFile(tempRel, os.O_RDWR|os.O_CREATE|os.O_EXCL, 0o644)
	if err != nil {
		return nil, err
	}
	return &transfer{id: id, lr: lr, tempRel: tempRel, rel: rel, f: f, size: req.GetTotalSize(),
		beginSHA: req.GetSha256(), overwrite: req.GetOverwrite()}, nil
}

// finish verifies the checksum and moves the temp file into place.
func (a *Agent) finish(t *transfer, sum, commitSHA []byte) (*pb.Envelope, error) {
	if len(commitSHA) != sha256.Size {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "commit needs a 32-byte sha256")
	}
	if string(sum) != string(commitSHA) || (len(t.beginSHA) != 0 && string(sum) != string(t.beginSHA)) {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_CHECKSUM_MISMATCH, "sha256 of received data does not match")
	}
	if err := t.f.Sync(); err != nil {
		return nil, err
	}
	if err := t.f.Close(); err != nil {
		return nil, err
	}
	if !t.overwrite {
		if _, err := t.lr.root.Lstat(t.rel); err == nil {
			return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_ALREADY_EXISTS, "file was created meanwhile")
		}
	}
	if err := t.lr.root.Rename(t.tempRel, t.rel); err != nil {
		return nil, err
	}
	fi, err := t.lr.root.Stat(t.rel)
	if err != nil {
		return nil, err
	}
	canon := join(t.lr.canon, t.rel)
	return &pb.Envelope{Msg: &pb.Envelope_PushFileResult{PushFileResult: &pb.PushFileResult{Info: info(canon, fi), Sha256: sum}}}, nil
}

func (a *Agent) discard(t *transfer) {
	t.f.Close()
	t.lr.root.Remove(t.tempRel)
}

func (a *Agent) pushSingle(st *quic.Stream, req *pb.PushFileBegin) (*pb.Envelope, error) {
	t, err := a.preparePush(req)
	if err != nil {
		return nil, err
	}
	ok := false
	defer func() {
		if !ok {
			a.discard(t)
		}
	}()
	h := sha256.New()
	var written uint64
	for {
		env, err := wire.Read(st)
		if err != nil {
			return nil, err
		}
		switch m := env.GetMsg().(type) {
		case *pb.Envelope_Data:
			d := m.Data
			if d.GetOffset() != written || written+uint64(len(d.GetData())) > t.size {
				return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "bad data offset")
			}
			if _, err := t.f.Write(d.GetData()); err != nil {
				return nil, err
			}
			h.Write(d.GetData())
			written += uint64(len(d.GetData()))
		case *pb.Envelope_PushFileCommit:
			if written != t.size {
				return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "received %d of %d bytes", written, t.size)
			}
			resp, err := a.finish(t, h.Sum(nil), m.PushFileCommit.GetSha256())
			if err != nil {
				return nil, err
			}
			ok = true
			return resp, nil
		default:
			return nil, wire.Unexpected(env, "DataChunk or PushFileCommit")
		}
	}
}

func (a *Agent) pushTransfer(st *quic.Stream, req *pb.PushFileBegin) (*pb.Envelope, error) {
	t, err := a.preparePush(req)
	if err != nil {
		return nil, err
	}
	if err := t.f.Truncate(int64(t.size)); err != nil {
		a.discard(t)
		return nil, err
	}
	a.mu.Lock()
	a.transfers[t.id] = t
	a.mu.Unlock()
	ok := false
	defer func() {
		a.mu.Lock()
		delete(a.transfers, t.id)
		a.mu.Unlock()
		if !ok {
			a.discard(t)
		}
	}()
	if err := wire.Write(st, &pb.Envelope{Msg: &pb.Envelope_PushFileAccepted{PushFileAccepted: &pb.PushFileAccepted{TransferId: t.id}}}); err != nil {
		return nil, err
	}
	env, err := wire.Read(st) // blocks until commit, or reset = abort
	if err != nil {
		return nil, err
	}
	commit := env.GetPushFileCommit()
	if commit == nil {
		return nil, wire.Unexpected(env, "PushFileCommit")
	}
	if got := t.received.Load(); got != t.size {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "received %d of %d bytes", got, t.size)
	}
	sum, err := hashFile(t.f, sha256.New())
	if err != nil {
		return nil, err
	}
	resp, err := a.finish(t, sum, commit.GetSha256())
	if err != nil {
		return nil, err
	}
	ok = true
	return resp, nil
}

func hashFile(f *os.File, h hash.Hash) ([]byte, error) {
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	if _, err := io.Copy(h, f); err != nil {
		return nil, err
	}
	return h.Sum(nil), nil
}

func (a *Agent) pushChunk(req *pb.PushChunk) (*pb.Envelope, error) {
	a.mu.Lock()
	t := a.transfers[req.GetTransferId()]
	a.mu.Unlock()
	if t == nil {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_NOT_FOUND, "unknown transfer")
	}
	data := req.GetData()
	if req.GetOffset()+uint64(len(data)) > t.size {
		return nil, wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "chunk beyond declared size")
	}
	if _, err := t.f.WriteAt(data, int64(req.GetOffset())); err != nil {
		return nil, err
	}
	t.received.Add(uint64(len(data)))
	return &pb.Envelope{Msg: &pb.Envelope_ChunkAck{ChunkAck: &pb.ChunkAck{Offset: req.GetOffset(), Length: uint32(len(data))}}}, nil
}
