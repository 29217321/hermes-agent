// Package tunnel is the server side of the QUIC tunnel: it accepts agent
// connections (mTLS device certificate + JWT), keeps one session per device
// and issues file RPCs to agents over server-opened QUIC streams.
package tunnel

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"os"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/quic-go/quic-go"

	"desktopconnector/internal/auth"
	"desktopconnector/internal/datastore"
	"desktopconnector/internal/pathsec"
	"desktopconnector/internal/pb"
	"desktopconnector/internal/pki"
	"desktopconnector/internal/platform"
	"desktopconnector/internal/version"
	"desktopconnector/internal/wire"
)

// Config configures the tunnel server.
type Config struct {
	ListenAddr string
	// TLS must carry the server certificate and ClientCAs; the server sets
	// MinVersion, ClientAuth and NextProtos itself.
	TLS *tls.Config
	// Verifier checks the optional DCP JWT. nil = DCP tokens are not used;
	// clients are identified by device certificate plus platform sign-in.
	Verifier *auth.Verifier
	// Platform verifies AgentService sign-ins (required).
	Platform *platform.Verifier
	// Store keeps per-user client data (required).
	Store *datastore.Store
	// MaxClients caps concurrent client sessions (0 = unlimited).
	MaxClients int
	// Parallel is the number of concurrent chunk streams per transfer.
	Parallel int
	// MaxStreamsPerSession caps concurrent server-opened streams per agent.
	MaxStreamsPerSession int
	// RevokedFile, if set, lists revoked device ids or certificate serial
	// numbers (hex), one per line; it is re-read when it changes.
	RevokedFile string
	// SpeedTestMaxDuration caps one speed-test stream; 0 disables speed tests.
	SpeedTestMaxDuration time.Duration
	// SpeedTestStreams caps concurrent speed-test streams per session.
	SpeedTestStreams int
	Logger           *slog.Logger
}

// speedTestGlobalStreams caps concurrent speed-test streams over all sessions.
const speedTestGlobalStreams = 64

// Server is the tunnel server.
type Server struct {
	cfg      Config
	log      *slog.Logger
	ln       *quic.Listener
	revoked  *revocationList
	started  time.Time
	speedSem chan struct{}

	mu       sync.Mutex
	sessions map[string]*Session
}

// NewServer validates cfg and returns a server.
func NewServer(cfg Config) (*Server, error) {
	if cfg.TLS == nil || cfg.Platform == nil || cfg.Store == nil {
		return nil, errors.New("tunnel: TLS, Platform and Store are required")
	}
	if cfg.Parallel <= 0 {
		cfg.Parallel = 4
	}
	if cfg.MaxStreamsPerSession <= 0 {
		cfg.MaxStreamsPerSession = 64
	}
	if cfg.Logger == nil {
		cfg.Logger = slog.Default()
	}
	if cfg.SpeedTestStreams <= 0 {
		cfg.SpeedTestStreams = 8
	}
	s := &Server{cfg: cfg, log: cfg.Logger, sessions: map[string]*Session{}, started: time.Now(),
		speedSem: make(chan struct{}, speedTestGlobalStreams)}
	if cfg.RevokedFile != "" {
		s.revoked = &revocationList{path: cfg.RevokedFile}
		if err := s.revoked.reload(); err != nil {
			return nil, err
		}
	}
	return s, nil
}

func (s *Server) tlsConfig() *tls.Config {
	t := s.cfg.TLS.Clone()
	t.MinVersion = tls.VersionTLS13
	t.ClientAuth = tls.RequireAndVerifyClientCert
	t.NextProtos = []string{wire.ALPN}
	t.VerifyConnection = func(cs tls.ConnectionState) error {
		if len(cs.PeerCertificates) == 0 {
			return errors.New("no client certificate")
		}
		leaf := cs.PeerCertificates[0]
		if !pki.ValidDeviceID(leaf.Subject.CommonName) {
			return fmt.Errorf("invalid device id %q in client certificate", leaf.Subject.CommonName)
		}
		if s.revoked != nil && s.revoked.isRevoked(leaf) {
			return fmt.Errorf("device %q certificate is revoked", leaf.Subject.CommonName)
		}
		return nil
	}
	return t
}

