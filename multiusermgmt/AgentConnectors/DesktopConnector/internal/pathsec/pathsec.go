// Package pathsec normalizes wire paths and checks them against the root
// directories an agent registered. The server runs these checks before it
// sends any RPC; the agent repeats its own checks on its side.
//
// Canonical wire form:
//
//	Windows: "C:/dir/sub/file.txt" (upper-case drive letter, forward slashes)
//	POSIX:   "/dir/sub/file.txt"
package pathsec

import (
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"
)

// Flavor is the path syntax of a root or path.
type Flavor int

const (
	Posix Flavor = iota
	Windows
)

func (f Flavor) String() string {
	if f == Windows {
		return "windows"
	}
	return "posix"
}

// MaxPathLen bounds accepted paths (bytes).
const MaxPathLen = 4096

var (
	// ErrInvalid: the path is malformed (empty, relative, not UTF-8, too long).
	ErrInvalid = errors.New("invalid path")
	// ErrUnsafe: the path uses a form that could escape a root or alias
	// another file ("..", UNC/device namespace, alternate data streams,
	// reserved device names, trailing dots or spaces).
	ErrUnsafe = errors.New("unsafe path")
	// ErrOutsideRoots: the path is well-formed but not inside any root.
	ErrOutsideRoots = errors.New("path is outside the allowed roots")
	// ErrReadOnly: the path is inside a root that does not allow writes.
	ErrReadOnly = errors.New("root is read-only")
)

// Normalize returns the canonical form of p.
func Normalize(p string) (string, Flavor, error) {
	if p == "" || len(p) > MaxPathLen || !utf8.ValidString(p) || strings.IndexByte(p, 0) >= 0 {
		return "", 0, ErrInvalid
	}
	s := strings.ReplaceAll(p, `\`, "/")
	var (
		flavor Flavor
		prefix string
		rest   string
	)
	switch {
	case len(s) >= 2 && isASCIILetter(s[0]) && s[1] == ':':
		if len(s) > 2 && s[2] != '/' {
			return "", 0, fmt.Errorf("%w: drive-relative path", ErrInvalid)
		}
		flavor, prefix, rest = Windows, strings.ToUpper(s[:1])+":", s[2:]
	case strings.HasPrefix(s, "//"):
		return "", 0, fmt.Errorf("%w: UNC or device path", ErrUnsafe)
	case strings.HasPrefix(s, "/"):
		flavor, prefix, rest = Posix, "", s
	default:
		return "", 0, fmt.Errorf("%w: not absolute", ErrInvalid)
	}
	parts := strings.Split(rest, "/")
	out := make([]string, 0, len(parts))
	for _, seg := range parts {
		switch seg {
		case "", ".":
			continue
		case "..":
			return "", 0, fmt.Errorf("%w: parent reference", ErrUnsafe)
		}
		if err := checkSegment(seg, flavor); err != nil {
			return "", 0, err
		}
		out = append(out, seg)
	}
	return prefix + "/" + strings.Join(out, "/"), flavor, nil
}

func isASCIILetter(c byte) bool { return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') }

var reservedNames = map[string]bool{"CON": true, "PRN": true, "AUX": true, "NUL": true, "CONIN$": true, "CONOUT$": true}

func init() {
	for i := 0; i <= 9; i++ {
		reservedNames[fmt.Sprintf("COM%d", i)] = true
		reservedNames[fmt.Sprintf("LPT%d", i)] = true
	}
}

func checkSegment(seg string, flavor Flavor) error {
	for _, r := range seg {
		if r < 0x20 || r == 0x7f {
			return fmt.Errorf("%w: control character", ErrInvalid)
		}
	}
	if flavor != Windows {
		return nil
	}
	if strings.ContainsAny(seg, `<>:"|?*`) {
		return fmt.Errorf("%w: reserved character in %q", ErrUnsafe, seg)
	}
	if strings.HasSuffix(seg, ".") || strings.HasSuffix(seg, " ") {
		return fmt.Errorf("%w: trailing dot or space in %q", ErrUnsafe, seg)
	}
	base := seg
	if i := strings.IndexByte(base, '.'); i >= 0 {
		base = base[:i]
	}
	if reservedNames[strings.ToUpper(strings.TrimRight(base, " "))] {
		return fmt.Errorf("%w: reserved device name %q", ErrUnsafe, seg)
	}
	return nil
}

// Within reports whether canonical path p equals root or lies below it.
// Windows paths compare case-insensitively.
func Within(p, root string, flavor Flavor) bool {
	eq := func(a, b string) bool {
		if flavor == Windows {
			return strings.EqualFold(a, b)
		}
		return a == b
	}
	if len(p) == len(root) {
		return eq(p, root)
	}
	r := root
	if !strings.HasSuffix(r, "/") {
		r += "/"
	}
	return len(p) > len(r) && eq(p[:len(r)], r)
}

// Root is a normalized root directory.
type Root struct {
	Path     string
	Flavor   Flavor
	Writable bool
}

// RootSet is the set of roots of one agent session.
type RootSet []Root

// NewRootSet normalizes the agent-supplied roots. Invalid roots are returned
// in rejected (with the reason) and left out of the set.
func NewRootSet(paths []string, writable []bool) (RootSet, []string) {
	var rs RootSet
	var rejected []string
	seen := map[string]bool{}
	for i, p := range paths {
		canon, fl, err := Normalize(p)
		if err != nil {
			rejected = append(rejected, fmt.Sprintf("%s: %v", p, err))
			continue
		}
		key := canon
		if fl == Windows {
			key = strings.ToUpper(canon)
		}
		if seen[key] {
			continue
		}
		seen[key] = true
		rs = append(rs, Root{Path: canon, Flavor: fl, Writable: i < len(writable) && writable[i]})
	}
	return rs, rejected
}

// Resolve normalizes p and returns it with the most specific root that
// contains it.
func (rs RootSet) Resolve(p string) (string, Root, error) {
	canon, fl, err := Normalize(p)
	if err != nil {
		return "", Root{}, err
	}
	best := -1
	for i, r := range rs {
		if r.Flavor == fl && Within(canon, r.Path, fl) && (best < 0 || len(r.Path) > len(rs[best].Path)) {
			best = i
		}
	}
	if best < 0 {
		return "", Root{}, ErrOutsideRoots
	}
	return canon, rs[best], nil
}

// ResolveWritable is Resolve plus a write check. The root itself cannot be
// written as a file.
func (rs RootSet) ResolveWritable(p string) (string, Root, error) {
	canon, root, err := rs.Resolve(p)
	if err != nil {
		return "", Root{}, err
	}
	if !root.Writable {
		return "", Root{}, ErrReadOnly
	}
	if len(canon) == len(root.Path) {
		return "", Root{}, fmt.Errorf("%w: cannot write to the root directory itself", ErrInvalid)
	}
	return canon, root, nil
}

// Base returns the last element of a canonical path.
func Base(canon string) string {
	canon = strings.TrimSuffix(canon, "/")
	if i := strings.LastIndexByte(canon, '/'); i >= 0 {
		return canon[i+1:]
	}
	return canon
}
