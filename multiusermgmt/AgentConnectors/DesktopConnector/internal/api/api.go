// Package api is the internal REST API for the Python web service. It must
// only be reachable on an internal network; every request (except healthz)
// needs the X-Internal-Token shared secret.
//
//	GET  /internal/v1/healthz
//	GET  /internal/v1/version
//	GET  /internal/v1/clients
//	GET  /internal/v1/clients/{client_id}
//	GET  /internal/v1/clients/{client_id}/tree?path=...&depth=1
//	GET  /internal/v1/clients/{client_id}/stat?path=...
//	GET  /internal/v1/clients/{client_id}/content?path=...   (Range, HEAD)
//	POST /internal/v1/clients/{client_id}/content?path=...&overwrite=1
//
// Path rules are enforced here before any RPC is sent: the path must be
// inside one of the roots the client registered (403 otherwise), and writes
// need a writable root.
package api

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"mime"
	"net/http"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"desktopconnector/internal/datastore"
	"desktopconnector/internal/pathsec"
	"desktopconnector/internal/pb"
	"desktopconnector/internal/tunnel"
	"desktopconnector/internal/version"
	"desktopconnector/internal/wire"
)

// TokenHeader carries the shared secret.
const TokenHeader = "X-Internal-Token"

// Options configures the API.
type Options struct {
	Token        string
	MaxUpload    int64 // bytes; 0 = unlimited
	MaxDepth     int   // tree depth limit (default 5)
	MaxEntries   int   // tree total entry budget (default 10000)
	SyncMaxFiles int   // files per sync request (default 10000)
	SyncMaxBytes int64 // bytes per sync request (default 10 GiB)
	Logger       *slog.Logger
}

type handler struct {
	srv       *tunnel.Server
	tokenHash [32]byte
	opt       Options
	log       *slog.Logger
}

// New returns the API handler.
func New(srv *tunnel.Server, opt Options) (http.Handler, error) {
	if len(opt.Token) < 32 {
		return nil, errors.New("api: internal token must be at least 32 characters")
	}
	if opt.MaxDepth <= 0 {
		opt.MaxDepth = 5
	}
	if opt.MaxEntries <= 0 {
		opt.MaxEntries = 10000
	}
	if opt.Logger == nil {
		opt.Logger = slog.Default()
	}
	if opt.SyncMaxFiles <= 0 {
		opt.SyncMaxFiles = 10000
	}
	if opt.SyncMaxBytes <= 0 {
		opt.SyncMaxBytes = 10 << 30
	}
	h := &handler{srv: srv, tokenHash: sha256.Sum256([]byte(opt.Token)), opt: opt, log: opt.Logger}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /internal/v1/healthz", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"status": "ok", "version": version.Version, "clients": len(srv.Sessions())})
	})
	mux.HandleFunc("GET /internal/v1/version", h.auth(func(w http.ResponseWriter, r *http.Request) {
		i := srv.Info()
		writeJSON(w, http.StatusOK, map[string]any{
			"version":          i.GetVersion(),
			"commit":           i.GetCommit(),
			"build_time":       i.GetBuildTime(),
			"go_version":       i.GetGoVersion(),
			"quic_go_version":  i.GetQuicVersion(),
			"os_arch":          i.GetOsArch(),
			"static":           version.Static(),
			"protocol_version": i.GetProtocolVersion(),
			"started_at":       srv.Started().UTC().Format(time.RFC3339),
			"speed_test": map[string]any{
				"max_duration_ms": i.GetSpeedTestMaxMs(),
				"max_streams":     i.GetSpeedTestMaxStreams(),
			},
		})
	}))
	mux.HandleFunc("GET /internal/v1/clients", h.auth(h.listClients))
	mux.HandleFunc("GET /internal/v1/clients/{client_id}", h.auth(h.getClient))
	mux.HandleFunc("GET /internal/v1/clients/{client_id}/tree", h.auth(h.tree))
	mux.HandleFunc("GET /internal/v1/clients/{client_id}/stat", h.auth(h.stat))
	mux.HandleFunc("GET /internal/v1/clients/{client_id}/content", h.auth(h.getContent))
	mux.HandleFunc("POST /internal/v1/clients/{client_id}/content", h.auth(h.postContent))
	mux.HandleFunc("GET /internal/v1/clients/{client_id}/datadir", h.auth(h.dataDir))
	mux.HandleFunc("POST /internal/v1/clients/{client_id}/sync", h.auth(h.sync))
	mux.HandleFunc("GET /internal/v1/users/{user_id}/clients", h.auth(h.userClients))
	return mux, nil
}

