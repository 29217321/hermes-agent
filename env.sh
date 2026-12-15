# source this file: Go toolchain and caches live inside the project
export DC_HOME=/root/private/DesktopConnector
export GOROOT=$DC_HOME/.toolchain/go
export GOPATH=$DC_HOME/.toolchain/gopath
export GOCACHE=$DC_HOME/.toolchain/gocache
export GOMODCACHE=$GOPATH/pkg/mod
export GOTOOLCHAIN=local
export GOTELEMETRY=off
export PATH=$GOROOT/bin:$GOPATH/bin:$DC_HOME/.toolchain/bin:$PATH
