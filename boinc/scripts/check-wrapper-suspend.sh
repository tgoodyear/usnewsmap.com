#!/usr/bin/env bash
# Run check_wrapper_suspend.py on a docker_wrapper (#2796), as a user of its own whom this script
# creates. For a disposable machine with systemd and Podman, such as a CI runner.
#
#   check-wrapper-suspend.sh --expect frozen|killed|paused [--runtime crun|runc] --image IMAGE
#   check-wrapper-suspend.sh --expect all --wrapper DOCKER_WRAPPER
#
# --image, --wrapper: the server image that holds the wrapper, or the wrapper itself.
# frozen, killed: as the packaged Linux BOINC service runs it, with no systemd user session.
# paused: as a user with a lingering one, as boinc/scripts/setup_volunteer.py sets up.
# --runtime: what Podman starts containers with, instead of its default (#2748).
# all: each way with crun, and frozen and paused with runc too, at the same time.
set -euo pipefail
usage() { sed -n '2,13s/^# \{0,1\}//p' "$0" >&2; exit 2; }
expect='' image='' wrapper='' runtime=''
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || usage
  case $1 in
    --expect) expect=$2 ;;
    --image) image=$2 ;;
    --wrapper) wrapper=$2 ;;
    --runtime) runtime=$2 ;;
    *) usage ;;
  esac
  shift 2
done
[ -n "$expect" ] || usage
# One of the two, not both.
[ -n "$image$wrapper" ] && { [ -z "$image" ] || [ -z "$wrapper" ]; } || usage
if [ "$expect" = all ]; then
  [ -z "$runtime" ] || usage
  logs=$(mktemp -d)
  ways=(frozen-crun killed-crun paused-crun frozen-runc paused-runc) jobs=() failed=0
  for way in "${ways[@]}"; do
    "$0" --expect "${way%-*}" --runtime "${way#*-}" ${image:+--image "$image"} ${wrapper:+--wrapper "$wrapper"} > "$logs/$way.log" 2>&1 &
    jobs+=("$!")
  done
  for job in "${jobs[@]}"; do wait "$job" || failed=1; done
  for way in "${ways[@]}"; do echo "::group::$way"; cat "$logs/$way.log"; echo "::endgroup::"; done
  (cd "$logs" && grep -HE '^FAIL|failed$' "${ways[@]/%/.log}") || true
  exit "$failed"
fi
user=usnm-suspend-$expect${runtime:+-$runtime}
here=$(cd "$(dirname "$0")" && pwd)

# useradd gives an ordinary user the subordinate ids rootless Podman needs.
sudo useradd --create-home --shell /usr/sbin/nologin "$user"
home=/home/$user
uid=$(id -u "$user")
if [ -n "$image" ]; then
  container=$(docker create "$image")
  docker cp -q "$container:/usr/local/lib/usnm-boinc/docker_wrapper" - | sudo tar -x -C "$home"
  docker rm "$container" > /dev/null
else
  sudo install -m 755 "$wrapper" "$home/docker_wrapper"
fi
sudo install -m 644 "$here/check_wrapper_suspend.py" "$here/check_old_podman.py" "$home"
sudo chown "$user:" "$home/docker_wrapper"
podman --version

check=(python3 -I -u "$home/check_wrapper_suspend.py" --expect "$expect" --wrapper "$home/docker_wrapper" --work "$home/work"
  ${runtime:+--runtime "$runtime"})
# The settings of Debian's and Ubuntu's boinc-client.service that matter to Podman.
service=(-p "User=$user" -p "WorkingDirectory=$home" -p ProtectSystem=strict -p ProtectControlGroups=true
  -p "ReadWritePaths=$home /tmp /var/tmp")
if [ "$expect" = paused ]; then
  sudo loginctl enable-linger "$user"
  service=(-p "User=$user" -p "WorkingDirectory=$home" --setenv "XDG_RUNTIME_DIR=/run/user/$uid"
    --setenv "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus")
fi
sudo systemd-run --quiet --wait --pipe --collect "${service[@]}" "${check[@]}"