func (h *handler) auth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		given := sha256.Sum256([]byte(r.Header.Get(TokenHeader)))
		if subtle.ConstantTimeCompare(given[:], h.tokenHash[:]) != 1 {
			h.log.Warn("api unauthorized", "remote", r.RemoteAddr, "path", r.URL.Path)
			writeErr(w, http.StatusUnauthorized, "unauthorized", "missing or invalid "+TokenHeader)
			return
		}
		start := time.Now()
		rw := &statusWriter{ResponseWriter: w, status: http.StatusOK}
		next(rw, r)
		h.log.Info("api", "method", r.Method, "path", r.URL.Path, "file", r.URL.Query().Get("path"),
			"status", rw.status, "bytes", rw.bytes, "dur_ms", time.Since(start).Milliseconds(), "remote", r.RemoteAddr)
	}
}

type statusWriter struct {
	http.ResponseWriter
	status int
	bytes  int64
	wrote  bool
}

func (s *statusWriter) WriteHeader(code int) {
	if !s.wrote {
		s.status, s.wrote = code, true
	}
	s.ResponseWriter.WriteHeader(code)
}

func (s *statusWriter) Write(b []byte) (int, error) {
	s.wrote = true
	n, err := s.ResponseWriter.Write(b)
	s.bytes += int64(n)
	return n, err
}

func (s *statusWriter) Flush() {
	if f, ok := s.ResponseWriter.(http.Flusher); ok {
		f.Flush()
	}
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(false)
	enc.Encode(v)
}

func writeErr(w http.ResponseWriter, status int, code, msg string) {
	writeJSON(w, status, map[string]string{"error": code, "message": msg})
}

// OnBehalfOfHeader, when the caller sends it, names the platform user the
// request is made for; the client must then belong to that user.
const OnBehalfOfHeader = "X-On-Behalf-Of-User"

// session resolves the client id; it writes 404 if the client is offline and
// 403 if X-On-Behalf-Of-User names a different user than the client's.
func (h *handler) session(w http.ResponseWriter, r *http.Request) (*tunnel.Session, bool) {
	id := r.PathValue("client_id")
	ss, ok := h.srv.Get(id)
	if !ok {
		writeErr(w, http.StatusNotFound, "client_not_connected", fmt.Sprintf("client %q is not connected", id))
		return nil, false
	}
	if u := r.Header.Get(OnBehalfOfHeader); u != "" && datastore.NormalizeUserID(u) != ss.Binding().UserID {
		h.log.Warn("client of another user", "client", ss.ClientID, "owner", ss.Binding().UserID, "requested_by", u)
		writeErr(w, http.StatusForbidden, "client_not_owned", "this client belongs to another user")
		return nil, false
	}
	return ss, true
}

// resolvePath applies the root checks; it writes 400/403 on failure.
func (h *handler) resolvePath(w http.ResponseWriter, ss *tunnel.Session, p string, write bool) (string, bool) {
	if p == "" {
		writeErr(w, http.StatusBadRequest, "invalid_path", "query parameter 'path' is required")
		return "", false
	}
	var canon string
	var err error
	if write {
		canon, _, err = ss.Roots.ResolveWritable(p)
	} else {
		canon, _, err = ss.Roots.Resolve(p)
	}
	switch {
	case err == nil:
		return canon, true
	case errors.Is(err, pathsec.ErrInvalid):
		writeErr(w, http.StatusBadRequest, "invalid_path", err.Error())
	case errors.Is(err, pathsec.ErrReadOnly):
		writeErr(w, http.StatusForbidden, "root_read_only", "the root containing this path is read-only")
	default: // ErrUnsafe, ErrOutsideRoots
		writeErr(w, http.StatusForbidden, "path_not_allowed", err.Error())
	}
	h.log.Warn("path rejected", "client", ss.ClientID, "path", p, "write", write, "err", err)
	return "", false
}

