#!/usr/bin/env bash
# Installer for sijba-agent-controller (idempotent - safe to re-run for updates / token changes).
#
#   curl -fsSL https://raw.githubusercontent.com/sijba-it/sijba-agent-controller/main/install.sh | \
#     SIJBA_URL=https://<account>.sijba.eu SIJBA_TOKEN=... WORKSPACE_ROOTS=$HOME/workspaces bash
#
# Required env: SIJBA_URL, SIJBA_TOKEN
# Optional env: WORKSPACE_ROOTS (default: ~/workspaces), INSTALL_DIR (default: ~/sijba-agent-controller),
#               REPO_URL, REPO_REF
# Needs: git, python3 (+venv), tmux, systemd --user. Linux user service, no sudo.
set -euo pipefail

main() {
  local dir="${INSTALL_DIR:-$HOME/sijba-agent-controller}"
  local roots="${WORKSPACE_ROOTS:-$HOME/workspaces}"
  local repo_url="${REPO_URL:-https://github.com/sijba-it/sijba-agent-controller.git}"
  local unit="sijba-agent-controller"
  local envf="$HOME/.config/$unit.env"
  local unitf="$HOME/.config/systemd/user/$unit.service"

  say()  { printf '==> %s\n' "$*"; }
  die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
  retry() { local i; for i in 1 2 3; do "$@" && return 0; echo "  retry $i/3: $*" >&2; sleep 3; done; return 1; }

  [ -n "${SIJBA_URL:-}" ]   || die "SIJBA_URL is not set"
  [ -n "${SIJBA_TOKEN:-}" ] || die "SIJBA_TOKEN is not set"
  local c
  for c in git python3 tmux systemctl; do
    command -v "$c" >/dev/null || die "missing command: $c (install it first)"
  done
  python3 -c 'import venv' 2>/dev/null || die "python3 venv module missing (apt install python3-venv)"
  systemctl --user show-environment >/dev/null 2>&1 \
    || die "no systemd user session (run from a login shell / ssh, not via plain su)"

  mkdir -p "$HOME/.config/systemd/user"
  local r; IFS=, read -ra _r <<<"$roots"
  for r in "${_r[@]}"; do mkdir -p "$r"; done

  if [ -d "$dir/.git" ]; then
    say "updating existing checkout in $dir"
    retry git -C "$dir" fetch -q origin || echo "  warning: fetch failed, keeping current code" >&2
    git -C "$dir" merge -q --ff-only "@{u}" 2>/dev/null || echo "  note: not fast-forwarding (local changes?), keeping current code" >&2
  else
    [ -e "$dir" ] && [ -n "$(ls -A "$dir" 2>/dev/null)" ] \
      && die "$dir exists but is not a git checkout - move it away or set INSTALL_DIR"
    say "cloning $repo_url"
    retry git clone -q ${REPO_REF:+--branch "$REPO_REF"} "$repo_url" "$dir"
  fi

  # A venv without pip is broken (python3-venv missing: python3 -m venv leaves bin/python behind but no
  # pip), so test for pip, not python, and rebuild such a leftover.
  if [ ! -x "$dir/.venv/bin/pip" ]; then
    say "creating venv"
    rm -rf "$dir/.venv"
    python3 -m venv "$dir/.venv" \
      || { rm -rf "$dir/.venv"; die "creating the venv failed - install it (Debian/Ubuntu: apt install python3-venv) and run this again"; }
    [ -x "$dir/.venv/bin/pip" ] \
      || { rm -rf "$dir/.venv"; die "the venv has no pip - install python3-venv (apt install python3-venv) and run this again"; }
  fi
  say "installing python deps"
  retry "$dir/.venv/bin/pip" install -q --upgrade websockets

  say "writing $envf and $unitf"
  ( umask 077
    cat > "$envf" <<ENV
SIJBA_URL=$SIJBA_URL
SIJBA_TOKEN=$SIJBA_TOKEN
WORKSPACE_ROOTS=$roots
ENV
  )
  cat > "$unitf" <<UNIT
[Unit]
Description=SIJBA Agent Controller
After=network-online.target
[Service]
WorkingDirectory=$dir
EnvironmentFile=$envf
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Delegate=yes
KillMode=process
ExecStart=$dir/.venv/bin/python controller.py
Restart=always
RestartSec=5
[Install]
WantedBy=default.target
UNIT

  systemctl --user daemon-reload
  systemctl --user enable "$unit" >/dev/null
  systemctl --user restart "$unit"
  loginctl enable-linger "$USER" 2>/dev/null || echo "  note: could not enable linger (service stops at logout)" >&2

  sleep 2
  if systemctl --user is-active --quiet "$unit"; then
    say "done - $unit is running. logs: journalctl --user -u $unit -f"
  else
    systemctl --user status "$unit" --no-pager -n 15 >&2 || true
    die "$unit did not start"
  fi
}

main "$@"
