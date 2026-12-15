// Package e2e runs the server, the internal API and the Go reference agent
// together over a real loopback QUIC connection.
package e2e

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"desktopconnector/internal/agent"
	"desktopconnector/internal/api"
	"desktopconnector/internal/auth"
	"desktopconnector/internal/chunk"
	"desktopconnector/internal/datastore"
	"desktopconnector/internal/pb"
	"desktopconnector/internal/pki"
	"desktopconnector/internal/platform"
	"desktopconnector/internal/tunnel"
	"desktopconnector/internal/wire"
)

const internalToken = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

type env struct {
	t        *testing.T
	ctx      context.Context
	pkiDir   string
	pool     *x509.CertPool
	key      *ecdsa.PrivateKey
	srv      *tunnel.Server
	api      *httptest.Server
	rw, ro   string
	secret   string
	agent    *agent.Agent
	bigData  []byte
	dataRoot string
	mock     *platform.Mock
	mockURL  string
}

const (
	aliceUID = "7c2106a6-41fa-47df-b5c9-40a44f0663b4"
	bobUID   = "11111111-2222-4333-8444-555555555555"
)

func quietLogger() *slog.Logger {
	if os.Getenv("DC_TEST_LOG") != "" {
		return slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelDebug}))
	}
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func randBytes(n int) []byte {
	b := make([]byte, n)
	rand.Read(b)
	return b
}

func setup(t *testing.T) *env {
	t.Helper()
	dir := t.TempDir()
	e := &env{t: t, pkiDir: filepath.Join(dir, "pki")}
	must(t, pki.InitCA(e.pkiDir, "test CA", 24*time.Hour))
	must(t, pki.IssueServer(e.pkiDir, []string{"localhost"}, []net.IP{net.ParseIP("127.0.0.1")}, 24*time.Hour))
	for _, d := range []string{"dev1", "dev2", "dev3"} {
		must(t, pki.IssueDevice(e.pkiDir, d, 24*time.Hour))
	}
	e.mock = platform.NewMock(
		platform.MockUser{ID: aliceUID, Email: "alice@example.com", Password: "alice-pw", DisplayName: "Alice"},
		platform.MockUser{ID: bobUID, Email: "bob@example.com", Password: "bob-pw", DisplayName: "Bob"},
	)
	mockSrv := httptest.NewServer(e.mock)
	t.Cleanup(mockSrv.Close)
	e.mockURL = mockSrv.URL + "/AgentService"
	e.dataRoot = filepath.Join(dir, "multiusermgmt_data")
	store, err := datastore.Open(e.dataRoot, "test")
	must(t, err)
	e.key, err = auth.GenerateKey()
	must(t, err)
	e.pool, err = pki.LoadPool(filepath.Join(e.pkiDir, "ca.crt"))
	must(t, err)
	cert, err := tls.LoadX509KeyPair(filepath.Join(e.pkiDir, "server.crt"), filepath.Join(e.pkiDir, "server.key"))
	must(t, err)
	log := quietLogger()
	e.srv, err = tunnel.NewServer(tunnel.Config{
		ListenAddr:           "127.0.0.1:0",
		TLS:                  &tls.Config{Certificates: []tls.Certificate{cert}, ClientCAs: e.pool},
		Verifier:             &auth.Verifier{Key: &e.key.PublicKey, Issuer: "test", MaxTTL: time.Hour, Skew: time.Second},
		Platform:             platform.New(e.mockURL),
		Store:                store,
		Parallel:             4,
		SpeedTestMaxDuration: time.Second,
		SpeedTestStreams:     4,
		Logger:               log,
	})
	must(t, err)
	must(t, e.srv.Listen())
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	e.ctx = ctx
	go e.srv.Serve(ctx)
	h, err := api.New(e.srv, api.Options{Token: internalToken, MaxUpload: 1 << 30, Logger: log})
	must(t, err)
	e.api = httptest.NewServer(h)
	t.Cleanup(e.api.Close)

	e.rw, e.ro, e.secret = filepath.Join(dir, "share-rw"), filepath.Join(dir, "share-ro"), filepath.Join(dir, "secret")
	for _, d := range []string{e.rw, filepath.Join(e.rw, "sub"), e.ro, e.secret} {
		must(t, os.MkdirAll(d, 0o755))
	}
	must(t, os.WriteFile(filepath.Join(e.rw, "small.txt"), []byte("hello from the agent\n"), 0o644))
	must(t, os.WriteFile(filepath.Join(e.rw, "sub", "nested.txt"), []byte("nested"), 0o644))
	e.bigData = randBytes(5<<20 + 123)
	must(t, os.WriteFile(filepath.Join(e.rw, "big.bin"), e.bigData, 0o644))
	must(t, os.WriteFile(filepath.Join(e.ro, "readme.md"), []byte("# read only\n"), 0o644))
	must(t, os.WriteFile(filepath.Join(e.secret, "top.txt"), []byte("TOP SECRET"), 0o644))
	must(t, os.Symlink(e.secret, filepath.Join(e.rw, "link-out")))

	e.agent = e.startAgent("dev1", "alice", "dev1", 30*time.Minute)
	return e
}