// rpcErr maps an RPC failure to an HTTP response.
func (h *handler) rpcErr(w http.ResponseWriter, ss *tunnel.Session, err error) {
	var re *wire.RemoteError
	switch {
	case errors.As(err, &re):
		status, code := http.StatusBadGateway, "agent_error"
		switch re.Code {
		case pb.ErrorCode_ERROR_CODE_NOT_FOUND:
			status, code = http.StatusNotFound, "not_found"
		case pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED:
			status, code = http.StatusForbidden, "permission_denied"
		case pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT:
			status, code = http.StatusBadRequest, "invalid_argument"
		case pb.ErrorCode_ERROR_CODE_ALREADY_EXISTS:
			status, code = http.StatusConflict, "already_exists"
		case pb.ErrorCode_ERROR_CODE_IS_DIRECTORY:
			status, code = http.StatusBadRequest, "is_directory"
		case pb.ErrorCode_ERROR_CODE_NOT_DIRECTORY:
			status, code = http.StatusBadRequest, "not_directory"
		case pb.ErrorCode_ERROR_CODE_CHECKSUM_MISMATCH:
			status, code = http.StatusUnprocessableEntity, "checksum_mismatch"
		case pb.ErrorCode_ERROR_CODE_FILE_CHANGED:
			status, code = http.StatusConflict, "file_changed"
		case pb.ErrorCode_ERROR_CODE_RESOURCE_EXHAUSTED:
			status, code = http.StatusServiceUnavailable, "agent_busy"
		}
		writeErr(w, status, code, re.Message)
	case errors.Is(err, tunnel.ErrChecksumMismatch):
		writeErr(w, http.StatusUnprocessableEntity, "checksum_mismatch", "request body does not match X-Content-SHA256")
	case errors.Is(err, tunnel.ErrShortBody):
		writeErr(w, http.StatusBadRequest, "short_body", err.Error())
	case errors.Is(err, tunnel.ErrSessionClosed):
		writeErr(w, http.StatusServiceUnavailable, "client_disconnected", "the client disconnected")
	case errors.Is(err, context.DeadlineExceeded):
		writeErr(w, http.StatusGatewayTimeout, "agent_timeout", "the client did not answer in time")
	case errors.Is(err, context.Canceled):
		writeErr(w, 499, "cancelled", "request cancelled")
	default:
		writeErr(w, http.StatusBadGateway, "tunnel_error", err.Error())
	}
	h.log.Warn("rpc failed", "client", ss.ClientID, "err", err)
}

type fileNode struct {
	Name      string      `json:"name"`
	Path      string      `json:"path"`
	Type      string      `json:"type"`
	Size      uint64      `json:"size"`
	Mtime     string      `json:"mtime,omitempty"`
	ReadOnly  bool        `json:"read_only,omitempty"`
	Hidden    bool        `json:"hidden,omitempty"`
	Link      bool        `json:"link,omitempty"`
	Children  []*fileNode `json:"children,omitempty"`
	Truncated bool        `json:"truncated,omitempty"`
}

func nodeOf(fi *pb.FileInfo) *fileNode {
	n := &fileNode{Name: fi.GetName(), Path: fi.GetPath(), Type: "file", Size: fi.GetSize(),
		ReadOnly: fi.GetReadOnly(), Hidden: fi.GetHidden(), Link: fi.GetIsLink()}
	if fi.GetIsDir() {
		n.Type, n.Size = "dir", 0
	}
	if fi.GetMtimeUnixNano() != 0 {
		n.Mtime = time.Unix(0, fi.GetMtimeUnixNano()).UTC().Format(time.RFC3339Nano)
	}
	return n
}

func rootsJSON(rs pathsec.RootSet) []map[string]any {
	out := make([]map[string]any, 0, len(rs))
	for _, r := range rs {
		out = append(out, map[string]any{"path": r.Path, "writable": r.Writable})
	}
	return out
}

func sessionJSON(ss *tunnel.Session, withStats bool) map[string]any {
	b := ss.Binding()
	m := map[string]any{
		"client_id":     ss.ClientID,
		"session_id":    ss.ID,
		"online":        true,
		"user_id":       b.UserID,
		"user_verified": b.Verified,
		"email":         b.Email,
		"display_name":  b.DisplayName,
		"data_dir":      ss.ClientDir(),
		"hostname":      ss.Hostname,
		"os":            ss.OS,
		"agent_version": ss.AgentVersion,
		"remote_addr":   ss.RemoteAddr,
		"connected_at":  ss.ConnectedAt.UTC().Format(time.RFC3339),
		"roots":         rootsJSON(ss.Roots),
	}
	if b.Note != "" {
		m["user_note"] = b.Note
	}
	if ss.User != "" {
		m["dcp_user"] = ss.User
		m["dcp_token_expires_at"] = ss.TokenExpires().UTC().Format(time.RFC3339)
	}
	if withStats {
		m["stats"] = ss.Stats()
	}
	return m
}

