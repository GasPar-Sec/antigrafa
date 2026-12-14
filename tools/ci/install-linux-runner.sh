#!/bin/bash
# Prepares a Debian (12, 13) or Ubuntu machine as the Linux GitLab runners of the CI
# (.gitlab-ci.yml). Run once, as root, on a fresh machine; it can be run again: what is
# already there is kept, a runner already registered is not registered again.
#
# Two runners on this machine, one service (gitlab-runner, one config.toml):
#   --token         the deploy runner: deploy-container, deploy-vm. Shell executor (bash),
#                   tag "deploy", "Run untagged jobs" unchecked.
#   --docker-token  the Docker runner: the checks and the Linux tests (images python,
#                   gitleaks and shellcheck, from Docker Hub: nothing to install for a new
#                   Python version). Docker executor, no tag, "Run untagged jobs" checked.
# Each one is created first in GitLab (Settings > CI/CD > Runners > New project runner),
# which gives its token (glrt-...). Either one may be left out.
#
# What it installs:
#   1. podman, QEMU/KVM, cloud-image-utils, ssh, curl, git; Docker (docker.io) for the
#      Docker runner
#   2. GitLab Runner (latest), a systemd service; the shell jobs run as gitlab-runner
#   3. gitlab-runner: in the group kvm (deploy-vm), sudo without a password for podman
#      only (deploy-container)
#   4. the runners registered
#
# After: Settings > CI/CD > Variables, DEPLOY_RUNNER = true (runs the deploy jobs).
#
# A Proxmox VM: CPU type "host" (nested virtualization), so that /dev/kvm exists in it
# (deploy-vm boots a VM in this one). 4 vCPU, 8 GB of RAM, 40 GB of disk.
#
#   install-linux-runner.sh --url https://gitlab.example.com [--token glrt-xxxx] [--docker-token glrt-yyyy] [--concurrent 2]
set -euo pipefail

URL=""
TOKEN=""
DOCKER_TOKEN=""
CONCURRENT=2
RUNNER_USER=gitlab-runner
CONFIG=/etc/gitlab-runner/config.toml
BINARY=/usr/local/bin/gitlab-runner
DOWNLOAD=https://gitlab-runner-downloads.s3.amazonaws.com/latest/binaries/gitlab-runner-linux-amd64
PACKAGES="podman qemu-system-x86 qemu-utils cloud-image-utils openssh-client curl ca-certificates git sudo"
DOCKER_IMAGE=python:3.13-slim  # the Docker runner's default image (each job names its own)

usage() {
    sed -n 's/^#   install-linux-runner.sh/install-linux-runner.sh/p' "$0" >&2
    exit 2
}

while [ $# -gt 0 ]; do
    case $1 in
        --url) URL=${2:-}; shift 2 ;;
        --token) TOKEN=${2:-}; shift 2 ;;
        --docker-token) DOCKER_TOKEN=${2:-}; shift 2 ;;
        --concurrent) CONCURRENT=${2:-}; shift 2 ;;
        -h|--help) usage ;;
        *) echo "unknown option: $1" >&2; usage ;;
    esac
done

[ -n "$URL" ] || usage
[ -n "$TOKEN" ] || [ -n "$DOCKER_TOKEN" ] || { echo "give --token, --docker-token, or both" >&2; usage; }
for token in "$TOKEN" "$DOCKER_TOKEN"; do
    case $token in
        ''|glrt-*) ;;
        *) echo "a token must be a runner authentication token (glrt-...): GitLab, Settings > CI/CD > Runners > New project runner" >&2; exit 2 ;;
    esac
done
[ -z "$TOKEN" ] || [ "$TOKEN" != "$DOCKER_TOKEN" ] || { echo "--token and --docker-token: two runners, two tokens" >&2; exit 2; }
case $CONCURRENT in
    ''|*[!0-9]*) echo "--concurrent: a number" >&2; exit 2 ;;
esac
[ "$(id -u)" -eq 0 ] || { echo "run this script as root" >&2; exit 1; }
[ "$(uname -m)" = x86_64 ] || { echo "an x86_64 machine is needed (qemu-system-x86_64 with KVM)" >&2; exit 1; }
command -v apt-get >/dev/null || { echo "Debian or Ubuntu needed (apt-get)" >&2; exit 1; }

step() { printf '\n== %s\n' "$*"; }
WARNINGS=()

# Registered already: its token is in config.toml
registered() {
    [ -f "$CONFIG" ] && grep -qF "token = \"$1\"" "$CONFIG"
}

# --------------------------------------------------------------------------- 1. packages

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
if [ -n "$DOCKER_TOKEN" ]; then
    PACKAGES="$PACKAGES docker.io"
    # Debian 13: the docker command is in its own package (only recommended by docker.io)
    if apt-cache show docker-cli >/dev/null 2>&1; then
        PACKAGES="$PACKAGES docker-cli"
    fi
fi
step "Packages: $PACKAGES"
# shellcheck disable=SC2086  # a list of packages
apt-get install -y -q --no-install-recommends $PACKAGES
podman --version
qemu-system-x86_64 --version | head -n 1
if [ -n "$DOCKER_TOKEN" ]; then
    systemctl enable --now docker 2>/dev/null || WARNINGS+=("the docker service could not be started (systemctl): the Docker runner needs it")
    docker --version
