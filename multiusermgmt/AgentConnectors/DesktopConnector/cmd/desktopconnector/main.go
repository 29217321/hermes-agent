// Command desktopconnector is the DesktopConnector server: a QUIC tunnel
// endpoint for Windows agents plus an internal REST API that proxies file
// access for the (Python) web service. It also contains the PKI and token
// tooling needed to run a deployment.
package main

import (
	"context"
	"crypto/rand"
	"crypto/tls"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"desktopconnector/internal/api"
	"desktopconnector/internal/auth"
	"desktopconnector/internal/datastore"
	"desktopconnector/internal/pki"
	"desktopconnector/internal/platform"
	"desktopconnector/internal/tunnel"
	"desktopconnector/internal/version"
)

func usage() {
	fmt.Fprintf(os.Stderr, `desktopconnector %s

Usage:
  desktopconnector serve [flags]                  run the server
  desktopconnector pki init   -dir D [-cn NAME]   create the CA
  desktopconnector pki server -dir D -dns a,b -ip x,y
  desktopconnector pki device -dir D -id DEVICE_ID
  desktopconnector token keygen -dir D            create the JWT signing key pair
  desktopconnector token issue -key F -user U -device ID [-ttl 1h]
  desktopconnector internal-token -out F          create the X-Internal-Token secret
  desktopconnector version

Run "desktopconnector <command> -h" for flags.
`, version.Version)
}

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "serve":
		err = cmdServe(os.Args[2:])
	case "pki":
		err = cmdPKI(os.Args[2:])
	case "token":
		err = cmdToken(os.Args[2:])
	case "internal-token":
		err = cmdInternalToken(os.Args[2:])
	case "version", "-v", "--version":
		fmt.Print(version.String())
	case "-h", "--help", "help":
		usage()
	default:
		usage()
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}

func newLogger(level, format string) *slog.Logger {
	var lv slog.Level
	if err := lv.UnmarshalText([]byte(level)); err != nil {
		lv = slog.LevelInfo
	}
	opts := &slog.HandlerOptions{Level: lv}
	if format == "json" {
		return slog.New(slog.NewJSONHandler(os.Stderr, opts))
	}
	return slog.New(slog.NewTextHandler(os.Stderr, opts))
}

// checkInternalAddr refuses to expose the internal API on a public address.
func checkInternalAddr(addr string) error {
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return err
	}
	if host == "" {
		return errors.New("internal API address must name an interface (e.g. 127.0.0.1:8780 or 10.0.0.5:8780), not all interfaces")
	}
	ips := []net.IP{net.ParseIP(host)}
	if ips[0] == nil {
		addrs, err := net.LookupIP(host)
		if err != nil {
			return err
		}
		ips = addrs
	}
	_, cgnat, _ := net.ParseCIDR("100.64.0.0/10")
	for _, ip := range ips {
		if ip.IsUnspecified() {
			return errors.New("internal API must not listen on all interfaces")
		}
		if !(ip.IsLoopback() || ip.IsPrivate() || cgnat.Contains(ip)) {
			return fmt.Errorf("internal API address %s is not loopback or private", ip)
		}
	}
	return nil
}

func readSecret(path string) (string, error) {
	fi, err := os.Stat(path)
	if err != nil {
		return "", err
	}
	if fi.Mode().Perm()&0o077 != 0 {
		return "", fmt.Errorf("%s must not be readable by group/others (chmod 600)", path)
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(b)), nil
}

