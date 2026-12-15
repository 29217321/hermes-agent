// Package datastore keeps the data of each desktop client on the server, per
// platform user:
//
//	<AGENT_DATA_ROOT>/users/<UserID>/connectors_data/desktop_client_data/
//	    <client_id>/client.json      device and session record
//	    <client_id>/activity.jsonl   connect/sign-in/transfer log (JSON lines)
//	    <client_id>/files/...        files synced from that client (mirror of its paths)
//
// AGENT_DATA_ROOT comes from (first match): the -data-root flag, the
// AGENT_DATA_ROOT environment variable, or the AGENT_DATA_ROOT entry of the
// multiusermgmt server's .env file. UserID is the platform user id (UUID) a
// client signed in with, or "tmp_user" for clients that are not signed in.
package datastore

import (
	"bufio"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	// EnvVar is the environment variable holding the data root.
	EnvVar = "AGENT_DATA_ROOT"
	// DefaultEnvFile is the multiusermgmt server configuration consulted when
	// the environment variable is not set.
	DefaultEnvFile = "/home/zhengc/workspace/hermes-mum/multiusermgmt/Server/.env"
	// TmpUser is the user id of clients that are not signed in.
	TmpUser = "tmp_user"
	// clientDataSuffix is the fixed part below the user directory.
	clientDataSuffix = "connectors_data/desktop_client_data"
)

var (
	uuidRe     = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
	clientIDRe = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)
)

// ErrNoRoot means AGENT_DATA_ROOT could not be determined.
var ErrNoRoot = errors.New("data root not configured")

// ValidUserID accepts a UUID or TmpUser. Anything else could escape the
// users/ directory and is refused.
func ValidUserID(id string) bool { return id == TmpUser || uuidRe.MatchString(id) }

// NormalizeUserID lower-cases UUIDs so one user always maps to one directory.
func NormalizeUserID(id string) string {
	if id == TmpUser {
		return id
	}
	return strings.ToLower(id)
}

// ResolveRoot finds the data root: flag value, then $AGENT_DATA_ROOT, then the
// AGENT_DATA_ROOT entry of envFile. It returns the root and where it came from.
func ResolveRoot(flagValue, envFile string) (string, string, error) {
	pick := func(v, source string) (string, string, error) {
		v = strings.TrimSpace(v)
		if !filepath.IsAbs(v) {
			return "", "", fmt.Errorf("%w: %s gives a relative path %q", ErrNoRoot, source, v)
		}
		return filepath.Clean(v), source, nil
	}
	if flagValue != "" {
		return pick(flagValue, "-data-root flag")
	}
	if v := os.Getenv(EnvVar); v != "" {
		return pick(v, "environment variable "+EnvVar)
	}
	if envFile != "" {
		v, err := ReadEnvFile(envFile, EnvVar)
		if err == nil && v != "" {
			return pick(v, envFile)
		}
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			return "", "", fmt.Errorf("%w: reading %s: %v", ErrNoRoot, envFile, err)
		}
	}
	return "", "", fmt.Errorf("%w: set %s in the environment or in %s", ErrNoRoot, EnvVar, envFile)
}

// ReadEnvFile returns the value of key in a dotenv file ("" if absent).
// Supported: KEY=VALUE, "export KEY=VALUE", single or double quotes, and
// " # comment" after unquoted values.
func ReadEnvFile(path, key string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		line = strings.TrimPrefix(line, "export ")
		k, v, ok := strings.Cut(line, "=")
		if !ok || strings.TrimSpace(k) != key {
			continue
		}
		v = strings.TrimSpace(v)
		switch {
		case len(v) >= 2 && (v[0] == '"' || v[0] == '\'') && strings.IndexByte(v[1:], v[0]) >= 0:
			v = v[1 : 1+strings.IndexByte(v[1:], v[0])]
		default:
			if i := strings.Index(v, " #"); i >= 0 {
				v = strings.TrimSpace(v[:i])
			}
		}
		return v, nil
	}
	return "", sc.Err()
}

// Store writes client data below the root.
type Store struct {
	Root   string
	Source string
	uid    int
	gid    int
	chown  bool
	mu     sync.Mutex // serializes record writes and log appends
}

// Open prepares a store. The root is created if missing; if the server runs as
// root, new directories and files get the owner of the root directory, so the
// multiusermgmt service (and the agents) can read them.
func Open(root, source string) (*Store, error) {
	if err := os.MkdirAll(root, 0o750); err != nil {
		return nil, err
	}
	fi, err := os.Stat(root)
	if err != nil {
		return nil, err
	}
	if !fi.IsDir() {
		return nil, fmt.Errorf("%s is not a directory", root)
	}
	s := &Store{Root: root, Source: source}
	if st, ok := fi.Sys().(*syscall.Stat_t); ok && os.Geteuid() == 0 {
		s.uid, s.gid, s.chown = int(st.Uid), int(st.Gid), true
	}
	return s, nil
}

