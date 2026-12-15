// Command dc-testagent is a Linux test agent that speaks the same protocol as
// the Windows AgentConnector. Use it to exercise the server without Windows.
package main

import (
	"context"
	"crypto/tls"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"desktopconnector/internal/agent"
	"desktopconnector/internal/pb"
	"desktopconnector/internal/pki"
	"desktopconnector/internal/platform"
)

type rootFlags []agent.Root

func (r *rootFlags) String() string { return fmt.Sprint(*r) }
func (r *rootFlags) Set(v string) error {
	writable := false
	if p, ok := strings.CutSuffix(v, ":rw"); ok {
		v, writable = p, true
	} else if p, ok := strings.CutSuffix(v, ":ro"); ok {
		v = p
	}
	*r = append(*r, agent.Root{Path: v, Writable: writable})
	return nil
}

func main() {
	server := flag.String("server", "127.0.0.1:443", "server UDP address")
	serverName := flag.String("server-name", "", "expected server certificate name (default: host of -server)")
	ca := flag.String("ca", "pki/ca.crt", "CA certificate")
	cert := flag.String("cert", "", "device certificate")
	key := flag.String("key", "", "device key")
	tokenFile := flag.String("token-file", "", "file with a DCP JWT (optional; re-read on reconnect)")
	platformURL := flag.String("platform-url", platform.DefaultBaseURL, "AgentService base URL for -email sign-in")
	email := flag.String("email", "", "sign in to the platform with this email (password from -password-file)")
	passwordFile := flag.String("password-file", "", "file holding the platform password")
	var roots rootFlags
	flag.Var(&roots, "root", "shared directory, suffix :rw for writable (repeatable)")
	flag.Parse()

	log := slog.New(slog.NewTextHandler(os.Stderr, nil))
	pool, err := pki.LoadPool(*ca)
	if err != nil {
		log.Error("ca", "err", err)
		os.Exit(1)
	}
	kp, err := tls.LoadX509KeyPair(*cert, *key)
	if err != nil {
		log.Error("device certificate", "err", err)
		os.Exit(1)
	}
	name := *serverName
	if name == "" {
		name = strings.Split(*server, ":")[0]
	}
	cfg := agent.Config{
		ServerAddr: *server,
		TLS:        &tls.Config{Certificates: []tls.Certificate{kp}, RootCAs: pool, ServerName: name},
		Roots:      roots, Version: "dc-testagent/0.3", Logger: log,
	}
	if *tokenFile != "" {
		cfg.Token = func() (string, error) {
			b, err := os.ReadFile(*tokenFile)
			return strings.TrimSpace(string(b)), err
		}
	}
	if *email != "" {
		pw, err := os.ReadFile(*passwordFile)
		if err != nil {
			log.Error("password file", "err", err)
			os.Exit(1)
		}
		pv := platform.New(*platformURL)
		cfg.Platform = func() *pb.PlatformAuth {
			// Sign in on every (re)connect: access tokens are short-lived.
			lr, err := pv.Login(context.Background(), *email, strings.TrimSpace(string(pw)))
			if err != nil {
				log.Warn("platform sign-in failed; connecting as tmp_user", "err", err)
				return nil
			}
			return &pb.PlatformAuth{UserId: lr.User.ID, AccessToken: lr.AccessToken, Email: lr.User.Email, DisplayName: lr.User.DisplayName}
		}
	}
	a, err := agent.New(cfg)
	if err != nil {
		log.Error("agent", "err", err)
		os.Exit(1)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	backoff := time.Second
	for ctx.Err() == nil {
		if err := a.Connect(ctx); err != nil {
			log.Warn("connect failed", "err", err, "retry_in", backoff)
		} else {
			backoff = time.Second
			err := a.Serve(ctx)
			log.Info("disconnected", "cause", err)
		}
		select {
		case <-ctx.Done():
		case <-time.After(backoff):
		}
		backoff = min(backoff*2, time.Minute)
	}
}
