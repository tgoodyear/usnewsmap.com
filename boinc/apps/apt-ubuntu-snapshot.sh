#!/bin/sh
# Installs Ubuntu packages from one snapshot.ubuntu.com timestamp, for the apt-* stages of the
# usnm_qwen and usnm_surya images (#1683), whose llama.cpp bases are Ubuntu.
#
#   apt-ubuntu-snapshot.sh --snapshot SNAPSHOT --packages "PACKAGE ..."
#
# SNAPSHOT is a timestamp such as 20261101T000000Z; the packages are one space-separated list. Only the snapshot is read: the base's own
# sources (Ubuntu's live archive, and NVIDIA's repository on the CUDA base) are left as they are
# and not contacted, so the same stage installs the same package versions on any day. apt checks
# the snapshot's signed Release files with Ubuntu's archive key, which the base carries. The
# sources are kept in /etc/apt/usnm-snapshot.list, outside sources.list.d, so they record the
# snapshot without becoming a source of the finished image; the final stages check that file.
set -eu
snapshot= packages=
while [ $# -gt 0 ]; do
  case $1 in
    --snapshot | --packages)
      [ $# -ge 2 ] || { echo "apt-ubuntu-snapshot.sh: $1 needs a value" >&2; exit 1; }
      case $1 in --snapshot) snapshot=$2 ;; *) packages=$2 ;; esac
      shift 2 ;;
    *) echo "apt-ubuntu-snapshot.sh: unknown argument '$1' (--snapshot SNAPSHOT --packages \"PACKAGE ...\")" >&2; exit 1 ;;
  esac
done
case $snapshot in
  [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;;
  *) echo "apt-ubuntu-snapshot.sh: SNAPSHOT must look like 20261101T000000Z, not '$snapshot'" >&2; exit 1 ;;
esac
[ -n "$packages" ] || { echo "apt-ubuntu-snapshot.sh: no packages" >&2; exit 1; }
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ -n "${VERSION_CODENAME:-}" ] ||
  { echo "apt-ubuntu-snapshot.sh: the base is not Ubuntu (ID=${ID:-})" >&2; exit 1; }
key=/usr/share/keyrings/ubuntu-archive-keyring.gpg
[ -s "$key" ] || { echo "apt-ubuntu-snapshot.sh: the base has no $key" >&2; exit 1; }
list=/etc/apt/usnm-snapshot.list
for suite in "$VERSION_CODENAME" "$VERSION_CODENAME-updates" "$VERSION_CODENAME-security"; do
  echo "deb [signed-by=$key check-valid-until=no] https://snapshot.ubuntu.com/ubuntu/$snapshot $suite main universe"
done > "$list"
apt() {
  DEBIAN_FRONTEND=noninteractive apt-get \
    -o Dir::Etc::sourcelist="$list" -o Dir::Etc::sourceparts=- \
    -o Acquire::Retries=5 -o Acquire::http::Timeout=60 -o Acquire::https::Timeout=60 "$@"
}
# A refresh that loses one suite still exits 0 by default, and the install could then take an
# older version from the suites that did load, under the same snapshot label. Fail instead.
apt update --error-on=any
# The list is split into words on purpose.
# shellcheck disable=SC2086
apt install -y --no-install-recommends $packages
rm -rf /var/lib/apt/lists/*