func (s *Server) quicConfig() *quic.Config {
	return &quic.Config{
		HandshakeIdleTimeout: 10 * time.Second,
		MaxIdleTimeout:       60 * time.Second,
		KeepAlivePeriod:      15 * time.Second,
		// Agents open the control stream plus, during a connectivity test,
		// up to SpeedTestStreams speed-test streams.
		MaxIncomingStreams:    int64(2 + s.cfg.SpeedTestStreams),
		MaxIncomingUniStreams: -1,
	}
}

// Info describes this server (sent in HelloAck and on InfoRequest).
func (s *Server) Info() *pb.ServerInfo {
	return &pb.ServerInfo{
		Version:             version.Version,
		Commit:              version.Commit,
		BuildTime:           version.BuildTime,
		GoVersion:           runtime.Version(),
		QuicVersion:         version.QuicVersion(),
		OsArch:              version.OSArch(),
		ProtocolVersion:     wire.ProtocolVersion,
		StartedUnix:         s.started.Unix(),
		ServerTimeUnixNano:  time.Now().UnixNano(),
		SpeedTestMaxMs:      uint32(s.cfg.SpeedTestMaxDuration.Milliseconds()),
		SpeedTestMaxStreams: uint32(s.cfg.SpeedTestStreams),
	}
}

// Started is the server start time.
func (s *Server) Started() time.Time { return s.started }

// Listen binds the UDP socket. Serve must be called afterwards.
func (s *Server) Listen() error {
	ln, err := quic.ListenAddr(s.cfg.ListenAddr, s.tlsConfig(), s.quicConfig())
	if err != nil {
		return err
	}
	s.ln = ln
	return nil
}

// Addr is the bound UDP address (after Listen).
func (s *Server) Addr() net.Addr { return s.ln.Addr() }

// Serve accepts connections until ctx is done.
func (s *Server) Serve(ctx context.Context) error {
	if s.ln == nil {
		if err := s.Listen(); err != nil {
			return err
		}
	}
	s.log.Info("tunnel listening", "addr", s.ln.Addr().String(), "alpn", wire.ALPN)
	go func() {
		<-ctx.Done()
		s.shutdown()
	}()
	for {
		conn, err := s.ln.Accept(ctx)
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		go s.handleConn(ctx, conn)
	}
}

func (s *Server) shutdown() {
	s.mu.Lock()
	sessions := make([]*Session, 0, len(s.sessions))
	for _, ss := range s.sessions {
		sessions = append(sessions, ss)
	}
	s.mu.Unlock()
	for _, ss := range sessions {
		ss.close(wire.CloseShutdown, "server shutting down")
	}
	s.ln.Close()
}

// Get returns the live session of a client (device) id.
func (s *Server) Get(clientID string) (*Session, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	ss, ok := s.sessions[clientID]
	if ok && ss.expired() {
		return nil, false
	}
	return ss, ok
}

// Sessions returns a snapshot of all live sessions, sorted by client id.
func (s *Server) Sessions() []*Session {
	s.mu.Lock()
	out := make([]*Session, 0, len(s.sessions))
	for _, ss := range s.sessions {
		out = append(out, ss)
	}
	s.mu.Unlock()
	sort.Slice(out, func(i, j int) bool { return out[i].ClientID < out[j].ClientID })
	return out
}

func (s *Server) register(ss *Session) {
	s.mu.Lock()
	old := s.sessions[ss.ClientID]
	s.sessions[ss.ClientID] = ss
	s.mu.Unlock()
	if old != nil {
		s.log.Info("session replaced", "client", ss.ClientID, "old_session", old.ID, "new_session", ss.ID)
		old.close(wire.CloseReplaced, "replaced by a new connection from the same device")
	}
}

func (s *Server) unregister(ss *Session) {
	s.mu.Lock()
	if s.sessions[ss.ClientID] == ss {
		delete(s.sessions, ss.ClientID)
	}
	s.mu.Unlock()
}

