package pathsec

import (
	"errors"
	"testing"
)

func TestNormalize(t *testing.T) {
	ok := []struct{ in, want string }{
		{`C:\Users\alice\Share`, "C:/Users/alice/Share"},
		{`c:/users//alice/./share/`, "C:/users/alice/share"},
		{`D:`, "D:/"},
		{`/srv/share/a.txt`, "/srv/share/a.txt"},
		{`/`, "/"},
		{`C:\Share\report.final.pdf`, "C:/Share/report.final.pdf"},
		{`C:\Share\CONFIG.sys`, "C:/Share/CONFIG.sys"},
		{`C:\Share\中文 目录\文件.txt`, "C:/Share/中文 目录/文件.txt"},
	}
	for _, c := range ok {
		got, _, err := Normalize(c.in)
		if err != nil || got != c.want {
			t.Errorf("Normalize(%q) = %q, %v; want %q", c.in, got, err, c.want)
		}
	}
	bad := []struct {
		in   string
		want error
	}{
		{"", ErrInvalid},
		{"relative/path", ErrInvalid},
		{`C:relative`, ErrInvalid},
		{"C:/a\x00b", ErrInvalid},
		{"C:/a\x01b", ErrInvalid},
		{`C:\Share\..\Windows`, ErrUnsafe},
		{`/srv/share/../../etc/passwd`, ErrUnsafe},
		{`\\server\share\x`, ErrUnsafe},
		{`\\?\C:\Windows`, ErrUnsafe},
		{`\\.\PhysicalDrive0`, ErrUnsafe},
		{`//server/share`, ErrUnsafe},
		{`C:\Share\a.txt:secret`, ErrUnsafe},
		{`C:\Share\a.txt::$DATA`, ErrUnsafe},
		{`C:\Share\CON`, ErrUnsafe},
		{`C:\Share\nul.txt`, ErrUnsafe},
		{`C:\Share\COM1`, ErrUnsafe},
		{`C:\Share\lpt9.log`, ErrUnsafe},
		{`C:\Share\evil.`, ErrUnsafe},
		{`C:\Share\evil `, ErrUnsafe},
		{`C:\Share\...`, ErrUnsafe},
		{`C:\Share\a*b`, ErrUnsafe},
		{"C:/\xff", ErrInvalid},
	}
	for _, c := range bad {
		if _, _, err := Normalize(c.in); !errors.Is(err, c.want) {
			t.Errorf("Normalize(%q) err = %v; want %v", c.in, err, c.want)
		}
	}
}

func TestResolve(t *testing.T) {
	rs, rejected := NewRootSet(
		[]string{`C:\Share`, `C:\Share\Inbox`, `/srv/data`, `relative`, `c:\share`},
		[]bool{false, true, true, true, true},
	)
	if len(rs) != 3 || len(rejected) != 1 {
		t.Fatalf("roots = %+v rejected = %v", rs, rejected)
	}
	cases := []struct {
		in       string
		root     string
		writable bool
		err      error
	}{
		{`C:\Share\a.txt`, "C:/Share", false, nil},
		{`c:\SHARE\a.txt`, "C:/Share", false, nil},
		{`C:\Share`, "C:/Share", false, nil},
		{`C:\Share\Inbox\x.bin`, "C:/Share/Inbox", true, nil},
		{`C:\ShareX\a.txt`, "", false, ErrOutsideRoots},
		{`C:\Sha`, "", false, ErrOutsideRoots},
		{`D:\Share\a.txt`, "", false, ErrOutsideRoots},
		{`C:\Share\..\Windows\win.ini`, "", false, ErrUnsafe},
		{`/srv/data/x`, "/srv/data", true, nil},
		{`/SRV/data/x`, "", false, ErrOutsideRoots},
		{`/srv/database`, "", false, ErrOutsideRoots},
	}
	for _, c := range cases {
		_, root, err := rs.Resolve(c.in)
		if !errors.Is(err, c.err) {
			t.Errorf("Resolve(%q) err = %v; want %v", c.in, err, c.err)
			continue
		}
		if err == nil && (root.Path != c.root || root.Writable != c.writable) {
			t.Errorf("Resolve(%q) root = %+v; want %s writable=%v", c.in, root, c.root, c.writable)
		}
	}
	if _, _, err := rs.ResolveWritable(`C:\Share\a.txt`); !errors.Is(err, ErrReadOnly) {
		t.Errorf("write into read-only root: err = %v", err)
	}
	if _, _, err := rs.ResolveWritable(`C:\Share\Inbox`); !errors.Is(err, ErrInvalid) {
		t.Errorf("write to root itself: err = %v", err)
	}
	if _, _, err := rs.ResolveWritable(`C:\Share\Inbox\new.txt`); err != nil {
		t.Errorf("write into writable root: err = %v", err)
	}
}

func TestWithinDriveRoot(t *testing.T) {
	if !Within("C:/x", "C:/", Windows) || !Within("C:/", "C:/", Windows) || Within("D:/x", "C:/", Windows) {
		t.Fatal("drive root containment")
	}
	if !Within("/a", "/", Posix) || Within("/ab", "/a", Posix) {
		t.Fatal("posix containment")
	}
}