func (e *env) token(user, device string, ttl time.Duration) string {
	now := time.Now()
	tok, err := auth.Sign(e.key, auth.Claims{Issuer: "test", Subject: user, Audience: auth.Audience, Device: device,
		IssuedAt: now.Unix(), Expires: now.Add(ttl).Unix()})
	must(e.t, err)
	return tok
}

func (e *env) newAgent(certDevice, user, tokenDevice string, ttl time.Duration) (*agent.Agent, error) {
	kp, err := tls.LoadX509KeyPair(filepath.Join(e.pkiDir, "devices", certDevice+".crt"), filepath.Join(e.pkiDir, "devices", certDevice+".key"))
	must(e.t, err)
	tok := e.token(user, tokenDevice, ttl)
	a, err := agent.New(agent.Config{
		ServerAddr: e.srv.Addr().String(),
		TLS:        &tls.Config{Certificates: []tls.Certificate{kp}, RootCAs: e.pool, ServerName: "localhost"},
		Token:      func() (string, error) { return tok, nil },
		Roots:      []agent.Root{{Path: e.rw, Writable: true}, {Path: e.ro}},
		Version:    "e2e",
		Logger:     quietLogger(),
	})
	must(e.t, err)
	ctx, cancel := context.WithTimeout(e.ctx, 10*time.Second)
	defer cancel()
	return a, a.Connect(ctx)
}

func (e *env) startAgent(certDevice, user, tokenDevice string, ttl time.Duration) *agent.Agent {
	a, err := e.newAgent(certDevice, user, tokenDevice, ttl)
	must(e.t, err)
	go a.Serve(e.ctx)
	e.t.Cleanup(a.Close)
	e.waitSession(certDevice, true)
	return a
}

