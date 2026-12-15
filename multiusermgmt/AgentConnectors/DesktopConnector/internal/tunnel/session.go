package tunnel

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"time"

	"github.com/quic-go/quic-go"

	"desktopconnector/internal/auth"
	"desktopconnector/internal/chunk"
	"desktopconnector/internal/datastore"
	"desktopconnector/internal/pathsec"
	"desktopconnector/internal/pb"
	"desktopconnector/internal/wire"
)

// ErrSessionClosed is returned for RPCs on a closed session.
var ErrSessionClosed = errors.New("agent session closed")

// Session is one connected agent.
type Session struct {
	ID           string
	ClientID     string
	User         string
	Hostname     string
	AgentVersion string
	OS           string
	Roots        pathsec.RootSet
	RemoteAddr   string
	ConnectedAt  time.Time

	srv      *Server
	conn     *quic.Conn
	ctrl     *quic.Stream
	ctrlMu   sync.Mutex
	tokenExp atomic.Int64
	reauthCh chan struct{}
	streams  chan struct{}
	speedSem chan struct{}
	closed   chan struct{}
	once     sync.Once

	pullCtl *chunk.Controller
	pushCtl *chunk.Controller

	rpcCount atomic.Uint64

	bindMu  sync.Mutex
	binding Binding
}

// Binding is the platform user a session belongs to.
type Binding struct {
	UserID      string // UUID or datastore.TmpUser
	Verified    bool
	Email       string
	DisplayName string
	DataDir     string // <root>/users/<UserID>/connectors_data/desktop_client_data
	Note        string
	Retry       bool // verification failed only because the platform was unavailable
}

// Binding returns the current platform user binding.
func (ss *Session) Binding() Binding {
	ss.bindMu.Lock()
	defer ss.bindMu.Unlock()
	return ss.binding
}

func (ss *Session) setBinding(b Binding) {
	ss.bindMu.Lock()
	ss.binding = b
	ss.bindMu.Unlock()
}

// ClientDir is this client's directory in its user's data dir.
func (ss *Session) ClientDir() string {
	if d, err := ss.srv.cfg.Store.ClientDir(ss.Binding().UserID, ss.ClientID); err == nil {
		return d
	}
	return ""
}

func (ss *Session) bindingProto() *pb.UserBinding {
	b := ss.Binding()
	return &pb.UserBinding{UserId: b.UserID, Verified: b.Verified, Email: b.Email, DisplayName: b.DisplayName,
		DataDir: ss.ClientDir(), Note: b.Note}
}

// saveRecord writes client.json in the bound user's data dir.
func (ss *Session) saveRecord(online bool, note string) {
	b := ss.Binding()
	rec := &datastore.ClientRecord{
		ClientID: ss.ClientID, UserID: b.UserID, UserVerified: b.Verified, Email: b.Email, DisplayName: b.DisplayName,
		Hostname: ss.Hostname, OS: ss.OS, AgentVersion: ss.AgentVersion, RemoteAddr: ss.RemoteAddr, SessionID: ss.ID,
		Online: online, ConnectedAt: ss.ConnectedAt.UTC(), Note: note,
	}
	if !online {
		rec.DisconnectedAt = time.Now().UTC()
	}
	for _, r := range ss.Roots {
		rec.Roots = append(rec.Roots, datastore.Root{Path: r.Path, Writable: r.Writable})
	}
	if err := ss.srv.cfg.Store.WriteRecord(rec); err != nil {
		ss.srv.log.Warn("cannot write client record", "client", ss.ClientID, "user", b.UserID, "err", err)
	}
}

// logActivity appends to the client's activity log in the bound user's data dir.
func (ss *Session) logActivity(a datastore.Activity) {
	a.Session = ss.ID
	b := ss.Binding()
	if err := ss.srv.cfg.Store.Log(b.UserID, ss.ClientID, a); err != nil {
		ss.srv.log.Warn("cannot write activity log", "client", ss.ClientID, "user", b.UserID, "err", err)
	}
}

// LogActivity records an internal-API operation for this client.
func (ss *Session) LogActivity(a datastore.Activity) { ss.logActivity(a) }

// rebind switches the session to another platform user and moves the
// client's record accordingly.
func (ss *Session) rebind(nb Binding, event string) {
	old := ss.Binding()
	if old.UserID != nb.UserID {
		ss.saveRecord(false, "session continued as user "+nb.UserID)
		ss.logActivity(datastore.Activity{Event: event, Detail: "now user " + nb.UserID})
	}
	ss.setBinding(nb)
	ss.saveRecord(true, "")
	ss.logActivity(datastore.Activity{Event: event, Detail: "previously user " + old.UserID})
	ss.srv.log.Info("user binding changed", "client", ss.ClientID, "session", ss.ID, "from", old.UserID,
		"to", nb.UserID, "verified", nb.Verified, "note", nb.Note)
}