func cmdServe(args []string) error {
	fs := flag.NewFlagSet("serve", flag.ExitOnError)
	listen := fs.String("listen", ":443", "UDP address for the QUIC tunnel")
	certFile := fs.String("cert", "pki/server.crt", "server certificate (PEM)")
	keyFile := fs.String("key", "pki/server.key", "server private key (PEM)")
	clientCA := fs.String("client-ca", "pki/ca.crt", "CA that issues device certificates (PEM)")
	revoked := fs.String("revoked", "", "file of revoked device ids / serial numbers (optional)")
	jwtPub := fs.String("jwt-pubkey", "", "public key that verifies DCP tokens (PEM); empty = DCP tokens not used")
	platformURL := fs.String("platform-url", platform.DefaultBaseURL, "AgentService base URL used to verify client sign-ins")
	platformTrust := fs.Bool("platform-trust-client", false, "TESTING ONLY: accept the user id a client claims without asking the platform")
	dataRoot := fs.String("data-root", "", "AGENT_DATA_ROOT override (default: $AGENT_DATA_ROOT, then -env-file)")
	envFile := fs.String("env-file", datastore.DefaultEnvFile, "dotenv file read for AGENT_DATA_ROOT when the environment variable is not set")
	maxClients := fs.Int("max-clients", 1000, "max concurrent client sessions (0 = unlimited)")
	syncMaxFiles := fs.Int("sync-max-files", 10000, "max files per sync request")
	syncMaxBytes := fs.Int64("sync-max-bytes", 10<<30, "max bytes per sync request")
	jwtIssuer := fs.String("jwt-issuer", "desktopconnector", "required token issuer (empty = any)")
	jwtMaxTTL := fs.Duration("jwt-max-ttl", 12*time.Hour, "maximum accepted token lifetime")
	internalListen := fs.String("internal-listen", "127.0.0.1:8780", "TCP address of the internal REST API (loopback/private only)")
	internalTokenFile := fs.String("internal-token-file", "internal.token", "file holding the X-Internal-Token secret (mode 600)")
	allowAny := fs.Bool("internal-allow-any-address", false, "skip the loopback/private address check (not recommended)")
	parallel := fs.Int("parallel", 4, "parallel chunk streams per transfer")
	maxStreams := fs.Int("max-streams", 64, "max concurrent streams per client")
	maxUpload := fs.Int64("max-upload", 10<<30, "max upload size in bytes (0 = unlimited)")
	speedMax := fs.Duration("speedtest-max-duration", 10*time.Second, "longest speed-test stream (0 disables the connectivity test)")
	speedStreams := fs.Int("speedtest-streams", 8, "max concurrent speed-test streams per client")
	logLevel := fs.String("log-level", "info", "debug, info, warn, error")
	logFormat := fs.String("log-format", "text", "text or json")
	fs.Parse(args)

	log := newLogger(*logLevel, *logFormat)
	slog.SetDefault(log)
	if !*allowAny {
		if err := checkInternalAddr(*internalListen); err != nil {
			return err
		}
	}
	token, err := readSecret(*internalTokenFile)
	if err != nil {
		return fmt.Errorf("internal token: %w", err)
	}
	cert, err := tls.LoadX509KeyPair(*certFile, *keyFile)
	if err != nil {
		return fmt.Errorf("server certificate: %w", err)
	}
	pool, err := pki.LoadPool(*clientCA)
	if err != nil {
		return fmt.Errorf("client CA: %w", err)
	}
	var dcp *auth.Verifier
	if *jwtPub != "" {
		pub, err := auth.LoadPublicKey(*jwtPub)
		if err != nil {
			return fmt.Errorf("jwt public key: %w", err)
		}
		dcp = &auth.Verifier{Key: pub, Issuer: *jwtIssuer, MaxTTL: *jwtMaxTTL, Skew: time.Minute}
	}
	root, rootSource, err := datastore.ResolveRoot(*dataRoot, *envFile)
	if err != nil {
		return err
	}
	store, err := datastore.Open(root, rootSource)
	if err != nil {
		return fmt.Errorf("data root %s: %w", root, err)
	}
	pv := platform.New(*platformURL)
	pv.Trust = *platformTrust
	if pv.Trust {
		log.Warn("platform verification DISABLED: clients' claimed user ids are trusted (testing only)")
	}
	log.Info("client data", "root", root, "from", rootSource, "layout", root+"/users/<UserID>/connectors_data/desktop_client_data/<client_id>",
		"platform", *platformURL, "dcp_tokens", dcp != nil)
	srv, err := tunnel.NewServer(tunnel.Config{
		ListenAddr:           *listen,
		TLS:                  &tls.Config{Certificates: []tls.Certificate{cert}, ClientCAs: pool},
		Verifier:             dcp,
		Platform:             pv,
		Store:                store,
		MaxClients:           *maxClients,
		Parallel:             *parallel,
		MaxStreamsPerSession: *maxStreams,
		RevokedFile:          *revoked,
		SpeedTestMaxDuration: *speedMax,
		SpeedTestStreams:     *speedStreams,
		Logger:               log,
	})
	if err != nil {
		return err
	}
	h, err := api.New(srv, api.Options{Token: token, MaxUpload: *maxUpload, SyncMaxFiles: *syncMaxFiles,
		SyncMaxBytes: *syncMaxBytes, Logger: log})
	if err != nil {
		return err
	}
	if err := srv.Listen(); err != nil {
		return fmt.Errorf("tunnel listen: %w", err)
	}
	ln, err := net.Listen("tcp", *internalListen)
	if err != nil {
		return fmt.Errorf("internal API listen: %w", err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	hs := &http.Server{Handler: h, ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 2 * time.Minute}
	go func() {
		log.Info("internal API listening", "addr", ln.Addr().String())
		if err := hs.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("internal API stopped", "err", err)
			stop()
		}
	}()
	log.Info("desktopconnector starting", "version", version.Version, "commit", version.Commit, "built", version.BuildTime,
		"go", runtime.Version(), "quic_go", version.QuicVersion(), "static", version.Static())
	err = srv.Serve(ctx)
	sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	hs.Shutdown(sctx)
	log.Info("stopped")
	return err
}

func splitList(s string) []string {
	var out []string
	for _, p := range strings.Split(s, ",") {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}

func cmdPKI(args []string) error {
	if len(args) < 1 {
		return errors.New("pki: expected init, server or device")
	}
	fs := flag.NewFlagSet("pki "+args[0], flag.ExitOnError)
	dir := fs.String("dir", "pki", "PKI directory")
	days := fs.Int("days", 0, "validity in days (default: CA 3650, server 397, device 365)")
	cn := fs.String("cn", "DesktopConnector CA", "CA common name (init)")
	dns := fs.String("dns", "", "server DNS names, comma separated (server)")
	ips := fs.String("ip", "", "server IP addresses, comma separated (server)")
	id := fs.String("id", "", "device id (device)")
	fs.Parse(args[1:])
	validity := func(def int) time.Duration {
		if *days > 0 {
			def = *days
		}
		return time.Duration(def) * 24 * time.Hour
	}
	switch args[0] {
	case "init":
		if err := pki.InitCA(*dir, *cn, validity(3650)); err != nil {
			return err
		}
		fmt.Println("created", filepath.Join(*dir, "ca.crt"), "and", filepath.Join(*dir, "ca.key"))
	case "server":
		var ipList []net.IP
		for _, s := range splitList(*ips) {
			ip := net.ParseIP(s)
			if ip == nil {
				return fmt.Errorf("bad IP %q", s)
			}
			ipList = append(ipList, ip)
		}
		if err := pki.IssueServer(*dir, splitList(*dns), ipList, validity(397)); err != nil {
			return err
		}
		fmt.Println("created", filepath.Join(*dir, "server.crt"), "and", filepath.Join(*dir, "server.key"))
	case "device":
		if err := pki.IssueDevice(*dir, *id, validity(365)); err != nil {
			return err
		}
		fmt.Println("created", filepath.Join(*dir, "devices", *id+".crt"), "and", filepath.Join(*dir, "devices", *id+".key"))
	default:
		return fmt.Errorf("pki: unknown subcommand %q", args[0])
	}
	return nil
}

func cmdToken(args []string) error {
	if len(args) < 1 {
		return errors.New("token: expected keygen or issue")
	}
	fs := flag.NewFlagSet("token "+args[0], flag.ExitOnError)
	dir := fs.String("dir", "jwt", "output directory (keygen)")
	keyFile := fs.String("key", "jwt/jwt-signing.key", "signing key (issue)")
	user := fs.String("user", "", "user name / subject (issue)")
	device := fs.String("device", "", "device id the token is bound to (issue)")
	ttl := fs.Duration("ttl", time.Hour, "token lifetime (issue)")
	issuer := fs.String("issuer", "desktopconnector", "issuer (issue)")
	fs.Parse(args[1:])
	switch args[0] {
	case "keygen":
		if err := os.MkdirAll(*dir, 0o700); err != nil {
			return err
		}
		key, err := auth.GenerateKey()
		if err != nil {
			return err
		}
		priv, pub := filepath.Join(*dir, "jwt-signing.key"), filepath.Join(*dir, "jwt-signing.pub")
		if err := auth.WriteKeyPair(key, priv, pub); err != nil {
			return err
		}
		fmt.Println("created", priv, "and", pub)
	case "issue":
		if *user == "" || !pki.ValidDeviceID(*device) {
			return errors.New("token issue: -user and a valid -device are required")
		}
		key, err := auth.LoadPrivateKey(*keyFile)
		if err != nil {
			return err
		}
		now := time.Now()
		var jti [8]byte
		rand.Read(jti[:])
		tok, err := auth.Sign(key, auth.Claims{Issuer: *issuer, Subject: *user, Audience: auth.Audience, Device: *device,
			IssuedAt: now.Unix(), NotBefore: now.Unix(), Expires: now.Add(*ttl).Unix(), ID: hex.EncodeToString(jti[:])})
		if err != nil {
			return err
		}
		fmt.Println(tok)
	default:
		return fmt.Errorf("token: unknown subcommand %q", args[0])
	}
	return nil
}

func cmdInternalToken(args []string) error {
	fs := flag.NewFlagSet("internal-token", flag.ExitOnError)
	out := fs.String("out", "internal.token", "output file")
	fs.Parse(args)
	var b [32]byte
	if _, err := rand.Read(b[:]); err != nil {
		return err
	}
	f, err := os.OpenFile(*out, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	if _, err := f.WriteString(hex.EncodeToString(b[:]) + "\n"); err != nil {
		f.Close()
		return err
	}
	fmt.Println("created", *out)
	return f.Close()
}