// listClients lists connected clients; ?user_id= filters by platform user.
func (h *handler) listClients(w http.ResponseWriter, r *http.Request) {
	filter := r.URL.Query().Get("user_id")
	out := []map[string]any{}
	for _, ss := range h.srv.Sessions() {
		if filter == "" || datastore.NormalizeUserID(filter) == ss.Binding().UserID {
			out = append(out, sessionJSON(ss, false))
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"clients": out})
}

// userClients lists a user's clients: connected ones plus those known from
// earlier connections (client.json in the user's data dir).
func (h *handler) userClients(w http.ResponseWriter, r *http.Request) {
	uid := datastore.NormalizeUserID(r.PathValue("user_id"))
	if !datastore.ValidUserID(uid) {
		writeErr(w, http.StatusBadRequest, "invalid_user_id", "user id must be a UUID or tmp_user")
		return
	}
	if u := r.Header.Get(OnBehalfOfHeader); u != "" && datastore.NormalizeUserID(u) != uid {
		writeErr(w, http.StatusForbidden, "client_not_owned", "cannot list another user's clients")
		return
	}
	out := []map[string]any{}
	online := map[string]bool{}
	for _, ss := range h.srv.Sessions() {
		if ss.Binding().UserID == uid {
			out = append(out, sessionJSON(ss, false))
			online[ss.ClientID] = true
		}
	}
	recs, err := h.srv.KnownClients(uid)
	if err != nil {
		writeErr(w, http.StatusInternalServerError, "store_error", err.Error())
		return
	}
	for _, rec := range recs {
		if online[rec.ClientID] {
			continue
		}
		dir, _ := h.srv.Store().ClientDir(uid, rec.ClientID)
		out = append(out, map[string]any{
			"client_id": rec.ClientID, "online": false, "user_id": rec.UserID, "user_verified": rec.UserVerified,
			"email": rec.Email, "display_name": rec.DisplayName, "data_dir": dir, "hostname": rec.Hostname,
			"os": rec.OS, "agent_version": rec.AgentVersion, "connected_at": rec.ConnectedAt, "disconnected_at": rec.DisconnectedAt,
			"roots": rec.Roots,
		})
	}
	userDir, _ := h.srv.Store().UserDir(uid)
	writeJSON(w, http.StatusOK, map[string]any{"user_id": uid, "data_dir": userDir, "clients": out})
}

// dataDir describes where the server keeps this client's data.
func (h *handler) dataDir(w http.ResponseWriter, r *http.Request) {
	ss, ok := h.session(w, r)
	if !ok {
		return
	}
	b := ss.Binding()
	dir := ss.ClientDir()
	files, bytes := datastore.Usage(filepath.Join(dir, "files"))
	writeJSON(w, http.StatusOK, map[string]any{
		"client_id": ss.ClientID, "user_id": b.UserID, "user_verified": b.Verified,
		"data_root": h.srv.Store().Root, "data_root_source": h.srv.Store().Source,
		"client_dir": dir, "files_dir": filepath.Join(dir, "files"), "record": filepath.Join(dir, "client.json"),
		"activity_log": filepath.Join(dir, "activity.jsonl"), "synced_files": files, "synced_bytes": bytes,
	})
}

func (h *handler) getClient(w http.ResponseWriter, r *http.Request) {
	ss, ok := h.session(w, r)
	if !ok {
		return
	}
	writeJSON(w, http.StatusOK, sessionJSON(ss, true))
}

func (h *handler) stat(w http.ResponseWriter, r *http.Request) {
	ss, ok := h.session(w, r)
	if !ok {
		return
	}
	p, ok := h.resolvePath(w, ss, r.URL.Query().Get("path"), false)
	if !ok {
		return
	}
	fi, err := ss.StatFile(r.Context(), p)
	if err != nil {
		h.rpcErr(w, ss, err)
		return
	}
	writeJSON(w, http.StatusOK, nodeOf(fi))
}