func newSession(s *Server, conn *quic.Conn, ctrl *quic.Stream, deviceID string, c *auth.Claims, h *pb.Hello, roots pathsec.RootSet) *Session {
	ss := &Session{
		ID:           newID(),
		ClientID:     deviceID,
		User:         c.Subject,
		Hostname:     h.GetHostname(),
		AgentVersion: h.GetAgentVersion(),
		OS:           h.GetOs(),
		Roots:        roots,
		RemoteAddr:   conn.RemoteAddr().String(),
		ConnectedAt:  time.Now(),
		srv:          s,
		conn:         conn,
		ctrl:         ctrl,
		reauthCh:     make(chan struct{}, 1),
		streams:      make(chan struct{}, s.cfg.MaxStreamsPerSession),
		speedSem:     make(chan struct{}, s.cfg.SpeedTestStreams),
		closed:       make(chan struct{}),
	}
	ss.tokenExp.Store(c.Expires)
	ss.pullCtl = chunk.New(nil)
	ss.pushCtl = chunk.New(func() (uint64, uint64) {
		st := conn.ConnectionStats()
		return st.PacketsSent, st.PacketsLost
	})
	return ss
}

// TokenExpires is the expiry of the current authorization.
func (ss *Session) TokenExpires() time.Time { return time.Unix(ss.tokenExp.Load(), 0) }

// RPCCount is the number of RPC streams opened so far.
func (ss *Session) RPCCount() uint64 { return ss.rpcCount.Load() }

// Stats returns RTT and chunk controller state for diagnostics.
func (ss *Session) Stats() map[string]any {
	st := ss.conn.ConnectionStats()
	ps, pl, pll := ss.pullCtl.Snapshot()
	us, ul, ull := ss.pushCtl.Snapshot()
	return map[string]any{
		"smoothed_rtt_ms":        float64(st.SmoothedRTT.Microseconds()) / 1000,
		"min_rtt_ms":             float64(st.MinRTT.Microseconds()) / 1000,
		"packets_sent":           st.PacketsSent,
		"packets_lost":           st.PacketsLost,
		"bytes_sent":             st.BytesSent,
		"bytes_received":         st.BytesReceived,
		"pull_chunk_size":        ps,
		"pull_chunk_latency_ms":  float64(pl.Microseconds()) / 1000,
		"pull_loss_rate":         pll,
		"push_chunk_size":        us,
		"push_chunk_latency_ms":  float64(ul.Microseconds()) / 1000,
		"push_loss_rate":         ull,
		"rpc_streams_opened":     ss.rpcCount.Load(),
		"max_parallel_per_xfer":  ss.srv.cfg.Parallel,
		"max_streams_per_client": ss.srv.cfg.MaxStreamsPerSession,
	}
}

// expired reports whether the DCP token expired (never without a DCP token).
func (ss *Session) expired() bool {
	exp := ss.tokenExp.Load()
	return exp != 0 && time.Now().Unix() >= exp
}

func (ss *Session) writeCtrl(env *pb.Envelope) error {
	ss.ctrlMu.Lock()
	defer ss.ctrlMu.Unlock()
	ss.ctrl.SetWriteDeadline(time.Now().Add(10 * time.Second))
	return wire.Write(ss.ctrl, env)
}

func (ss *Session) markClosed() { ss.once.Do(func() { close(ss.closed) }) }

func (ss *Session) close(code uint64, reason string) {
	ss.writeCtrl(&pb.Envelope{Msg: &pb.Envelope_Goodbye{Goodbye: &pb.Goodbye{Reason: reason}}})
	ss.markClosed()
	ss.conn.CloseWithError(quic.ApplicationErrorCode(code), reason)
}