// UserDir is <root>/users/<UserID>/connectors_data/desktop_client_data.
func (s *Store) UserDir(userID string) (string, error) {
	if !ValidUserID(userID) {
		return "", fmt.Errorf("invalid user id %q", userID)
	}
	return filepath.Join(s.Root, "users", NormalizeUserID(userID), filepath.FromSlash(clientDataSuffix)), nil
}

// ClientDir is the directory of one client (device) of a user.
func (s *Store) ClientDir(userID, clientID string) (string, error) {
	if !clientIDRe.MatchString(clientID) {
		return "", fmt.Errorf("invalid client id %q", clientID)
	}
	u, err := s.UserDir(userID)
	if err != nil {
		return "", err
	}
	return filepath.Join(u, clientID), nil
}

// mkdirAll creates dir (inside the root) and gives new components the root's owner.
func (s *Store) mkdirAll(dir string) error {
	rel, err := filepath.Rel(s.Root, dir)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return fmt.Errorf("%s is outside the data root", dir)
	}
	cur := s.Root
	for _, part := range strings.Split(rel, string(filepath.Separator)) {
		if part == "." || part == "" {
			continue
		}
		cur = filepath.Join(cur, part)
		if err := os.Mkdir(cur, 0o750); err != nil {
			if errors.Is(err, os.ErrExist) {
				continue
			}
			return err
		}
		s.own(cur)
	}
	return nil
}

func (s *Store) own(path string) {
	if s.chown {
		os.Lchown(path, s.uid, s.gid)
	}
}

// EnsureClientDir creates and returns the client directory.
func (s *Store) EnsureClientDir(userID, clientID string) (string, error) {
	d, err := s.ClientDir(userID, clientID)
	if err != nil {
		return "", err
	}
	return d, s.mkdirAll(d)
}

// ClientRecord is client.json.
type ClientRecord struct {
	ClientID       string    `json:"client_id"`
	UserID         string    `json:"user_id"`
	UserVerified   bool      `json:"user_verified"`
	Email          string    `json:"email,omitempty"`
	DisplayName    string    `json:"display_name,omitempty"`
	Hostname       string    `json:"hostname"`
	OS             string    `json:"os"`
	AgentVersion   string    `json:"agent_version"`
	RemoteAddr     string    `json:"remote_addr"`
	SessionID      string    `json:"session_id"`
	Online         bool      `json:"online"`
	ConnectedAt    time.Time `json:"connected_at"`
	DisconnectedAt time.Time `json:"disconnected_at,omitzero"`
	UpdatedAt      time.Time `json:"updated_at"`
	Roots          []Root    `json:"roots"`
	Note           string    `json:"note,omitempty"`
}

// Root is a shared folder of a client.
type Root struct {
	Path     string `json:"path"`
	Writable bool   `json:"writable"`
}

// WriteRecord atomically replaces client.json.
func (s *Store) WriteRecord(rec *ClientRecord) error {
	dir, err := s.EnsureClientDir(rec.UserID, rec.ClientID)
	if err != nil {
		return err
	}
	rec.UpdatedAt = time.Now().UTC()
	b, err := json.MarshalIndent(rec, "", "  ")
	if err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.writeAtomic(filepath.Join(dir, "client.json"), b)
}

// ReadRecord reads client.json.
func (s *Store) ReadRecord(userID, clientID string) (*ClientRecord, error) {
	dir, err := s.ClientDir(userID, clientID)
	if err != nil {
		return nil, err
	}
	b, err := os.ReadFile(filepath.Join(dir, "client.json"))
	if err != nil {
		return nil, err
	}
	var rec ClientRecord
	return &rec, json.Unmarshal(b, &rec)
}

// Records lists the client records of a user.
func (s *Store) Records(userID string) ([]*ClientRecord, error) {
	u, err := s.UserDir(userID)
	if err != nil {
		return nil, err
	}
	ents, err := os.ReadDir(u)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var out []*ClientRecord
	for _, e := range ents {
		if !e.IsDir() || !clientIDRe.MatchString(e.Name()) {
			continue
		}
		if rec, err := s.ReadRecord(userID, e.Name()); err == nil {
			out = append(out, rec)
		}
	}
	return out, nil
}