func (h *handler) tree(w http.ResponseWriter, r *http.Request) {
	ss, ok := h.session(w, r)
	if !ok {
		return
	}
	p, ok := h.resolvePath(w, ss, r.URL.Query().Get("path"), false)
	if !ok {
		return
	}
	depth := 1
	if d := r.URL.Query().Get("depth"); d != "" {
		v, err := strconv.Atoi(d)
		if err != nil || v < 1 || v > h.opt.MaxDepth {
			writeErr(w, http.StatusBadRequest, "invalid_depth", fmt.Sprintf("depth must be 1..%d", h.opt.MaxDepth))
			return
		}
		depth = v
	}
	budget := h.opt.MaxEntries
	root, err := h.walk(r.Context(), ss, p, depth, &budget)
	if err != nil {
		h.rpcErr(w, ss, err)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"client_id": ss.ClientID, "depth": depth, "tree": root})
}

func (h *handler) walk(ctx context.Context, ss *tunnel.Session, p string, depth int, budget *int) (*fileNode, error) {
	res, err := ss.ListDirectory(ctx, p, uint32(min(*budget, 5000)))
	if err != nil {
		return nil, err
	}
	node := nodeOf(res.GetDir())
	node.Path = p
	node.Truncated = res.GetTruncated()
	node.Children = []*fileNode{}
	for _, e := range res.GetEntries() {
		if *budget <= 0 {
			node.Truncated = true
			break
		}
		*budget--
		child := nodeOf(e)
		// Never trust paths from the agent blindly: children must lie under
		// the requested directory and inside a root.
		canon, rt, err := ss.Roots.Resolve(child.Path)
		if err != nil || !pathsec.Within(canon, p, rt.Flavor) || len(canon) == len(p) {
			continue
		}
		child.Path = canon
		if depth > 1 && child.Type == "dir" && !child.Link {
			sub, err := h.walk(ctx, ss, canon, depth-1, budget)
			if err == nil {
				child.Children, child.Truncated = sub.Children, sub.Truncated
			} else if wire.CodeOf(err) == pb.ErrorCode_ERROR_CODE_UNSPECIFIED {
				return nil, err // transport failure: give up
			} else {
				child.Truncated = true // e.g. permission denied on a subdirectory
			}
		}
		node.Children = append(node.Children, child)
	}
	return node, nil
}

// parseRange parses a single "bytes=" range. ok=false means "serve the
// whole file" (no or unsupported Range); errRange means 416.
var errRange = errors.New("range not satisfiable")

func parseRange(h string, size uint64) (start, length uint64, partial bool, err error) {
	if h == "" || !strings.HasPrefix(h, "bytes=") {
		return 0, size, false, nil
	}
	spec := strings.TrimSpace(strings.TrimPrefix(h, "bytes="))
	if strings.Contains(spec, ",") {
		return 0, size, false, nil // multiple ranges: not supported, serve all
	}
	a, b, found := strings.Cut(spec, "-")
	if !found {
		return 0, size, false, nil
	}
	a, b = strings.TrimSpace(a), strings.TrimSpace(b)
	if a == "" { // suffix range: last b bytes
		n, perr := strconv.ParseUint(b, 10, 64)
		if perr != nil {
			return 0, size, false, nil
		}
		if n == 0 || size == 0 {
			return 0, 0, false, errRange
		}
		n = min(n, size)
		return size - n, n, true, nil
	}
	s, perr := strconv.ParseUint(a, 10, 64)
	if perr != nil {
		return 0, size, false, nil
	}
	if s >= size {
		return 0, 0, false, errRange
	}
	e := size - 1
	if b != "" {
		v, perr := strconv.ParseUint(b, 10, 64)
		if perr != nil || v < s {
			return 0, size, false, nil
		}
		e = min(v, size-1)
	}
	return s, e - s + 1, true, nil
}

