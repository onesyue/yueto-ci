#!/usr/bin/env bash
# Sourced immediately before Playwright's privileged `install --with-deps`.
# No-op unless this process is root or has passwordless sudo. When
# archive.ubuntu.com does not answer, rewrite only those Ubuntu archive hosts
# (and security.ubuntu.com) to a reachable official HTTPS archive when available.
# Other repositories and schemes stay untouched; the package lists are refreshed
# even when the archive answers (stale runner-image lists 404 on superseded debs).
#
# Tests can point this at a fake curl and a temporary sources tree:
#   YUETO_APT_CURL, YUETO_APT_GET, YUETO_APT_OS_RELEASE, YUETO_APT_SOURCES_DIR

yueto_apt_run() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  else
    sudo -n "$@"
  fi
}

yueto_apt_update() {
  # Acquire timeouts apply per request. Bound the entire refresh as well.
  local status
  yueto_apt_run timeout -k 10s 300s "$1" -o Acquire::Retries=3 -o Acquire::http::Timeout=20 update || {
    status=$?
    if [ "$status" -eq 124 ]; then
      echo "apt-mirror-fallback: apt-get update timed out" >&2
    fi
    return "$status"
  }
}

yueto_apt_mirror_fallback() {
  local LC_ALL=C
  local sources_dir os_release curl_bin apt_get codename probe_url changed file tmp
  sources_dir=${YUETO_APT_SOURCES_DIR:-/etc/apt}
  os_release=${YUETO_APT_OS_RELEASE:-/etc/os-release}
  curl_bin=${YUETO_APT_CURL:-curl}
  apt_get=${YUETO_APT_GET:-apt-get}
  local mirror="" host
  changed=0

  if [ "$(id -u)" -eq 0 ]; then
    :
  elif ! sudo -n true 2>/dev/null; then
    return 0
  fi

  if [ ! -f "$os_release" ]; then
    echo "apt-mirror-fallback: OS release file is missing" >&2
    return 1
  fi
  # Read only the data field. Never execute release metadata or inherit a
  # missing field from the caller's environment.
  codename=$(sed -n -e 's/[[:space:]]*$//' -e 's/^VERSION_CODENAME=//p' < "$os_release") || return 1
  case $codename in
    \"*\"|\'*\') codename=${codename:1:${#codename}-2} ;;
  esac
  case $codename in
    ""|*[!a-z0-9]*|[0-9]*)
      echo "apt-mirror-fallback: unsupported VERSION_CODENAME" >&2
      return 1
      ;;
  esac
  probe_url="http://archive.ubuntu.com/ubuntu/dists/${codename}/InRelease"
  if "$curl_bin" -fsS --max-time 10 -o /dev/null "$probe_url"; then
    # A reachable archive is not a fresh one: hosted runner images ship package
    # lists that lag the archive, and `install --with-deps` then 404s on a
    # superseded .deb (libcups2t64, runs 48324442940 and 48336828078). Refresh
    # the lists on this path too; sources stay untouched.
    yueto_apt_update "$apt_get"
    return $?
  fi

  # A trailing slash or /. makes -L inspect the target of a directory link.
  while [[ $sources_dir == */ || $sources_dir == */. ]]; do
    sources_dir=${sources_dir%/*}
  done
  if [[ ! -d $sources_dir || -L $sources_dir || /$sources_dir/ == */../* ]]; then
    echo "apt-mirror-fallback: apt sources directory is missing or unsafe" >&2
    return 1
  fi
  if [ -L "$sources_dir/sources.list.d" ]; then
    echo "apt-mirror-fallback: refusing linked sources.list.d" >&2
    return 1
  fi

  for host in archive.ubuntu.com azure.archive.ubuntu.com; do
    if "$curl_bin" -fsS --max-time 10 -o /dev/null "https://$host/ubuntu/dists/${codename}/InRelease"; then
      mirror=$host
      break
    fi
  done

  for file in \
    "$sources_dir/sources.list" \
    "$sources_dir/sources.list.d/"*.list \
    "$sources_dir/sources.list.d/"*.sources
  do
    [ -f "$file" ] || continue
    # A symlink can point at a non-Ubuntu file outside this directory.
    [ -L "$file" ] && continue
    tmp=$(mktemp "${TMPDIR:-/tmp}/apt-mirror-fallback.XXXXXX") || return 1
    if [ -n "$mirror" ]; then
      sed -E "s#(^|[[:space:]+])https?://((azure\.)?archive|security)\.ubuntu\.com(/|[[:space:]]|$)#\1https://${mirror}\4#g" < "$file" > "$tmp"
    else
      sed -E \
      -e 's#(^|[^A-Za-z0-9.-])archive\.ubuntu\.com([^A-Za-z0-9.-]|$)#\1azure.archive.ubuntu.com\2#g' \
      -e 's#(^|[^A-Za-z0-9.-])security\.ubuntu\.com([^A-Za-z0-9.-]|$)#\1azure.archive.ubuntu.com\2#g' \
      < "$file" > "$tmp"
    fi || { rm -f -- "$tmp"; return 1; }
    if cmp -s -- "$file" "$tmp"; then
      rm -f -- "$tmp"
      continue
    elif [ "$?" -ne 1 ]; then
      rm -f -- "$tmp"
      return 1
    fi
    if ! yueto_apt_run tee -- "$file" < "$tmp" >/dev/null; then
      rm -f -- "$tmp"
      return 1
    fi
    rm -f -- "$tmp"
    changed=1
  done

  if [ "$changed" -eq 1 ]; then
    echo "::notice::Ubuntu archive mirror unreachable; apt sources now use ${mirror:+https://}${mirror:-azure.archive.ubuntu.com}"
  fi
  yueto_apt_update "$apt_get"
}

yueto_apt_mirror_fallback
