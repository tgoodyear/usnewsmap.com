#!/usr/bin/env bash
# Install the fetch service (#1413) on its host from inputs the operator
# staged: the attested `usnm-ocr-worker` from an `ocr-worker-*` release and
# the four units beside this script, from the commit the release was built
# from.
#   install.sh --dir DIR --release TAG --binary-sha256 HEX \
#     --dest-root DIR [--dest-root DIR ...] --part-dir DIR [--dry-run]
# It starts and enables nothing, and never writes a database location: the
# operator fills in /etc/usnm/fetch.env and fetch-alerts.env. The binary's
# attestation must be checked by the operator before staging (README.md
# here); the digest given is checked again here. Run it again with another
# release to update or roll back: each release keeps its own directory.
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
DIR="" RELEASE="" SHA="" PART="" DRY_RUN=false
ROOTS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR=${2:-}; shift 2 ;;
    --release) RELEASE=${2:-}; shift 2 ;;
    --binary-sha256) SHA=${2:-}; shift 2 ;;
    --dest-root) ROOTS+=("${2:-}"); shift 2 ;;
    --part-dir) PART=${2:-}; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    *) die "unknown option $1" ;;
  esac
done
UNITS="usnm-fetch@.service usnm-fetch@.timer usnm-fetch-alerts@.service usnm-fetch-alerts@.timer"
# A path that can stand in a unit file and an environment file as it is.
plain_path() { [[ $1 =~ ^(/[A-Za-z0-9._-]+)+$ ]] && [[ ! $1 =~ /\.\.?(/|$) ]]; }
[ "$(id -u)" = 0 ] || die "run as root on the fetch host"
[[ $RELEASE =~ ^ocr-worker-[0-9]{8}-[0-9a-f]{7}$ ]] || die "invalid release"
[[ $SHA =~ ^[0-9a-f]{64}$ ]] || die "invalid verified binary digest"
[ "${#ROOTS[@]}" -gt 0 ] || die "missing --dest-root"
for root in "${ROOTS[@]}"; do
  plain_path "$root" || die "destination root must be an absolute path of letters, digits, '.', '_' and '-': $root"
  [ -d "$root" ] && [ ! -L "$root" ] || die "destination root is not a directory: $root"
done
plain_path "$PART" || die "--part-dir must be an absolute path of letters, digits, '.', '_' and '-'"
[ ! -L "$PART" ] || die "--part-dir is a link"
[ -d "$DIR" ] && [ ! -L "$DIR" ] || die "missing staging directory"
for f in usnm-ocr-worker $UNITS; do
  [ -f "$DIR/$f" ] && [ ! -L "$DIR/$f" ] || die "missing staged regular file $f"
done
[ "$(sha256sum "$DIR/usnm-ocr-worker" | cut -d' ' -f1)" = "$SHA" ] || die "binary digest differs"
roots=$(IFS=,; echo "${ROOTS[*]}")
ENVFILE=/etc/usnm/fetch.env
if [ -e "$ENVFILE" ]; then
  grep -Fxq "USNM_FETCH_DEST_ROOTS=$roots" "$ENVFILE" && grep -Fxq "USNM_FETCH_PART_DIR=$PART" "$ENVFILE" ||
    die "existing $ENVFILE names other directories; refusing to overwrite"
fi
# A pattern: any queue's pass.
if systemctl is-active --quiet 'usnm-fetch@*.service'; then
  die "a fetch pass is running; stop its timer and wait for the pass to end before replacing its inputs"
fi
if [ "$DRY_RUN" = true ]; then
  echo "validated $RELEASE ($SHA); would install the fetch user, binary and units for $roots; nothing started"
  exit 0
fi
getent group usnm-fetch > /dev/null || groupadd --system usnm-fetch
if ! id usnm-fetch > /dev/null 2>&1; then
  useradd --system --gid usnm-fetch --home-dir /var/lib/usnm-fetch \
    --no-create-home --shell /usr/sbin/nologin usnm-fetch
fi
install -d -m 0755 "/usr/local/lib/usnm-ocr-worker/$RELEASE" /etc/usnm \
  /etc/systemd/system/usnm-fetch@.service.d
# The client certificates and keys of the two database roles go here.
install -d -m 0750 -o root -g usnm-fetch /etc/usnm/fetch
[ -d "$PART" ] || install -d -m 0750 -o usnm-fetch -g usnm-fetch "$PART"
for root in "${ROOTS[@]}"; do
  runuser -u usnm-fetch -- test -w "$root" || die "the service user cannot write $root"
done
runuser -u usnm-fetch -- test -w "$PART" || die "the service user cannot write $PART"
install -m 0755 "$DIR/usnm-ocr-worker" "/usr/local/lib/usnm-ocr-worker/$RELEASE/usnm-ocr-worker"
ln -sfn "/usr/local/lib/usnm-ocr-worker/$RELEASE/usnm-ocr-worker" /usr/local/bin/usnm-ocr-worker
for f in $UNITS; do
  install -m 0644 "$DIR/$f" /etc/systemd/system/
done
# What a pass may write: the roots and the partial downloads, nothing else.
paths="${ROOTS[*]} $PART"
DROPIN=/etc/systemd/system/usnm-fetch@.service.d/paths.conf
printf '# Written by scripts/onprem/fetch/install.sh.\n[Unit]\nRequiresMountsFor=%s\n\n[Service]\nReadWritePaths=%s\n' \
  "$paths" "$paths" > "$DROPIN.new"
chmod 0644 "$DROPIN.new"
mv "$DROPIN.new" "$DROPIN"
if [ ! -e "$ENVFILE" ]; then
  (
    umask 027
    cat > "$ENVFILE" <<ENV
# The fetch service's settings (scripts/onprem/fetch/README.md). A pass does
# not start until the three commented names are set.
#USNM_FETCH_DB=postgres://<host>:<port>/<database>?user=fetch_service&sslcert=/etc/usnm/fetch/fetch_service.crt&sslkey=/etc/usnm/fetch/fetch_service.key&sslrootcert=/etc/usnm/fetch/ca.crt
#USNM_FETCH_EGRESS=<a name for the address requests leave from>
#USNM_FETCH_OWNER=<this host's name among fetchers>
USNM_FETCH_PART_DIR=$PART
USNM_FETCH_OUT=${ROOTS[0]}
USNM_FETCH_DEST_ROOTS=$roots
ENV
  )
  chown root:usnm-fetch "$ENVFILE"
fi
ALERTS=/etc/usnm/fetch-alerts.env
if [ ! -e "$ALERTS" ]; then
  (
    umask 027
    cat > "$ALERTS" <<ENV
# The alert check's settings. It does not run until the database is set.
#USNM_FETCH_DB=postgres://<host>:<port>/<database>?user=dash_reader&sslcert=/etc/usnm/fetch/dash_reader.crt&sslkey=/etc/usnm/fetch/dash_reader.key&sslrootcert=/etc/usnm/fetch/ca.crt
ENV
  )
  chown root:usnm-fetch "$ALERTS"
fi
systemctl daemon-reload
echo "fetch service installed: $RELEASE"
echo "no pass or timer was started; set the commented names in $ENVFILE and $ALERTS first"