func (h *handler) getContent(w http.ResponseWriter, r *http.Request) {
	ss, ok := h.session(w, r)
	if !ok {
		return
	}
	p, ok := h.resolvePath(w, ss, r.URL.Query().Get("path"), false)
	if !ok {
		return
	}
	fi, err := ss.StatFile(r.Context(), p)
	if err != nil {
		h.rpcErr(w, ss, err)
		return
	}
	if fi.GetIsDir() {
		writeErr(w, http.StatusBadRequest, "is_directory", "path is a directory; use /tree")
		return
	}
	size := fi.GetSize()
	mtime := time.Unix(0, fi.GetMtimeUnixNano()).UTC()
	etag := fmt.Sprintf(`"%x-%x"`, size, fi.GetMtimeUnixNano())
	lastMod := mtime.Format(http.TimeFormat)
	hdr := w.Header()
	ctype := mime.TypeByExtension(strings.ToLower(path.Ext(fi.GetName())))
	if ctype == "" {
		ctype = "application/octet-stream"
	}
	hdr.Set("Content-Type", ctype)
	hdr.Set("Accept-Ranges", "bytes")
	hdr.Set("ETag", etag)
	hdr.Set("Last-Modified", lastMod)
	hdr.Set("X-Content-Type-Options", "nosniff")
	hdr.Set("Cache-Control", "private, no-cache")

	rangeHdr := r.Header.Get("Range")
	if ir := r.Header.Get("If-Range"); ir != "" && ir != etag && ir != lastMod {
		rangeHdr = ""
	}
	start, length, partial, err := parseRange(rangeHdr, size)
	if err != nil {
		hdr.Set("Content-Range", fmt.Sprintf("bytes */%d", size))
		writeErr(w, http.StatusRequestedRangeNotSatisfiable, "range_not_satisfiable", "requested range is outside the file")
		return
	}
	status := http.StatusOK
	if partial {
		status = http.StatusPartialContent
		hdr.Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, start+length-1, size))
	}
	hdr.Set("Content-Length", strconv.FormatUint(length, 10))
	if r.Method == http.MethodHead || length == 0 {
		w.WriteHeader(status)
		return
	}
	// Fetch the first chunk before committing to the status line so that
	// early agent errors (e.g. permission denied) still become proper HTTP
	// errors. After that, failures abort the connection: Content-Length then
	// tells the caller the body is incomplete.
	pw := &pendingWriter{w: w, status: status}
	err = ss.Pull(r.Context(), p, start, length, fi, pw)
	act := datastore.Activity{Event: "pull", Path: p, Bytes: length, Status: "ok"}
	if partial {
		act.Detail = fmt.Sprintf("range %d-%d", start, start+length-1)
	}
	if err != nil {
		act.Status, act.Bytes = "error: "+err.Error(), 0
	}
	ss.LogActivity(act)
	if err != nil {
		if !pw.started {
			for _, k := range []string{"Content-Length", "Content-Range", "ETag", "Last-Modified", "Accept-Ranges"} {
				hdr.Del(k)
			}
			h.rpcErr(w, ss, err)
			return
		}
		h.log.Warn("content stream aborted", "client", ss.ClientID, "path", p, "err", err)
		panic(http.ErrAbortHandler)
	}
}

type pendingWriter struct {
	w       http.ResponseWriter
	status  int
	started bool
}

func (p *pendingWriter) Write(b []byte) (int, error) {
	if !p.started {
		p.started = true
		p.w.WriteHeader(p.status)
	}
	return p.w.Write(b)
}

func parseBool(s string) bool {
	v, err := strconv.ParseBool(s)
	return err == nil && v
}

func (h *handler) postContent(w http.ResponseWriter, r *http.Request) {
	ss, ok := h.session(w, r)
	if !ok {
		return
	}
	p, ok := h.resolvePath(w, ss, r.URL.Query().Get("path"), true)
	if !ok {
		return
	}
	if r.ContentLength < 0 {
		writeErr(w, http.StatusLengthRequired, "length_required", "Content-Length is required")
		return
	}
	if h.opt.MaxUpload > 0 && r.ContentLength > h.opt.MaxUpload {
		writeErr(w, http.StatusRequestEntityTooLarge, "too_large", fmt.Sprintf("maximum upload size is %d bytes", h.opt.MaxUpload))
		return
	}
	var want []byte
	if s := r.Header.Get("X-Content-SHA256"); s != "" {
		b, err := hex.DecodeString(strings.TrimSpace(s))
		if err != nil || len(b) != sha256.Size {
			writeErr(w, http.StatusBadRequest, "invalid_checksum", "X-Content-SHA256 must be 64 hex characters")
			return
		}
		want = b
	}
	res, err := ss.Push(r.Context(), p, uint64(r.ContentLength), parseBool(r.URL.Query().Get("overwrite")), want, r.Body)
	if err != nil {
		ss.LogActivity(datastore.Activity{Event: "push", Path: p, Status: "error: " + err.Error()})
		h.rpcErr(w, ss, err)
		return
	}
	ss.LogActivity(datastore.Activity{Event: "push", Path: p, Bytes: uint64(r.ContentLength), Status: "ok"})
	out := nodeOf(res.GetInfo())
	writeJSON(w, http.StatusCreated, map[string]any{"file": out, "sha256": hex.EncodeToString(res.GetSha256())})
}
