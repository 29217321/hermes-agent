// Package version holds build information. Version, Commit and BuildTime are
// set by the linker (see build.sh):
//
//	-X desktopconnector/internal/version.Version=0.2.0
//	-X desktopconnector/internal/version.Commit=...
//	-X desktopconnector/internal/version.BuildTime=2026-12-15T08:00:00Z
package version

import (
	"fmt"
	"runtime"
	"runtime/debug"
	"strings"
)

var (
	Version   = "dev"
	Commit    = "unknown"
	BuildTime = "unknown"
)

// ModuleVersion returns the version of a linked module, or "unknown".
func ModuleVersion(path string) string {
	bi, ok := debug.ReadBuildInfo()
	if !ok {
		return "unknown"
	}
	for _, d := range bi.Deps {
		if d.Path == path {
			if d.Replace != nil {
				return d.Replace.Version
			}
			return d.Version
		}
	}
	return "unknown"
}

// QuicVersion is the quic-go version linked into the binary.
func QuicVersion() string { return ModuleVersion("github.com/quic-go/quic-go") }

// OSArch is GOOS/GOARCH.
func OSArch() string { return runtime.GOOS + "/" + runtime.GOARCH }

// Static reports whether the binary was built without cgo (fully static).
func Static() bool {
	bi, ok := debug.ReadBuildInfo()
	if !ok {
		return false
	}
	for _, s := range bi.Settings {
		if s.Key == "CGO_ENABLED" {
			return s.Value == "0"
		}
	}
	return false
}

// String is a multi-line description for "desktopconnector version".
func String() string {
	var b strings.Builder
	fmt.Fprintf(&b, "desktopconnector %s\n", Version)
	fmt.Fprintf(&b, "  commit:     %s\n", Commit)
	fmt.Fprintf(&b, "  built:      %s\n", BuildTime)
	fmt.Fprintf(&b, "  go:         %s %s\n", runtime.Version(), OSArch())
	fmt.Fprintf(&b, "  quic-go:    %s\n", QuicVersion())
	fmt.Fprintf(&b, "  protobuf:   %s\n", ModuleVersion("google.golang.org/protobuf"))
	fmt.Fprintf(&b, "  static:     %v (CGO_ENABLED=0)\n", Static())
	return b.String()
}
