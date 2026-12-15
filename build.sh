#!/bin/bash
# Build DesktopConnector: generate protobuf code, vet, (test), build fully static binaries.
#   ./build.sh            generate + vet + build
#   ./build.sh test       also run all tests
set -euo pipefail
cd "$(dirname "$0")"
source ./env.sh
VERSION=${VERSION:-$(cat VERSION 2>/dev/null || echo 0.0.0-dev)}
if COMMIT=$(git rev-parse --short=12 HEAD 2>/dev/null); then :; else
  # not a git checkout: identify the exact sources by a content hash
  COMMIT="src-$(cat go.mod go.sum $(find cmd internal proto -type f -name '*.go' -o -type f -name '*.proto' | sort) | sha256sum | cut -c1-12)"
fi
BUILD_TIME=$(date -u +%Y-%m-%dT%H:%M:%SZ)
PKG=desktopconnector/internal/version
LDFLAGS="-s -w -X $PKG.Version=$VERSION -X $PKG.Commit=$COMMIT -X $PKG.BuildTime=$BUILD_TIME"

protoc --go_out=. --go_opt=module=desktopconnector -I proto proto/dcp/v1/dcp.proto
gofmt -l cmd internal | sed 's/^/gofmt: /'
go mod tidy
go vet ./...
if [ "${1:-}" = "test" ]; then
  go test -count=1 ./...
fi
mkdir -p bin
# CGO_ENABLED=0 + netgo/osusergo: pure Go, every dependency linked into one static executable.
export CGO_ENABLED=0
go build -trimpath -tags netgo,osusergo -ldflags "$LDFLAGS" -o bin/desktopconnector ./cmd/desktopconnector
go build -trimpath -tags netgo,osusergo -ldflags "$LDFLAGS" -o bin/dc-testagent ./cmd/dc-testagent
go build -trimpath -tags netgo,osusergo -ldflags "$LDFLAGS" -o bin/dc-mockauth ./cmd/dc-mockauth
# The mock AgentService also for Windows test machines.
GOOS=windows GOARCH=amd64 go build -trimpath -ldflags "$LDFLAGS" -o bin/dc-mockauth.exe ./cmd/dc-mockauth
for b in bin/desktopconnector bin/dc-testagent bin/dc-mockauth; do
  if ldd "$b" >/dev/null 2>&1; then echo "ERROR: $b is dynamically linked"; ldd "$b"; exit 1; fi
  echo "$b: $(stat -c %s "$b") bytes, static ($(file -b "$b" | cut -d, -f1-4))"
done
bin/desktopconnector version