func (e *env) waitSession(id string, present bool) {
	e.t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if _, ok := e.srv.Get(id); ok == present {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	e.t.Fatalf("session %s present=%v not reached", id, present)
}

// canon converts a local path to the wire form the agent registered.
func (e *env) canon(p string) string {
	real, err := filepath.EvalSymlinks(filepath.Dir(p))
	if err == nil {
		p = filepath.Join(real, filepath.Base(p))
	}
	return filepath.ToSlash(p)
}

func (e *env) req(method, client, op, path string, extra url.Values, body io.Reader, hdr map[string]string) *http.Response {
	e.t.Helper()
	q := url.Values{}
	if path != "" {
		q.Set("path", path)
	}
	for k, v := range extra {
		q[k] = v
	}
	u := e.api.URL + "/internal/v1/clients/" + client + "/" + op + "?" + q.Encode()
	r, err := http.NewRequest(method, u, body)
	must(e.t, err)
	r.Header.Set(api.TokenHeader, internalToken)
	for k, v := range hdr {
		r.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(r)
	must(e.t, err)
	return resp
}

func readAll(t *testing.T, resp *http.Response) []byte {
	t.Helper()
	defer resp.Body.Close()
	b, err := io.ReadAll(resp.Body)
	must(t, err)
	return b
}

func expectStatus(t *testing.T, resp *http.Response, want int) []byte {
	t.Helper()
	b := readAll(t, resp)
	if resp.StatusCode != want {
		t.Fatalf("status = %d, want %d; body: %s", resp.StatusCode, want, b)
	}
	return b
}

func errCode(t *testing.T, b []byte) string {
	var m map[string]string
	json.Unmarshal(b, &m)
	return m["error"]
}

func TestEndToEnd(t *testing.T) {
	e := setup(t)
	small := e.canon(filepath.Join(e.rw, "small.txt"))
	big := e.canon(filepath.Join(e.rw, "big.bin"))
	rwRoot := e.canon(e.rw + "/.")
	rwRoot = strings.TrimSuffix(rwRoot, "/.")

	t.Run("auth", func(t *testing.T) {
		r, _ := http.Get(e.api.URL + "/internal/v1/clients")
		expectStatus(t, r, 401)
		rq, _ := http.NewRequest("GET", e.api.URL+"/internal/v1/clients", nil)
		rq.Header.Set(api.TokenHeader, "wrong")
		r, _ = http.DefaultClient.Do(rq)
		expectStatus(t, r, 401)
		r, _ = http.Get(e.api.URL + "/internal/v1/healthz")
		expectStatus(t, r, 200)
	})

	t.Run("clients", func(t *testing.T) {
		rq, _ := http.NewRequest("GET", e.api.URL+"/internal/v1/clients", nil)
		rq.Header.Set(api.TokenHeader, internalToken)
		r, _ := http.DefaultClient.Do(rq)
		b := expectStatus(t, r, 200)
		if !strings.Contains(string(b), `"client_id":"dev1"`) || !strings.Contains(string(b), `"dcp_user":"alice"`) ||
			!strings.Contains(string(b), `"user_id":"tmp_user"`) {
			t.Fatalf("clients: %s", b)
		}
	})

	t.Run("unknown client", func(t *testing.T) {
		b := expectStatus(t, e.req("GET", "nope", "stat", small, nil, nil, nil), 404)
		if errCode(t, b) != "client_not_connected" {
			t.Fatalf("body %s", b)
		}
	})

	t.Run("tree", func(t *testing.T) {
		b := expectStatus(t, e.req("GET", "dev1", "tree", rwRoot, url.Values{"depth": {"2"}}, nil, nil), 200)
		s := string(b)
		for _, want := range []string{`"name":"small.txt"`, `"name":"big.bin"`, `"name":"sub"`, `"name":"nested.txt"`, `"name":"link-out"`, `"link":true`} {
			if !strings.Contains(s, want) {
				t.Errorf("tree lacks %s: %s", want, s)
			}
		}
		if strings.Contains(s, "top.txt") {
			t.Errorf("tree followed the escaping symlink: %s", s)
		}
		expectStatus(t, e.req("GET", "dev1", "tree", rwRoot, url.Values{"depth": {"9"}}, nil, nil), 400)
	})

	t.Run("stat", func(t *testing.T) {
		b := expectStatus(t, e.req("GET", "dev1", "stat", small, nil, nil, nil), 200)
		var n map[string]any
		json.Unmarshal(b, &n)
		if n["type"] != "file" || n["size"].(float64) != 21 {
			t.Fatalf("stat: %s", b)
		}
		b = expectStatus(t, e.req("GET", "dev1", "stat", rwRoot+"/missing.txt", nil, nil, nil), 404)
		if errCode(t, b) != "not_found" {
			t.Fatalf("missing: %s", b)
		}
	})

	t.Run("content small", func(t *testing.T) {
		r := e.req("GET", "dev1", "content", small, nil, nil, nil)
		b := expectStatus(t, r, 200)
		if string(b) != "hello from the agent\n" || r.Header.Get("Content-Type") != "text/plain; charset=utf-8" ||
			r.Header.Get("Accept-Ranges") != "bytes" || r.Header.Get("ETag") == "" {
			t.Fatalf("small: %q headers %v", b, r.Header)
		}
	})

	t.Run("content big", func(t *testing.T) {
		before := e.agent.RPCCount()
		b := expectStatus(t, e.req("GET", "dev1", "content", big, nil, nil, nil), 200)
		if !bytes.Equal(b, e.bigData) {
			t.Fatalf("big content mismatch (%d bytes)", len(b))
		}
		if n := e.agent.RPCCount() - before; n < 4 {
			t.Fatalf("big file used %d RPCs, want chunked transfer", n)
		}
	})

	t.Run("ranges", func(t *testing.T) {
		size := len(e.bigData)
		cases := []struct {
			hdr        string
			status     int
			start, end int
		}{
			{"bytes=100-199", 206, 100, 199},
			{"bytes=-10", 206, size - 10, size - 1},
			{"bytes=5000000-", 206, 5000000, size - 1},
			{"bytes=1000000-3999999", 206, 1000000, 3999999},
			{"bytes=0-0", 206, 0, 0},
			{fmt.Sprintf("bytes=%d-", size), 416, 0, 0},
			{"bytes=0-1,5-6", 200, 0, size - 1},
		}
		for _, c := range cases {
			r := e.req("GET", "dev1", "content", big, nil, nil, map[string]string{"Range": c.hdr})
			b := expectStatus(t, r, c.status)
			switch c.status {
			case 206:
				want := fmt.Sprintf("bytes %d-%d/%d", c.start, c.end, size)
				if r.Header.Get("Content-Range") != want || !bytes.Equal(b, e.bigData[c.start:c.end+1]) {
					t.Errorf("%s: Content-Range %q (want %q), %d bytes", c.hdr, r.Header.Get("Content-Range"), want, len(b))
				}
			case 416:
				if r.Header.Get("Content-Range") != fmt.Sprintf("bytes */%d", size) {
					t.Errorf("%s: Content-Range %q", c.hdr, r.Header.Get("Content-Range"))
				}
			case 200:
				if len(b) != size {
					t.Errorf("%s: got %d bytes", c.hdr, len(b))
				}
			}
		}
		r := e.req("GET", "dev1", "content", big, nil, nil, map[string]string{"Range": "bytes=0-9", "If-Range": `"stale"`})
		if b := expectStatus(t, r, 200); len(b) != size {
			t.Errorf("If-Range mismatch should return the full file, got %d", len(b))
		}
	})

	t.Run("head", func(t *testing.T) {
		r := e.req("HEAD", "dev1", "content", big, nil, nil, nil)
		b := expectStatus(t, r, 200)
		if len(b) != 0 || r.ContentLength != int64(len(e.bigData)) {
			t.Fatalf("HEAD: len=%d cl=%d", len(b), r.ContentLength)
		}
	})

	t.Run("directory content", func(t *testing.T) {
		b := expectStatus(t, e.req("GET", "dev1", "content", rwRoot+"/sub", nil, nil, nil), 400)
		if errCode(t, b) != "is_directory" {
			t.Fatalf("body %s", b)
		}
	})

	t.Run("path outside roots is rejected before any RPC", func(t *testing.T) {
		before := e.agent.RPCCount()
		for _, p := range []string{
			e.canon(filepath.Join(e.secret, "top.txt")),
			rwRoot + "/../secret/top.txt",
			"/etc/passwd",
			`\\server\share\x`,
		} {
			for _, op := range []string{"stat", "content", "tree"} {
				b := expectStatus(t, e.req("GET", "dev1", op, p, nil, nil, nil), 403)
				if errCode(t, b) != "path_not_allowed" {
					t.Errorf("%s %s: %s", op, p, b)
				}
			}
		}
		b := expectStatus(t, e.req("GET", "dev1", "stat", "relative/x", nil, nil, nil), 400)
		if errCode(t, b) != "invalid_path" {
			t.Errorf("relative: %s", b)
		}
		if n := e.agent.RPCCount() - before; n != 0 {
			t.Fatalf("agent received %d RPCs for rejected paths", n)
		}
	})

	t.Run("agent blocks symlink escape", func(t *testing.T) {
		b := expectStatus(t, e.req("GET", "dev1", "content", rwRoot+"/link-out/top.txt", nil, nil, nil), 403)
		if errCode(t, b) != "permission_denied" {
			t.Fatalf("body %s", b)
		}
	})

	t.Run("agent-side root check", func(t *testing.T) {
		ss, _ := e.srv.Get("dev1")
		_, err := ss.StatFile(e.ctx, e.canon(filepath.Join(e.secret, "top.txt")))
		if wire.CodeOf(err) != pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED {
			t.Fatalf("direct RPC outside roots: %v", err)
		}
		_, err = ss.StatFile(e.ctx, rwRoot+"/../secret/top.txt")
		if wire.CodeOf(err) != pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED {
			t.Fatalf("direct RPC with ..: %v", err)
		}
	})

	t.Run("file changed precondition", func(t *testing.T) {
		ss, _ := e.srv.Get("dev1")
		fi, err := ss.StatFile(e.ctx, small)
		must(t, err)
		stale := &pb.FileInfo{Size: fi.GetSize(), MtimeUnixNano: fi.GetMtimeUnixNano() - 1}
		err = ss.Pull(e.ctx, small, 0, fi.GetSize(), stale, io.Discard)
		if wire.CodeOf(err) != pb.ErrorCode_ERROR_CODE_FILE_CHANGED {
			t.Fatalf("stale precondition: %v", err)
		}
	})

	push := func(path string, data []byte, overwrite bool, sha string) *http.Response {
		q := url.Values{}
		if overwrite {
			q.Set("overwrite", "1")
		}
		h := map[string]string{}
		if sha != "" {
			h["X-Content-SHA256"] = sha
		}
		return e.req("POST", "dev1", "content", path, q, bytes.NewReader(data), h)
	}
	shaHex := func(b []byte) string { s := sha256.Sum256(b); return hex.EncodeToString(s[:]) }
	noPartFiles := func(t *testing.T) {
		t.Helper()
		deadline := time.Now().Add(3 * time.Second)
		for {
			m, _ := filepath.Glob(filepath.Join(e.rw, ".~dcp-*"))
			if len(m) == 0 {
				return
			}
			if time.Now().After(deadline) {
				t.Fatalf("leftover temp files: %v", m)
			}
			time.Sleep(50 * time.Millisecond)
		}
	}

	t.Run("push small", func(t *testing.T) {
		data := []byte("uploaded via the internal API")
		b := expectStatus(t, push(rwRoot+"/up-small.txt", data, false, shaHex(data)), 201)
		got, err := os.ReadFile(filepath.Join(e.rw, "up-small.txt"))
		must(t, err)
		if !bytes.Equal(got, data) || !strings.Contains(string(b), shaHex(data)) {
			t.Fatalf("push small: %q / %s", got, b)
		}
		noPartFiles(t)
	})

	t.Run("push big", func(t *testing.T) {
		data := randBytes(7<<20 + 77)
		before := e.agent.RPCCount()
		b := expectStatus(t, push(rwRoot+"/up-big.bin", data, false, ""), 201)
		got, err := os.ReadFile(filepath.Join(e.rw, "up-big.bin"))
		must(t, err)
		if !bytes.Equal(got, data) || !strings.Contains(string(b), shaHex(data)) {
			t.Fatalf("push big mismatch: %s", b)
		}
		if n := e.agent.RPCCount() - before; n < 4 {
			t.Fatalf("big push used %d RPCs", n)
		}
		noPartFiles(t)
	})

	t.Run("push overwrite rules", func(t *testing.T) {
		b := expectStatus(t, push(rwRoot+"/up-small.txt", []byte("x"), false, ""), 409)
		if errCode(t, b) != "already_exists" {
			t.Fatalf("body %s", b)
		}
		expectStatus(t, push(rwRoot+"/up-small.txt", []byte("replaced"), true, ""), 201)
		got, _ := os.ReadFile(filepath.Join(e.rw, "up-small.txt"))
		if string(got) != "replaced" {
			t.Fatalf("overwrite: %q", got)
		}
		big := randBytes(2<<20 + 5)
		expectStatus(t, push(rwRoot+"/up-big.bin", big, true, shaHex(big)), 201)
		got, _ = os.ReadFile(filepath.Join(e.rw, "up-big.bin"))
		if !bytes.Equal(got, big) {
			t.Fatal("big overwrite mismatch")
		}
		noPartFiles(t)
	})

	t.Run("push checksum mismatch", func(t *testing.T) {
		wrong := strings.Repeat("ab", 32)
		b := expectStatus(t, push(rwRoot+"/bad-small.txt", []byte("data"), false, wrong), 422)
		if errCode(t, b) != "checksum_mismatch" {
			t.Fatalf("body %s", b)
		}
		expectStatus(t, push(rwRoot+"/bad-big.bin", randBytes(3<<20), false, wrong), 422)
		for _, f := range []string{"bad-small.txt", "bad-big.bin"} {
			if _, err := os.Stat(filepath.Join(e.rw, f)); !errors.Is(err, os.ErrNotExist) {
				t.Errorf("%s exists after checksum failure", f)
			}
		}
		noPartFiles(t)
	})

	t.Run("push rejections", func(t *testing.T) {
		b := expectStatus(t, push(e.canon(filepath.Join(e.ro, "x.txt")), []byte("x"), false, ""), 403)
		if errCode(t, b) != "root_read_only" {
			t.Errorf("read-only root: %s", b)
		}
		b = expectStatus(t, push(e.canon(filepath.Join(e.secret, "x.txt")), []byte("x"), false, ""), 403)
		if errCode(t, b) != "path_not_allowed" {
			t.Errorf("outside: %s", b)
		}
		b = expectStatus(t, push(rwRoot+"/sub", []byte("x"), true, ""), 400)
		if errCode(t, b) != "is_directory" {
			t.Errorf("dir target: %s", b)
		}
		b = expectStatus(t, push(rwRoot+"/nope/x.txt", []byte("x"), false, ""), 404)
		if errCode(t, b) != "not_found" {
			t.Errorf("missing parent: %s", b)
		}
		b = expectStatus(t, push(rwRoot+"/link-out/x.txt", []byte("x"), false, ""), 403)
		if errCode(t, b) != "permission_denied" {
			t.Errorf("symlink escape on write: %s", b)
		}
		if _, err := os.Stat(filepath.Join(e.secret, "x.txt")); err == nil {
			t.Error("write escaped through the symlink")
		}
		expectStatus(t, push(rwRoot, []byte("x"), true, ""), 400)
		// chunked request without Content-Length
		rq, _ := http.NewRequest("POST", e.api.URL+"/internal/v1/clients/dev1/content?path="+url.QueryEscape(rwRoot+"/c.txt"),
			io.NopCloser(strings.NewReader("abc")))
		rq.Header.Set(api.TokenHeader, internalToken)
		rq.ContentLength = -1
		r, err := http.DefaultClient.Do(rq)
		must(t, err)
		expectStatus(t, r, 411)
		noPartFiles(t)
	})

	t.Run("chunk size adapts", func(t *testing.T) {
		ss, _ := e.srv.Get("dev1")
		st := ss.Stats()
		if st["pull_chunk_size"].(int) <= chunk.Initial {
			t.Errorf("pull chunk size did not grow on loopback: %v", st)
		}
		t.Logf("stats: %v", st)
	})

	t.Run("server info in HelloAck and on request", func(t *testing.T) {
		si := e.agent.HelloAck().GetServer()
		if si.GetVersion() == "" || si.GetProtocolVersion() != wire.ProtocolVersion || si.GetSpeedTestMaxMs() != 1000 ||
			si.GetSpeedTestMaxStreams() != 4 || !strings.HasPrefix(si.GetQuicVersion(), "v0.") || si.GetOsArch() == "" {
			t.Fatalf("HelloAck server info: %+v", si)
		}
		ctx, cancel := context.WithTimeout(e.ctx, 5*time.Second)
		defer cancel()
		i, err := e.agent.RequestInfo(ctx)
		must(t, err)
		if d := time.Since(time.Unix(0, i.GetServerTimeUnixNano())); d < -5*time.Second || d > 5*time.Second || i.GetStartedUnix() == 0 {
			t.Fatalf("info request: %+v", i)
		}
	})

	t.Run("version API", func(t *testing.T) {
		rq, _ := http.NewRequest("GET", e.api.URL+"/internal/v1/version", nil)
		rq.Header.Set(api.TokenHeader, internalToken)
		r, _ := http.DefaultClient.Do(rq)
		b := expectStatus(t, r, 200)
		if !strings.Contains(string(b), `"quic_go_version":"v0.`) || !strings.Contains(string(b), `"max_streams":4`) {
			t.Fatalf("version: %s", b)
		}
		r, _ = http.Get(e.api.URL + "/internal/v1/version")
		expectStatus(t, r, 401)
	})

	t.Run("speed test", func(t *testing.T) {
		down := e.agent.SpeedTest(e.ctx, pb.SpeedTestDirection_SPEED_TEST_DIRECTION_DOWNLOAD, 2, 300*time.Millisecond)
		up := e.agent.SpeedTest(e.ctx, pb.SpeedTestDirection_SPEED_TEST_DIRECTION_UPLOAD, 2, 300*time.Millisecond)
		if len(down.Errors) != 0 || len(up.Errors) != 0 || down.Bytes == 0 || up.Bytes == 0 {
			t.Fatalf("down %+v up %+v", down, up)
		}
		t.Logf("loopback: download %.0f Mbit/s, upload %.0f Mbit/s", down.Mbps(), up.Mbps())
	})

	t.Run("speed test duration is capped", func(t *testing.T) {
		start := time.Now()
		r := e.agent.SpeedTest(e.ctx, pb.SpeedTestDirection_SPEED_TEST_DIRECTION_DOWNLOAD, 1, 30*time.Second)
		if len(r.Errors) != 0 || time.Since(start) > 4*time.Second {
			t.Fatalf("capped download took %v: %+v", time.Since(start), r)
		}
	})

	t.Run("speed test stream limit", func(t *testing.T) {
		r := e.agent.SpeedTest(e.ctx, pb.SpeedTestDirection_SPEED_TEST_DIRECTION_DOWNLOAD, 8, 500*time.Millisecond)
		if len(r.Errors) == 0 || r.Bytes == 0 {
			t.Fatalf("expected some streams to be refused: %+v", r)
		}
		for _, err := range r.Errors {
			if wire.CodeOf(err) != pb.ErrorCode_ERROR_CODE_RESOURCE_EXHAUSTED {
				t.Fatalf("unexpected error: %v", err)
			}
		}
	})

	// ---- multi-user: platform sign-in, per-user data dirs, sync ----

	userDir := func(uid string) string {
		return filepath.Join(e.dataRoot, "users", uid, "connectors_data", "desktop_client_data")
	}
	readRecord := func(t *testing.T, uid, client string) *datastore.ClientRecord {
		t.Helper()
		b, err := os.ReadFile(filepath.Join(userDir(uid), client, "client.json"))
		must(t, err)
		var rec datastore.ClientRecord
		must(t, json.Unmarshal(b, &rec))
		return &rec
	}
	login := func(t *testing.T, email, pw string) *platform.LoginResult {
		t.Helper()
		r, err := platform.New(e.mockURL).Login(e.ctx, email, pw)
		must(t, err)
		return r
	}

	t.Run("not signed in: tmp_user data dir", func(t *testing.T) {
		b := e.agent.HelloAck().GetBinding()
		if b.GetUserId() != datastore.TmpUser || b.GetVerified() || b.GetDataDir() != filepath.Join(userDir("tmp_user"), "dev1") {
			t.Fatalf("binding %+v", b)
		}
		rec := readRecord(t, "tmp_user", "dev1")
		if !rec.Online || rec.ClientID != "dev1" || len(rec.Roots) != 2 {
			t.Fatalf("record %+v", rec)
		}
		act, _ := os.ReadFile(filepath.Join(userDir("tmp_user"), "dev1", "activity.jsonl"))
		if !strings.Contains(string(act), `"event":"connect"`) || !strings.Contains(string(act), `"event":"pull"`) {
			t.Fatalf("activity log: %s", act)
		}
	})

	t.Run("sign in binds the client to the verified user", func(t *testing.T) {
		lr := login(t, "alice@example.com", "alice-pw")
		b, err := e.agent.SignIn(e.ctx, &pb.PlatformAuth{UserId: lr.User.ID, AccessToken: lr.AccessToken, Email: "alice@example.com"})
		must(t, err)
		if b.GetUserId() != aliceUID || !b.GetVerified() || b.GetDisplayName() != "Alice" || b.GetDataDir() != filepath.Join(userDir(aliceUID), "dev1") {
			t.Fatalf("binding %+v", b)
		}
		if rec := readRecord(t, aliceUID, "dev1"); !rec.Online || !rec.UserVerified || rec.Email != "alice@example.com" {
			t.Fatalf("alice record %+v", rec)
		}
		if rec := readRecord(t, "tmp_user", "dev1"); rec.Online {
			t.Fatalf("tmp_user record still online: %+v", rec)
		}
	})

	t.Run("claiming another user's id is refused", func(t *testing.T) {
		lr := login(t, "alice@example.com", "alice-pw")
		b, err := e.agent.SignIn(e.ctx, &pb.PlatformAuth{UserId: bobUID, AccessToken: lr.AccessToken})
		must(t, err)
		if b.GetUserId() != datastore.TmpUser || !strings.Contains(b.GetNote(), "another user") {
			t.Fatalf("binding %+v", b)
		}
		if _, err := os.Stat(userDir(bobUID)); err == nil {
			t.Fatal("a directory was created for the impersonated user")
		}
		b, err = e.agent.SignIn(e.ctx, &pb.PlatformAuth{UserId: aliceUID, AccessToken: "forged-token"})
		must(t, err)
		if b.GetUserId() != datastore.TmpUser {
			t.Fatalf("forged token accepted: %+v", b)
		}
		lr = login(t, "alice@example.com", "alice-pw")
		b, err = e.agent.SignIn(e.ctx, &pb.PlatformAuth{UserId: aliceUID, AccessToken: lr.AccessToken})
		if err != nil || b.GetUserId() != aliceUID {
			t.Fatalf("re-sign-in: %+v %v", b, err)
		}
	})

	t.Run("API scoped to the owning user", func(t *testing.T) {
		b := expectStatus(t, e.req("GET", "dev1", "stat", small, nil, nil, map[string]string{api.OnBehalfOfHeader: bobUID}), 403)
		if errCode(t, b) != "client_not_owned" {
			t.Fatalf("body %s", b)
		}
		expectStatus(t, e.req("GET", "dev1", "stat", small, nil, nil, map[string]string{api.OnBehalfOfHeader: aliceUID}), 200)
		get := func(path string, hdr map[string]string) (int, []byte) {
			rq, _ := http.NewRequest("GET", e.api.URL+path, nil)
			rq.Header.Set(api.TokenHeader, internalToken)
			for k, v := range hdr {
				rq.Header.Set(k, v)
			}
			r, err := http.DefaultClient.Do(rq)
			must(t, err)
			return r.StatusCode, readAll(t, r)
		}
		code, body := get("/internal/v1/users/"+aliceUID+"/clients", nil)
		if code != 200 || !strings.Contains(string(body), `"client_id":"dev1"`) || !strings.Contains(string(body), `"online":true`) {
			t.Fatalf("user clients: %d %s", code, body)
		}
		code, body = get("/internal/v1/users/"+datastore.TmpUser+"/clients", nil)
		if code != 200 || !strings.Contains(string(body), `"online":false`) {
			t.Fatalf("tmp_user clients (offline record expected): %d %s", code, body)
		}
		code, _ = get("/internal/v1/users/"+aliceUID+"/clients", map[string]string{api.OnBehalfOfHeader: bobUID})
		if code != 403 {
			t.Fatalf("listing another user's clients: %d", code)
		}
		code, _ = get("/internal/v1/users/..%2Fetc/clients", nil)
		if code != 400 && code != 404 {
			t.Fatalf("bad user id: %d", code)
		}
		code, body = get("/internal/v1/clients?user_id="+bobUID, nil)
		if code != 200 || strings.Contains(string(body), "dev1") {
			t.Fatalf("filter by user: %d %s", code, body)
		}
	})

	t.Run("sync copies client files into the user's data dir", func(t *testing.T) {
		b := expectStatus(t, e.req("POST", "dev1", "sync", rwRoot, url.Values{"recursive": {"1"}}, nil, nil), 200)
		var res struct {
			Synced, Skipped, Failed int
			DataDir                 string `json:"data_dir"`
		}
		must(t, json.Unmarshal(b, &res))
		if res.Synced < 4 || res.Failed != 0 || res.DataDir != filepath.Join(userDir(aliceUID), "dev1") {
			t.Fatalf("sync: %s", b)
		}
		mirror := filepath.Join(userDir(aliceUID), "dev1", "files", filepath.FromSlash(strings.TrimPrefix(rwRoot, "/")))
		got, err := os.ReadFile(filepath.Join(mirror, "big.bin"))
		if err != nil || !bytes.Equal(got, e.bigData) {
			t.Fatalf("synced big.bin: %v", err)
		}
		if _, err := os.ReadFile(filepath.Join(mirror, "sub", "nested.txt")); err != nil {
			t.Fatalf("nested file not synced: %v", err)
		}
		if strings.Contains(string(b), "top.txt") {
			t.Fatal("sync followed the symlink out of the root")
		}
		b = expectStatus(t, e.req("POST", "dev1", "sync", rwRoot, url.Values{"recursive": {"1"}}, nil, nil), 200)
		must(t, json.Unmarshal(b, &res))
		if res.Synced != 0 || res.Skipped < 4 {
			t.Fatalf("second sync should skip unchanged files: %s", b)
		}
		b = expectStatus(t, e.req("POST", "dev1", "sync", rwRoot, nil, nil, nil), 400)
		if errCode(t, b) != "is_directory" {
			t.Fatalf("directory without recursive: %s", b)
		}
		expectStatus(t, e.req("POST", "dev1", "sync", e.canon(filepath.Join(e.secret, "top.txt")), nil, nil, nil), 403)
		b = expectStatus(t, e.req("GET", "dev1", "datadir", "", nil, nil, nil), 200)
		if !strings.Contains(string(b), `"synced_files":`) || !strings.Contains(string(b), aliceUID) {
			t.Fatalf("datadir: %s", b)
		}
		act, _ := os.ReadFile(filepath.Join(userDir(aliceUID), "dev1", "activity.jsonl"))
		if !strings.Contains(string(act), `"event":"sync"`) || !strings.Contains(string(act), `"event":"signin"`) {
			t.Fatalf("activity: %s", act)
		}
	})

	t.Run("sign out returns to tmp_user", func(t *testing.T) {
		b, err := e.agent.SignIn(e.ctx, nil)
		must(t, err)
		if b.GetUserId() != datastore.TmpUser {
			t.Fatalf("binding %+v", b)
		}
		if rec := readRecord(t, aliceUID, "dev1"); rec.Online {
			t.Fatalf("alice record still online after sign-out")
		}
	})

	t.Run("signed-in hello, two users side by side", func(t *testing.T) {
		lr := login(t, "bob@example.com", "bob-pw")
		kp, err := tls.LoadX509KeyPair(filepath.Join(e.pkiDir, "devices", "dev3.crt"), filepath.Join(e.pkiDir, "devices", "dev3.key"))
		must(t, err)
		tok := e.token("bob-dcp", "dev3", 30*time.Minute)
		a, err := agent.New(agent.Config{
			ServerAddr: e.srv.Addr().String(),
			TLS:        &tls.Config{Certificates: []tls.Certificate{kp}, RootCAs: e.pool, ServerName: "localhost"},
			Token:      func() (string, error) { return tok, nil },
			Platform: func() *pb.PlatformAuth {
				return &pb.PlatformAuth{UserId: lr.User.ID, AccessToken: lr.AccessToken}
			},
			Roots: []agent.Root{{Path: e.ro}}, Version: "e2e", Logger: quietLogger(),
		})
		must(t, err)
		ctx, cancel := context.WithTimeout(e.ctx, 10*time.Second)
		defer cancel()
		must(t, a.Connect(ctx))
		go a.Serve(e.ctx)
		defer a.Close()
		if b := a.HelloAck().GetBinding(); b.GetUserId() != bobUID || !b.GetVerified() {
			t.Fatalf("bob binding %+v", b)
		}
		e.waitSession("dev3", true)
		if rec := readRecord(t, bobUID, "dev3"); !rec.Online {
			t.Fatalf("bob record %+v", rec)
		}
		ss1, _ := e.srv.Get("dev1")
		ss3, _ := e.srv.Get("dev3")
		if ss1.Binding().UserID == ss3.Binding().UserID {
			t.Fatal("two users share a binding")
		}
	})

	t.Run("reauth", func(t *testing.T) {
		ss, _ := e.srv.Get("dev1")
		old := ss.TokenExpires()
		time.Sleep(1100 * time.Millisecond)
		exp, err := e.agent.Reauth(e.ctx, e.token("alice", "dev1", 50*time.Minute))
		must(t, err)
		if !exp.After(old) || !ss.TokenExpires().Equal(exp) {
			t.Fatalf("reauth: old %v new %v session %v", old, exp, ss.TokenExpires())
		}
		_, err = e.agent.Reauth(e.ctx, e.token("mallory", "dev1", 50*time.Minute))
		if wire.CodeOf(err) != pb.ErrorCode_ERROR_CODE_UNAUTHENTICATED {
			t.Fatalf("reauth as other user: %v", err)
		}
	})

	t.Run("token bound to another device", func(t *testing.T) {
		_, err := e.newAgent("dev2", "alice", "dev1", time.Minute)
		if err == nil || !strings.Contains(err.Error(), "bound to device") {
			t.Fatalf("connect with foreign token: %v", err)
		}
	})

	t.Run("token expiry closes the session", func(t *testing.T) {
		e.startAgent("dev2", "bob", "dev2", 2*time.Second)
		e.waitSession("dev2", true)
		time.Sleep(3 * time.Second)
		e.waitSession("dev2", false)
	})

	t.Run("new connection replaces old session", func(t *testing.T) {
		old, _ := e.srv.Get("dev1")
		a := e.startAgent("dev1", "alice", "dev1", 10*time.Minute)
		ss, _ := e.srv.Get("dev1")
		if ss == old {
			t.Fatal("session not replaced")
		}
		e.agent = a
		b := expectStatus(t, e.req("GET", "dev1", "content", small, nil, nil, nil), 200)
		if string(b) != "hello from the agent\n" {
			t.Fatalf("after replace: %q", b)
		}
	})
}
