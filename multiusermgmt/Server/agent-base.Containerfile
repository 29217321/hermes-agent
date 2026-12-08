# Optional base image for host-install mode (HERMES_INSTALL_DIR): the Hermes code, its Python and its
# dependencies come from the host install, so this only adds everyday tools for the agent's terminal.
#
#   podman build -t localhost/hermes-agent-base:24.04 -f agent-base.Containerfile .
#   AGENT_BASE_IMAGE=localhost/hermes-agent-base:24.04
#
# Keep it on the same distribution family as the host (glibc), e.g. Ubuntu 24.04.
FROM docker.io/library/ubuntu:24.04
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates curl git less procps ripgrep tzdata unzip xz-utils \
 && rm -rf /var/lib/apt/lists/*