func (s *Store) writeAtomic(path string, data []byte) error {
	tmp := fmt.Sprintf("%s.tmp-%s", path, randHex())
	if err := os.WriteFile(tmp, data, 0o640); err != nil {
		return err
	}
	s.own(tmp)
	if err := os.Rename(tmp, path); err != nil {
		os.Remove(tmp)
		return err
	}
	return nil
}

func randHex() string {
	var b [6]byte
	rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

// Activity is one line of activity.jsonl.
type Activity struct {
	Time    time.Time `json:"time"`
	Event   string    `json:"event"` // connect, disconnect, signin, signout, pull, push, sync
	Path    string    `json:"path,omitempty"`
	Bytes   uint64    `json:"bytes,omitempty"`
	Status  string    `json:"status,omitempty"`
	Detail  string    `json:"detail,omitempty"`
	Session string    `json:"session,omitempty"`
}

// maxActivityLog rotates activity.jsonl to activity.jsonl.1 above this size.
const maxActivityLog = 10 << 20

// Log appends an activity line for a client.
func (s *Store) Log(userID, clientID string, a Activity) error {
	dir, err := s.EnsureClientDir(userID, clientID)
	if err != nil {
		return err
	}
	if a.Time.IsZero() {
		a.Time = time.Now().UTC()
	}
	b, err := json.Marshal(a)
	if err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	p := filepath.Join(dir, "activity.jsonl")
	if fi, err := os.Stat(p); err == nil && fi.Size() > maxActivityLog {
		os.Rename(p, p+".1")
	}
	f, err := os.OpenFile(p, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o640)
	if err != nil {
		return err
	}
	s.own(p)
	_, err = f.Write(append(b, '\n'))
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return err
}

// FilePath maps a canonical client path ("C:/Users/a/x.txt" or "/srv/x") to
// its place below <client>/files ("files/C/Users/a/x.txt", "files/srv/x").
// The canonical path has already been validated by pathsec (no "..").
func (s *Store) FilePath(userID, clientID, canonical string) (string, error) {
	dir, err := s.ClientDir(userID, clientID)
	if err != nil {
		return "", err
	}
	rel := canonical
	if len(rel) >= 2 && rel[1] == ':' {
		rel = rel[:1] + rel[2:] // "C:/x" -> "C/x"
	}
	rel = strings.TrimPrefix(rel, "/")
	for _, seg := range strings.Split(rel, "/") {
		if seg == ".." {
			return "", fmt.Errorf("invalid path %q", canonical)
		}
	}
	base := filepath.Join(dir, "files")
	p := filepath.Join(base, filepath.FromSlash(rel))
	if p != base && !strings.HasPrefix(p, base+string(filepath.Separator)) {
		return "", fmt.Errorf("path %q escapes the files directory", canonical)
	}
	return p, nil
}

// Unchanged reports whether the stored copy already has this size and mtime.
func Unchanged(stored string, size uint64, mtime time.Time) bool {
	fi, err := os.Stat(stored)
	return err == nil && fi.Mode().IsRegular() && uint64(fi.Size()) == size && fi.ModTime().Equal(mtime)
}

// StoreFile writes a synced file atomically: fill(w) writes the content into
// a temporary file next to the target, which is then renamed into place and
// given the client's modification time.
func (s *Store) StoreFile(target string, mtime time.Time, fill func(w io.Writer) error) error {
	if err := s.mkdirAll(filepath.Dir(target)); err != nil {
		return err
	}
	if fi, err := os.Lstat(target); err == nil && !fi.Mode().IsRegular() {
		return fmt.Errorf("%s exists and is not a regular file", target)
	}
	tmp := filepath.Join(filepath.Dir(target), ".~dcp-sync-"+randHex())
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o640)
	if err != nil {
		return err
	}
	ok := false
	defer func() {
		if !ok {
			f.Close()
			os.Remove(tmp)
		}
	}()
	if err := fill(f); err != nil {
		return err
	}
	if err := f.Sync(); err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	s.own(tmp)
	if err := os.Chtimes(tmp, mtime, mtime); err != nil {
		return err
	}
	if err := os.Rename(tmp, target); err != nil {
		return err
	}
	ok = true
	return nil
}

// Usage sums the size of the files below dir.
func Usage(dir string) (files int, bytes int64) {
	filepath.WalkDir(dir, func(_ string, d os.DirEntry, err error) error {
		if err == nil && d.Type().IsRegular() {
			if fi, e := d.Info(); e == nil {
				files++
				bytes += fi.Size()
			}
		}
		return nil
	})
	return
}
