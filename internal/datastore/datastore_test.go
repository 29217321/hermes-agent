package datastore

import (
	"bytes"
	"errors"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"
)

const uid = "7c2106a6-41fa-47df-b5c9-40a44f0663b4"

func TestResolveRoot(t *testing.T) {
	dir := t.TempDir()
	envFile := filepath.Join(dir, ".env")
	os.WriteFile(envFile, []byte("# comment\nOTHER=1\nexport AGENT_DATA_ROOT=\"/data/from file/\"  \nX=2\n"), 0o600)

	t.Setenv(EnvVar, "")
	root, src, err := ResolveRoot("", envFile)
	if err != nil || root != "/data/from file" || src != envFile {
		t.Fatalf(".env fallback: %q %q %v", root, src, err)
	}
	t.Setenv(EnvVar, "/data/from-env/")
	root, src, err = ResolveRoot("", envFile)
	if err != nil || root != "/data/from-env" || src != "environment variable AGENT_DATA_ROOT" {
		t.Fatalf("env first: %q %q %v", root, src, err)
	}
	root, _, err = ResolveRoot("/data/flag", envFile)
	if err != nil || root != "/data/flag" {
		t.Fatalf("flag first: %q %v", root, err)
	}
	t.Setenv(EnvVar, "")
	if _, _, err := ResolveRoot("", filepath.Join(dir, "missing.env")); !errors.Is(err, ErrNoRoot) {
		t.Fatalf("nothing configured: %v", err)
	}
	t.Setenv(EnvVar, "relative/path")
	if _, _, err := ResolveRoot("", ""); !errors.Is(err, ErrNoRoot) {
		t.Fatalf("relative root: %v", err)
	}
	for _, c := range []struct{ line, want string }{
		{"AGENT_DATA_ROOT=/a/b # trailing comment", "/a/b"},
		{"AGENT_DATA_ROOT='/a/b c'", "/a/b c"},
		{"  AGENT_DATA_ROOT = /x  ", "/x"},
	} {
		os.WriteFile(envFile, []byte(c.line+"\n"), 0o600)
		if v, _ := ReadEnvFile(envFile, EnvVar); v != c.want {
			t.Errorf("%q -> %q, want %q", c.line, v, c.want)
		}
	}
}

func TestPaths(t *testing.T) {
	root := t.TempDir()
	s, err := Open(root, "test")
	if err != nil {
		t.Fatal(err)
	}
	u, err := s.UserDir(uid)
	if want := filepath.Join(root, "users", uid, "connectors_data", "desktop_client_data"); err != nil || u != want {
		t.Fatalf("UserDir = %q, %v; want %q", u, err, want)
	}
	if u, _ := s.UserDir("7C2106A6-41FA-47DF-B5C9-40A44F0663B4"); filepath.Base(filepath.Dir(filepath.Dir(u))) != uid {
		t.Fatalf("upper-case UUID not normalized: %q", u)
	}
	if u, _ := s.UserDir(TmpUser); u != filepath.Join(root, "users", "tmp_user", "connectors_data", "desktop_client_data") {
		t.Fatalf("tmp_user dir: %q", u)
	}
	for _, bad := range []string{"", "..", "../etc", "abc", uid + "/x", "tmp_user/.."} {
		if _, err := s.UserDir(bad); err == nil {
			t.Errorf("UserDir(%q) accepted", bad)
		}
	}
	if _, err := s.ClientDir(uid, "../x"); err == nil {
		t.Error("bad client id accepted")
	}
	p, err := s.FilePath(uid, "dev1", "C:/Users/alice/Share/a.txt")
	if err != nil || p != filepath.Join(root, "users", uid, "connectors_data", "desktop_client_data", "dev1", "files", "C", "Users", "alice", "Share", "a.txt") {
		t.Fatalf("FilePath windows = %q %v", p, err)
	}
	if _, err := s.FilePath(uid, "dev1", "C:/a/../../../etc"); err == nil {
		t.Fatal("FilePath accepted ..")
	}
}

func TestRecordsLogAndFiles(t *testing.T) {
	s, err := Open(t.TempDir(), "test")
	if err != nil {
		t.Fatal(err)
	}
	rec := &ClientRecord{ClientID: "dev1", UserID: uid, Hostname: "pc", Online: true, ConnectedAt: time.Now(),
		Roots: []Root{{Path: "C:/Share", Writable: true}}}
	if err := s.WriteRecord(rec); err != nil {
		t.Fatal(err)
	}
	recs, err := s.Records(uid)
	if err != nil || len(recs) != 1 || recs[0].Hostname != "pc" || !recs[0].Online {
		t.Fatalf("Records = %+v %v", recs, err)
	}
	if err := s.Log(uid, "dev1", Activity{Event: "connect"}); err != nil {
		t.Fatal(err)
	}
	if err := s.Log(uid, "dev1", Activity{Event: "pull", Path: "C:/Share/a", Bytes: 3}); err != nil {
		t.Fatal(err)
	}
	dir, _ := s.ClientDir(uid, "dev1")
	b, _ := os.ReadFile(filepath.Join(dir, "activity.jsonl"))
	if bytes.Count(b, []byte("\n")) != 2 {
		t.Fatalf("activity: %s", b)
	}
	target, _ := s.FilePath(uid, "dev1", "C:/Share/sub/a.txt")
	mt := time.Unix(1_800_000_000, 123_000_000)
	err = s.StoreFile(target, mt, func(w io.Writer) error { _, err := w.Write([]byte("hello")); return err })
	if err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(target); string(got) != "hello" || !Unchanged(target, 5, mt) || Unchanged(target, 6, mt) {
		t.Fatalf("stored %q unchanged=%v", got, Unchanged(target, 5, mt))
	}
	if n, sz := Usage(dir); n != 3 || sz == 0 {
		t.Fatalf("usage %d files %d bytes", n, sz)
	}
	failed := s.StoreFile(target, mt, func(w io.Writer) error { w.Write([]byte("partial")); return errors.New("boom") })
	if got, _ := os.ReadFile(target); failed == nil || string(got) != "hello" {
		t.Fatalf("failed store must keep the old file: %q %v", got, failed)
	}
	leftovers, _ := filepath.Glob(filepath.Join(filepath.Dir(target), ".~dcp-sync-*"))
	if len(leftovers) != 0 {
		t.Fatalf("temp files left: %v", leftovers)
	}
}