func newID() string {
	var b [12]byte
	rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func (s *Server) handleConn(ctx context.Context, conn *quic.Conn) {
	remote := conn.RemoteAddr().String()
	leaf := conn.ConnectionState().TLS.PeerCertificates[0]
	deviceID := leaf.Subject.CommonName
	log := s.log.With("client", deviceID, "remote", remote)

	hctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	ctrl, err := conn.AcceptStream(hctx)
	cancel()
	if err != nil {
		log.Warn("no control stream", "err", err)
		conn.CloseWithError(wire.CloseProtocolError, "no control stream")
		return
	}
	ctrl.SetReadDeadline(time.Now().Add(10 * time.Second))
	env, err := wire.Read(ctrl)
	if err != nil || env.GetHello() == nil {
		log.Warn("bad hello", "err", err)
		conn.CloseWithError(wire.CloseProtocolError, "expected Hello")
		return
	}
	hello := env.GetHello()
	reject := func(code uint64, ec pb.ErrorCode, msg string) {
		wire.Write(ctrl, wire.ErrorEnvelope(wire.Errorf(ec, "%s", msg)))
		ctrl.Close()
		time.Sleep(100 * time.Millisecond) // let the Error frame go out
		conn.CloseWithError(quic.ApplicationErrorCode(code), msg)
	}
	if hello.GetProtocolVersion() != wire.ProtocolVersion {
		log.Warn("unsupported protocol version", "version", hello.GetProtocolVersion())
		reject(wire.CloseUnsupportedVersion, pb.ErrorCode_ERROR_CODE_UNSUPPORTED_VERSION,
			fmt.Sprintf("protocol version %d not supported, server speaks %d", hello.GetProtocolVersion(), wire.ProtocolVersion))
		return
	}
	// The DCP token is only required when the server has a signing key.
	claims := &auth.Claims{}
	if s.cfg.Verifier != nil {
		c, err := s.cfg.Verifier.Verify(hello.GetToken())
		if err == nil && c.Device != deviceID {
			err = fmt.Errorf("token is bound to device %q, certificate is %q", c.Device, deviceID)
		}
		if err != nil {
			log.Warn("authorization failed", "err", err)
			reject(wire.CloseUnauthenticated, pb.ErrorCode_ERROR_CODE_UNAUTHENTICATED, "authorization failed: "+err.Error())
			return
		}
		claims = c
	}
	if !s.hasRoomFor(deviceID) {
		log.Warn("too many clients", "max", s.cfg.MaxClients)
		reject(wire.CloseShutdown, pb.ErrorCode_ERROR_CODE_RESOURCE_EXHAUSTED, "server is at its client limit, try again later")
		return
	}
	paths := make([]string, 0, len(hello.GetRoots()))
	writable := make([]bool, 0, len(hello.GetRoots()))
	for _, r := range hello.GetRoots() {
		paths = append(paths, r.GetPath())
		writable = append(writable, r.GetWritable())
	}
	roots, rejected := pathsec.NewRootSet(paths, writable)
	if len(roots) == 0 {
		log.Warn("no valid roots", "rejected", rejected)
		reject(wire.CloseProtocolError, pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "no valid root directories: "+strings.Join(rejected, "; "))
		return
	}

	ss := newSession(s, conn, ctrl, deviceID, claims, hello, roots)
	// Bind the platform user (tmp_user when not signed in or not verifiable).
	vctx, vcancel := context.WithTimeout(ctx, 15*time.Second)
	b := s.bindUser(vctx, hello.GetPlatform())
	vcancel()
	ss.setBinding(b)
	ack := &pb.HelloAck{
		SessionId:        ss.ID,
		ClientId:         deviceID,
		User:             claims.Subject,
		TokenExpiresUnix: claims.Expires,
		RejectedRoots:    rejected,
		MaxFrameSize:     wire.MaxFrameSize,
		Server:           s.Info(),
		Binding:          ss.bindingProto(),
	}
	for _, r := range roots {
		ack.Roots = append(ack.Roots, &pb.Root{Path: r.Path, Writable: r.Writable})
	}
	// Record the client before acknowledging, so that its data dir and
	// client.json exist by the time the agent sees HelloAck.
	ss.saveRecord(true, "")
	ss.logActivity(datastore.Activity{Event: "connect", Detail: fmt.Sprintf("%s from %s, agent %s", hello.GetHostname(), remote, hello.GetAgentVersion())})
	if err := ss.writeCtrl(&pb.Envelope{Msg: &pb.Envelope_HelloAck{HelloAck: ack}}); err != nil {
		log.Warn("hello ack failed", "err", err)
		ss.saveRecord(false, "hello ack failed")
		conn.CloseWithError(wire.CloseProtocolError, "hello ack failed")
		return
	}
	ctrl.SetReadDeadline(time.Time{})
	s.register(ss)
	log.Info("session established", "session", ss.ID, "platform_user", b.UserID, "verified", b.Verified,
		"dcp_user", claims.Subject, "agent", hello.GetAgentVersion(), "hostname", hello.GetHostname(),
		"roots", len(roots), "rejected_roots", len(rejected), "data_dir", b.DataDir)

	go ss.controlLoop()
	go ss.acceptAgentStreams()
	if claims.Expires != 0 {
		go ss.expiryLoop()
	}
	<-conn.Context().Done()
	ss.markClosed()
	s.unregister(ss)
	cause := context.Cause(conn.Context())
	ss.saveRecord(false, "")
	ss.logActivity(datastore.Activity{Event: "disconnect", Detail: fmt.Sprint(cause)})
	log.Info("session closed", "session", ss.ID, "cause", cause)
}

// hasRoomFor reports whether another client may connect (a reconnect of an
// already connected device always may, as it replaces the old session).
func (s *Server) hasRoomFor(deviceID string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	_, replacing := s.sessions[deviceID]
	return replacing || s.cfg.MaxClients <= 0 || len(s.sessions) < s.cfg.MaxClients
}

// bindUser verifies a platform sign-in and returns the binding to use.
// Without a sign-in, or if it cannot be verified, the client is tmp_user.
func (s *Server) bindUser(ctx context.Context, p *pb.PlatformAuth) Binding {
	b := Binding{UserID: datastore.TmpUser}
	if p != nil && p.GetUserId() != "" {
		claimed := datastore.NormalizeUserID(p.GetUserId())
		if !datastore.ValidUserID(claimed) || claimed == datastore.TmpUser {
			b.Note = "invalid platform user id"
		} else if acct, err := s.cfg.Platform.Verify(ctx, claimed, p.GetAccessToken()); err != nil {
			b.Note = "sign-in not verified: " + err.Error()
			if errors.Is(err, platform.ErrUnavailable) {
				b.Retry = true
			}
		} else {
			b = Binding{UserID: claimed, Verified: !s.cfg.Platform.Trust, Email: acct.Email, DisplayName: acct.DisplayName}
			if b.Email == "" {
				b.Email = p.GetEmail()
			}
			if b.DisplayName == "" {
				b.DisplayName = p.GetDisplayName()
			}
			if s.cfg.Platform.Trust {
				b.Note = "platform verification disabled on this server"
			}
		}
	}
	if d, err := s.cfg.Store.UserDir(b.UserID); err == nil {
		b.DataDir = d
	}
	return b
}

// KnownClients returns the stored records of a user's clients (online or not).
func (s *Server) KnownClients(userID string) ([]*datastore.ClientRecord, error) {
	return s.cfg.Store.Records(userID)
}

// Store is the per-user data store.
func (s *Server) Store() *datastore.Store { return s.cfg.Store }

// revocationList is a file of revoked device ids / serial numbers.
type revocationList struct {
	path    string
	mu      sync.Mutex
	modTime time.Time
	entries map[string]bool
}

func (r *revocationList) reload() error {
	fi, err := os.Stat(r.path)
	if err != nil {
		return err
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if fi.ModTime().Equal(r.modTime) && r.entries != nil {
		return nil
	}
	f, err := os.Open(r.path)
	if err != nil {
		return err
	}
	defer f.Close()
	entries := map[string]bool{}
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		entries[strings.ToLower(line)] = true
	}
	if err := sc.Err(); err != nil {
		return err
	}
	r.entries, r.modTime = entries, fi.ModTime()
	return nil
}

func (r *revocationList) isRevoked(c *x509.Certificate) bool {
	if err := r.reload(); err != nil {
		return true // fail closed if the list cannot be read
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.entries[strings.ToLower(c.Subject.CommonName)] || r.entries[strings.ToLower(c.SerialNumber.Text(16))]
}