fi

# --------------------------------------------------------------------------- 2. runner

step "GitLab Runner"
id "$RUNNER_USER" >/dev/null 2>&1 || useradd --comment "GitLab Runner" --create-home --shell /bin/bash "$RUNNER_USER"
RUNNER_HOME=$(getent passwd "$RUNNER_USER" | cut -d: -f6)
# Debian: .bash_logout clears the screen, and the shell executor then fails every job
# ("prepare environment: exit status 1")
rm -f "$RUNNER_HOME/.bash_logout"
# Always the latest: the runner must not lag far behind the server
if systemctl is-active --quiet gitlab-runner 2>/dev/null; then
    systemctl stop gitlab-runner
fi
curl -fsSL -o "$BINARY.new" "$DOWNLOAD"
chmod 755 "$BINARY.new"
mv -f "$BINARY.new" "$BINARY"
"$BINARY" --version | head -n 1

# --------------------------------------------------------------------------- 3. rights

if [ -n "$TOKEN" ]; then
    step "Rights of $RUNNER_USER (deploy jobs)"
    # deploy-vm: QEMU with KVM
    if getent group kvm >/dev/null; then
        usermod -aG kvm "$RUNNER_USER"
        echo "   in the group kvm"
    fi
    if [ ! -e /dev/kvm ]; then
        WARNINGS+=("/dev/kvm is missing: deploy-vm fails until the machine has KVM (Proxmox: CPU type \"host\", nested virtualization on the node)")
    fi
    # deploy-container: sudo podman, and nothing else
    SUDOERS=/etc/sudoers.d/gitlab-runner-podman
    PODMAN=$(command -v podman)
    printf '# The deploy-container job of the CI: podman as root, nothing else\n%s ALL=(root) NOPASSWD: %s\n' \
        "$RUNNER_USER" "$PODMAN" > "$SUDOERS.new"
    chmod 440 "$SUDOERS.new"
    visudo -cqf "$SUDOERS.new" || { rm -f "$SUDOERS.new"; echo "the sudoers rule is refused by visudo" >&2; exit 1; }
    mv -f "$SUDOERS.new" "$SUDOERS"
    echo "   sudo without a password: $PODMAN"
fi

# --------------------------------------------------------------------------- 4. registration

step "Registration"
mkdir -p "$(dirname "$CONFIG")"
# The tags are those given in GitLab when each runner was created
if [ -n "$TOKEN" ]; then
    if registered "$TOKEN"; then
        echo "   deploy runner: already registered"
    else
        "$BINARY" register --non-interactive --config "$CONFIG" --url "$URL" --token "$TOKEN" \
            --executor shell --shell bash --name "$(hostname)-deploy" \
            || { echo "gitlab-runner register failed (deploy runner): check the address and --token" >&2; exit 1; }
    fi
fi
if [ -n "$DOCKER_TOKEN" ]; then
    if registered "$DOCKER_TOKEN"; then
        echo "   Docker runner: already registered"
    else
        "$BINARY" register --non-interactive --config "$CONFIG" --url "$URL" --token "$DOCKER_TOKEN" \
            --executor docker --docker-image "$DOCKER_IMAGE" --name "$(hostname)-docker" \
            || { echo "gitlab-runner register failed (Docker runner): check the address and --docker-token" >&2; exit 1; }
    fi
fi
sed -i "s/^concurrent *=.*/concurrent = $CONCURRENT/" "$CONFIG"
chmod 600 "$CONFIG"  # it holds the tokens

step "Service"
if [ ! -f /etc/systemd/system/gitlab-runner.service ]; then
    "$BINARY" install --user "$RUNNER_USER" --working-directory "$RUNNER_HOME" --config "$CONFIG"
fi
systemctl daemon-reload
systemctl enable --now gitlab-runner
systemctl restart gitlab-runner  # the new binary, the new groups

# --------------------------------------------------------------------------- check

step "Check"
if [ -n "$TOKEN" ]; then
    sudo -u "$RUNNER_USER" sudo -n "$PODMAN" info --format '   podman {{.Version.Version}}, as root through sudo: ok'
    if [ -e /dev/kvm ]; then
        if sudo -u "$RUNNER_USER" test -r /dev/kvm && sudo -u "$RUNNER_USER" test -w /dev/kvm; then  # sudo: its groups now
            echo "   /dev/kvm usable by $RUNNER_USER"
        else
            WARNINGS+=("/dev/kvm is not usable by $RUNNER_USER: check its group (ls -l /dev/kvm)")
        fi
    fi
fi
if [ -n "$DOCKER_TOKEN" ]; then
    docker info --format '   docker {{.ServerVersion}}: ok' || WARNINGS+=("docker does not answer (systemctl status docker): the Docker runner needs it")
fi
"$BINARY" verify --config "$CONFIG"

echo
for warning in "${WARNINGS[@]}"; do
    echo "WARNING: $warning" >&2
done
echo "Done. In GitLab:"
echo "  - Settings > CI/CD > Runners: the runners are online (green)"
if [ -n "$TOKEN" ]; then
    echo "  - Settings > CI/CD > Variables: DEPLOY_RUNNER = true"
fi
