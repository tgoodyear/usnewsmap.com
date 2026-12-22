#!/usr/bin/env bash
# Sets up the BOINC server's LAN listener (#1357) in the BOINC server container, as root, from a directory holding
# this directory's files. Safe to run again. The UniFi gateway's local DNS record is separate
# (docs/boinc/server/onprem.md, "LAN access").
#
#   lan-tls-setup.sh [--vault NAME]
#
# The TLS Key Vault name (the repository variable USNM_TLS_VAULT) is written to
# /etc/usnm-boinc/lan-tls.env, which the sync unit reads. Pass --vault, or set USNM_TLS_VAULT,
# or leave an existing file in place; with none of these, setup stops before changing anything.
set -euo pipefail
# The vault name from an existing EnvironmentFile, in the forms systemd accepts for a simple
# value: surrounding whitespace, and one pair of matching single or double quotes. A
# mismatched quote is left in place, so the name check refuses it.
read_env_vault() {
  local line value
  line=$(sed -n 's/^[[:space:]]*USNM_TLS_VAULT[[:space:]]*=//p' "$1" | tail -n 1)
  value=$(printf '%s' "$line" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
  if [[ $value =~ ^\"(.*)\"$ || $value =~ ^\'(.*)\'$ ]]; then value=${BASH_REMATCH[1]}; fi
  printf '%s' "$value"
}
[[ ${BASH_SOURCE[0]} = "$0" ]] || return 0
here=$(cd "$(dirname "$0")" && pwd)
env_file=/etc/usnm-boinc/lan-tls.env
vault=${USNM_TLS_VAULT:-} vault_flag=''
while [ $# -gt 0 ]; do
  case "$1" in
    --vault) [ $# -ge 2 ] || { echo "lan-tls-setup: --vault needs a value" >&2; exit 1; }
      vault=$2 vault_flag=1; shift 2 ;;
    *) echo "lan-tls-setup: unknown option $1" >&2; exit 1 ;;
  esac
done
if [ -z "$vault" ] && [ -z "$vault_flag" ] && [ -f "$env_file" ]; then
  vault=$(read_env_vault "$env_file")
fi
[ -n "$vault" ] || { echo "lan-tls-setup: the TLS Key Vault name is not set: pass --vault or set USNM_TLS_VAULT" >&2; exit 1; }
if ! [[ $vault =~ ^[A-Za-z][A-Za-z0-9-]{1,22}[A-Za-z0-9]$ && $vault != *--* ]]; then
  echo "lan-tls-setup: not a Key Vault name: 3-24 letters, digits and hyphens, starting with a letter, ending with a letter or digit, no two hyphens in a row" >&2
  exit 1
fi
install -d -m 0755 /etc/caddy /etc/usnm-boinc
printf 'USNM_TLS_VAULT=%s\n' "$vault" > "$env_file.new"
chmod 0644 "$env_file.new"
mv -f "$env_file.new" "$env_file"
# Our Caddyfile before the package: its stock one serves :80, which is Apache's.
install -m 0644 "$here/Caddyfile" /etc/caddy/Caddyfile
if ! dpkg -s caddy >/dev/null 2>&1; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq -o Dpkg::Options::=--force-confold caddy jq
fi
install -m 0644 "$here/lan-guard.nft" /etc/usnm-boinc/lan-guard.nft
install -m 0755 "$here/lan-tls-sync.sh" /usr/local/sbin/usnm-boinc-lan-tls-sync
install -m 0644 "$here/usnm-boinc-lan-guard.service" "$here/usnm-boinc-lan-tls.service" \
  "$here/usnm-boinc-lan-tls.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q usnm-boinc-lan-guard.service
# Reload, not restart: ExecReload swaps the table in one nft transaction, where a restart's
# ExecStop would delete it and briefly open port 80 to the LAN.
systemctl reload-or-restart usnm-boinc-lan-guard.service
# Without a certificate Caddy can't start, so keep it off until the sync installs one; the
# sync then enables and starts it. A listener that already has one is left running.
if [ ! -s /etc/usnm-boinc/lan-tls/fullchain.pem ]; then
  systemctl disable --now caddy >/dev/null 2>&1 || true
fi
systemctl enable --now usnm-boinc-lan-tls.timer
# Through the unit, so it never overlaps a timer run (the script also holds a lock).
systemctl start usnm-boinc-lan-tls.service
