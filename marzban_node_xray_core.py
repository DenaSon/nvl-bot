"""Pinned and verified Xray bootstrap for fresh Marzban nodes."""
from __future__ import annotations

import os
import re

DEFAULT_XRAY_VERSION = "26.6.1"
VERSION_ENV = "NVL_MARZBAN_NODE_XRAY_VERSION"
CORE_DIR = "/var/lib/marzban-node/xray-core"
INSTALL_SCRIPT_PATH = "/opt/marzban-node/install-xray-core.sh"
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")

_ARCHIVES = {
    "x86_64": "Xray-linux-64.zip",
    "amd64": "Xray-linux-64.zip",
    "aarch64": "Xray-linux-arm64-v8a.zip",
    "arm64": "Xray-linux-arm64-v8a.zip",
}


def target_version() -> str:
    version = os.environ.get(VERSION_ENV, DEFAULT_XRAY_VERSION)
    if not _VERSION_RE.fullmatch(version):
        raise ValueError("invalid NVL_MARZBAN_NODE_XRAY_VERSION")
    return version


def archive_for_architecture(architecture: str) -> str:
    try:
        return _ARCHIVES[str(architecture).strip().lower()]
    except KeyError as exc:
        raise ValueError("unsupported Xray architecture") from exc


def executable_path(version: str) -> str:
    if not _VERSION_RE.fullmatch(version):
        raise ValueError("invalid Xray version")
    return f"{CORE_DIR}/xray-v{version}"


def assets_path(version: str) -> str:
    if not _VERSION_RE.fullmatch(version):
        raise ValueError("invalid Xray version")
    return f"{CORE_DIR}/assets-v{version}"


# Xray publishes ZIP digests as .dgst files. This checks transport integrity
# against the versioned release's SHA256 sidecar. An independently pinned hash
# would offer stronger supply-chain assurance than a sidecar from one origin.
INSTALL_SCRIPT = r"""#!/bin/sh
set -eu
version="$1"
archive="$2"
printf '%s\n' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || {
  echo "XRAY_INVALID_VERSION" >&2; exit 2;
}
case "$archive" in
  Xray-linux-64.zip|Xray-linux-arm64-v8a.zip) ;;
  *) echo "XRAY_UNSUPPORTED_ARCHIVE" >&2; exit 2 ;;
esac

core_dir="/var/lib/marzban-node/xray-core"
install -d -m 0755 "$core_dir"
stage="$(mktemp -d "$core_dir/.stage.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
trap 'exit 1' HUP INT TERM
base="https://github.com/XTLS/Xray-core/releases/download/v${version}/${archive}"

# Bounded retries; do not silently substitute an unverified version or mirror.
curl --fail --location --retry 2 --retry-max-time 180 --connect-timeout 15 --max-time 120 \
  --output "$stage/core.zip" "$base" || {
  echo "XRAY_ARCHIVE_DOWNLOAD_FAILED" >&2; exit 1;
}
curl --fail --location --retry 2 --retry-max-time 60 --connect-timeout 15 --max-time 30 \
  --output "$stage/core.dgst" "$base.dgst" || {
  echo "XRAY_DIGEST_DOWNLOAD_FAILED" >&2; exit 1;
}

# OpenSSL upstream output is SHA2-256= <hex> or SHA256= <hex>.
# Require exactly one SHA256 entry, never fall back to another digest.
expected="$(awk -F '=' '
  { key=$1; gsub(/[[:space:]]/, "", key); key=toupper(key) }
  key=="SHA2-256" || key=="SHA256" {
    count++; value=$2; gsub(/[[:space:]]/, "", value)
  }
  END { if (count==1) print value }
' "$stage/core.dgst")"
printf '%s\n' "$expected" | grep -Eq '^[a-fA-F0-9]{64}$' || {
  echo "XRAY_DIGEST_INVALID: invalid upstream SHA256 digest" >&2; exit 1;
}
printf '%s  %s\n' "$expected" "$stage/core.zip" | sha256sum -c - >/dev/null || {
  echo "XRAY_DIGEST_MISMATCH: Xray archive SHA256 verification failed" >&2; exit 1;
}

mkdir "$stage/assets"
for name in xray geoip.dat geosite.dat; do
  case "$name" in xray) dest="$stage/xray";; *) dest="$stage/assets/$name";; esac
  unzip -p "$stage/core.zip" "$name" > "$dest" && test -s "$dest" || {
    echo "XRAY_ARCHIVE_MEMBER_INVALID: $name" >&2; exit 1;
  }
done
chmod 0755 "$stage/xray" "$stage/assets"
chmod 0644 "$stage/assets/"*.dat
actual="$("$stage/xray" version | awk 'NR==1 {print $2}')"
[ "$actual" = "$version" ] || {
  echo "XRAY_BINARY_VERSION_MISMATCH" >&2; exit 1;
}

target="$core_dir/xray-v$version"
assets="$core_dir/assets-v$version"
# Never replace a different existing executable or a live assets directory.
if [ -e "$target" ] || [ -L "$target" ]; then
  [ -f "$target" ] && [ ! -L "$target" ] && cmp -s "$stage/xray" "$target" || {
    echo "XRAY_EXISTING_BINARY_MISMATCH" >&2; exit 1;
  }
else
  mv "$stage/xray" "$target"
fi
if [ -e "$assets" ] || [ -L "$assets" ]; then
  [ -d "$assets" ] && [ ! -L "$assets" ] &&
  [ ! -L "$assets/geoip.dat" ] && [ ! -L "$assets/geosite.dat" ] &&
  cmp -s "$stage/assets/geoip.dat" "$assets/geoip.dat" &&
  cmp -s "$stage/assets/geosite.dat" "$assets/geosite.dat" || {
    echo "XRAY_EXISTING_ASSETS_MISMATCH" >&2; exit 1;
  }
else
  mv "$stage/assets" "$assets"
fi
echo "XRAY_CORE_VERIFIED=$version"
"""
