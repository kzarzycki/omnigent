#!/bin/bash
# claude-cloud setup script (incubating: not proven yet). `mise run claude-cloud:setup` makes it the
# setup script of your claude-cloud environment. It runs once per environment snapshot, before the
# environment's variables and network secrets apply, so it installs tools and leaves nothing running.
set -x
command -v mise >/dev/null || curl -fsSL https://mise.run | sh
export PATH="$HOME/.local/bin:$PATH"

# System packages via apt (add required package names to APT_PACKAGES or call ensure_apt_packages
# per package group). Already-installed packages (install or hold) are skipped in both privileged
# and non-root VMs; missing packages fail non-zero when neither root nor passwordless sudo is available.
_APT_UPDATED=0
apt_pkg_installed() {
  local pkg="$1" status
  status="$(dpkg -s "$pkg" 2>/dev/null)" || return 1
  grep -Ex 'Status: (install|hold) ok installed' >/dev/null <<< "$status"
}

ensure_apt_packages() {
  local missing=() pkg
  for pkg in "$@"; do
    apt_pkg_installed "$pkg" || missing+=("$pkg")
  done
  if [ -z "${missing[*]:-}" ]; then
    return 0
  fi

  if [ "$(id -u)" -eq 0 ]; then
    if [ "$_APT_UPDATED" -eq 0 ]; then
      DEBIAN_FRONTEND=noninteractive apt-get update -qq || return $?
      _APT_UPDATED=1
    fi
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
  elif command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    if [ "$_APT_UPDATED" -eq 0 ]; then
      sudo -n env DEBIAN_FRONTEND=noninteractive apt-get update -qq || return $?
      _APT_UPDATED=1
    fi
    sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
  else
    echo "ERROR: missing required apt packages (no root or passwordless sudo): ${missing[*]}" >&2
    return 1
  fi
}

APT_PACKAGES=()
if [ -n "${CLOUD_SETUP_APT_PACKAGES:-}" ]; then
  while IFS= read -r _apt_line; do
    _apt_line="${_apt_line%$'\r'}"
    IFS=$' \t\r' read -r -a _line_apt_pkgs <<< "$_apt_line" || true
    if [ -n "${_line_apt_pkgs[*]:-}" ]; then
      APT_PACKAGES+=("${_line_apt_pkgs[@]}")
    fi
  done <<< "$CLOUD_SETUP_APT_PACKAGES"
fi
if [ -n "${APT_PACKAGES[*]:-}" ]; then
  ensure_apt_packages "${APT_PACKAGES[@]}" || exit $?
fi

repo=$(for d in /home/user/*/; do [ -f "$d/mise.toml" ] && echo "$d" && break; done)
if [ -n "$repo" ]; then
  cd "$repo" && mise trust -q . && mise install
  # Hooks in every fresh clone (the template dir is in the snapshot) and in this checkout. No post-checkout in the
  # template dir: a clone runs it, so any cloned repository's own hooks config would run commands before anyone trusts it.
  git config --global init.templateDir "$HOME/.git-template"
  mise exec -- pre-commit init-templatedir "$HOME/.git-template" -t pre-commit -t commit-msg -t pre-push
  mise exec -- pre-commit install -t pre-commit -t commit-msg -t pre-push
  mise exec -- pre-commit install-hooks  # their tools, so the snapshot holds them
  # Only the checkout hook passes without a config: a partial checkout may lack it, and a commit must still refuse.
  mise exec -- pre-commit install --allow-missing-config -t post-checkout
fi

# Docker, where the image ships it. sudo drops the session's proxy variables, and a dockerd started
# without them pulls past the proxy, so a private pull fails `unauthorized` even with a network secret.
if command -v dockerd >/dev/null && ! docker info >/dev/null 2>&1; then
  (setsid sudo -n env HTTPS_PROXY="${HTTPS_PROXY:-}" HTTP_PROXY="${HTTP_PROXY:-${HTTPS_PROXY:-}}" NO_PROXY="${NO_PROXY:-}" \
    dockerd >/tmp/dockerd.log 2>&1 </dev/null &)
fi
exit 0