// controlLoop serves Reauth and Ping from the agent.
func (ss *Session) controlLoop() {
	log := ss.srv.log.With("client", ss.ClientID, "session", ss.ID)
	for {
		env, err := wire.Read(ss.ctrl)
		if err != nil {
			select {
			case <-ss.closed:
			default:
				log.Info("control stream ended", "err", err)
				ss.close(wire.CloseProtocolError, "control stream ended")
			}
			return
		}
		switch m := env.GetMsg().(type) {
		case *pb.Envelope_Ping:
			ss.writeCtrl(&pb.Envelope{Msg: &pb.Envelope_Pong{Pong: &pb.Pong{UnixNano: m.Ping.GetUnixNano()}}})
		case *pb.Envelope_InfoRequest:
			ss.writeCtrl(&pb.Envelope{Msg: &pb.Envelope_ServerInfo{ServerInfo: ss.srv.Info()}})
		case *pb.Envelope_UserAuth:
			ss.handleUserAuth(m.UserAuth.GetPlatform())
		case *pb.Envelope_UserLogout:
			nb := ss.srv.bindUser(context.Background(), nil)
			nb.Note = "signed out"
			ss.rebind(nb, "signout")
			ss.writeCtrl(&pb.Envelope{Msg: &pb.Envelope_UserBinding{UserBinding: ss.bindingProto()}})
		case *pb.Envelope_Reauth:
			if ss.srv.cfg.Verifier == nil {
				ss.writeCtrl(wire.ErrorEnvelope(wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "this server does not use DCP tokens")))
				continue
			}
			c, err := ss.srv.cfg.Verifier.Verify(m.Reauth.GetToken())
			if err == nil && (c.Device != ss.ClientID || c.Subject != ss.User) {
				err = errors.New("token subject or device does not match the session")
			}
			if err != nil {
				log.Warn("reauth rejected", "err", err)
				ss.writeCtrl(wire.ErrorEnvelope(wire.Errorf(pb.ErrorCode_ERROR_CODE_UNAUTHENTICATED, "reauth rejected: %v", err)))
				continue
			}
			if c.Expires > ss.tokenExp.Load() {
				ss.tokenExp.Store(c.Expires)
				select {
				case ss.reauthCh <- struct{}{}:
				default:
				}
			}
			log.Info("reauth accepted", "token_expires", ss.TokenExpires().UTC().Format(time.RFC3339))
			ss.writeCtrl(&pb.Envelope{Msg: &pb.Envelope_ReauthAck{ReauthAck: &pb.ReauthAck{TokenExpiresUnix: ss.tokenExp.Load()}}})
		default:
			log.Warn("unexpected control frame", "type", env.GetMsg())
			ss.close(wire.CloseProtocolError, "unexpected control frame")
			return
		}
	}
}

// handleUserAuth processes a sign-in (or a refreshed access token) sent on
// the control stream:
//   - verified: bind to that user (the record moves to the user's data dir);
//   - rejected by the platform: the sign-in is no longer valid, fall back to
//     tmp_user;
//   - platform unavailable: keep the current binding and report the problem.
func (ss *Session) handleUserAuth(p *pb.PlatformAuth) {
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	nb := ss.srv.bindUser(ctx, p)
	cancel()
	cur := ss.Binding()
	switch {
	case nb.UserID != datastore.TmpUser:
		if nb.UserID != cur.UserID || nb.Verified != cur.Verified {
			ss.rebind(nb, "signin")
		} else {
			ss.setBinding(nb) // refreshed token for the same user
		}
	case nb.Retry && cur.UserID != datastore.TmpUser:
		cur.Note = nb.Note
		ss.setBinding(cur)
	default:
		if cur.UserID != datastore.TmpUser || cur.Note != nb.Note {
			ss.rebind(nb, "signin-rejected")
		}
	}
	ss.writeCtrl(&pb.Envelope{Msg: &pb.Envelope_UserBinding{UserBinding: ss.bindingProto()}})
}

// acceptAgentStreams serves further agent-opened streams. Only speed-test
// streams are allowed; anything else is reset.
func (ss *Session) acceptAgentStreams() {
	for {
		st, err := ss.conn.AcceptStream(ss.conn.Context())
		if err != nil {
			return
		}
		go ss.serveSpeedTest(st)
	}
}

// expiryLoop closes the session when the authorization expires.
func (ss *Session) expiryLoop() {
	for {
		d := time.Until(ss.TokenExpires())
		t := time.NewTimer(d)
		select {
		case <-ss.closed:
			t.Stop()
			return
		case <-ss.reauthCh:
			t.Stop()
		case <-t.C:
			if ss.expired() {
				ss.srv.log.Info("authorization expired", "client", ss.ClientID, "session", ss.ID)
				ss.close(wire.CloseTokenExpired, "authorization token expired")
				return
			}
		}
	}
}

// openRPC opens a server-initiated stream bounded by ctx and the per-session
// stream limit. The returned release function must be called.
func (ss *Session) openRPC(ctx context.Context) (*quic.Stream, func(), error) {
	select {
	case ss.streams <- struct{}{}:
	case <-ctx.Done():
		return nil, nil, ctx.Err()
	case <-ss.closed:
		return nil, nil, ErrSessionClosed
	}
	st, err := ss.conn.OpenStreamSync(ctx)
	if err != nil {
		<-ss.streams
		select {
		case <-ss.closed:
			return nil, nil, ErrSessionClosed
		default:
		}
		return nil, nil, err
	}
	ss.rpcCount.Add(1)
	stop := context.AfterFunc(ctx, func() {
		st.CancelRead(wire.StreamCancelled)
		st.CancelWrite(wire.StreamCancelled)
	})
	return st, func() {
		stop()
		st.CancelRead(wire.StreamCancelled) // no-op if the response was read to the end
		st.Close()
		<-ss.streams
	}, nil
}
