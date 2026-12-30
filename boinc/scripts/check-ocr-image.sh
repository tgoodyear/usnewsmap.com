#!/usr/bin/env bash
# Run a real OCR image under the wrapper volunteers get, with a pause and a restart (#2796, #2748).
# See check_ocr_image.py. For a disposable x86-64 machine with systemd, Docker and Podman, such as a
# CI runner: it creates three users and leaves them there.
#
#   check-ocr-image.sh --image IMAGE --wrapper DOCKER_WRAPPER [--wrapper-tests yes]
#   check-ocr-image.sh --version 1.14 [--wrapper-tests yes]
#
# --image: a local or public image, with this checkout's boinc/apps/job.toml.
# --version: a published usnm_ocr version, also one on hold, with its own files from the project.
# --wrapper-tests yes: first run check-wrapper-suspend.sh, the wrapper's own tests for pauses and
#   limits, on the same wrapper. That takes about 20 minutes more.
#
# The image first reads the pages with Docker and no wrapper, as the reference. Then three runs at
# once: `frozen` and `killed` as the packaged Linux BOINC service, `paused` with a user session.
set -euo pipefail
usage() { sed -n '2,16s/^# \{0,1\}//p' "$0" >&2; exit 2; }
image='' wrapper='' version='' wrapper_tests=no
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || usage
  case $1 in
    --image) image=$2 ;;
    --wrapper) wrapper=$2 ;;
    --version) version=$2 ;;
    --wrapper-tests) wrapper_tests=$2 ;;
    *) usage ;;
  esac
  shift 2
done
[[ $wrapper_tests =~ ^(yes|no)$ ]] || usage
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
chmod 755 "$work"
mkdir "$work/files" "$work/reference"
if [ -n "$version" ]; then
  [ -z "$image$wrapper" ] && [[ $version =~ ^[0-9]+\.[0-9]+$ ]] || usage
  released=usnm_ocr_${version}_x86_64-pc-linux-gnu_docker
  get() { curl -fsS --retry 4 --retry-all-errors --max-time 120 -o "$work/files/$1" "https://boinc.usnewsmap.com/usnmocr_download/$2"; }
  get docker_wrapper "docker_wrapper_$released"
  get Dockerfile "Dockerfile_$released"
  get job.toml "job_$released.toml"
  image=$(sed -n 's/^FROM //p' "$work/files/Dockerfile")
  [[ $image =~ ^ghcr\.io/tgoodyear/usnm-boinc-worker@sha256:[0-9a-f]{64}$ ]] || { echo "unexpected image: $image" >&2; exit 1; }
  docker pull --quiet "$image"
else
  [ -n "$image" ] && [ -n "$wrapper" ] || usage
  cp "$wrapper" "$work/files/docker_wrapper"
  cp "$here/../apps/job.toml" "$work/files/job.toml"
  echo "FROM $image" > "$work/files/Dockerfile"
  # Podman has its own store, one for each user, and no registry has this image yet.
  docker save --output "$work/files/image.tar" "$image"
fi
chmod -R a+rX "$work/files"
failed=0
if [ "$wrapper_tests" = yes ]; then
  "$here/check-wrapper-suspend.sh" --expect all --wrapper "$work/files/docker_wrapper" || failed=1
fi
# The engine and the English model of this image, which may not be the ones of this checkout.
tesseract=$(docker run --rm --network=none "$image" tesseract --version 2>&1 | sed -n 's/^tesseract v\{0,1\}//p')
model=$(docker run --rm --network=none "$image" sh -c 'sha256sum "$TESSDATA_PREFIX/eng.traineddata"' | cut -d ' ' -f 1)
python3 "$here/check_ocr_image.py" bundle --out "$work/reference" --tesseract "$tesseract" --model-sha256 "$model"
create_args=$(python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["create_args"])' "$work/files/job.toml")
read -ra options <<< "$create_args"
echo "reference run of $image"
time docker run --rm "${options[@]}" -v "$work/reference:/work" "$image"

# run WAY: check_ocr_image.py as a user of its own.
run() {
  local way=$1 user=usnm-image-$1 home=/home/usnm-image-$1 uid archive=() service
  # useradd gives an ordinary user the subordinate ids rootless Podman needs.
  sudo useradd --create-home --shell /usr/sbin/nologin "$user"
  uid=$(id -u "$user")
  sudo install -m 644 "$here"/{check_ocr_image,check_wrapper_suspend,check_old_podman,native_test_bundle}.py "$home"
  [ ! -e "$work/files/image.tar" ] || archive=(--archive "$work/files/image.tar")
  # The settings of Debian's and Ubuntu's boinc-client.service that matter to Podman.
  service=(-p ProtectSystem=strict -p ProtectControlGroups=true -p "ReadWritePaths=$home /tmp /var/tmp")
  if [ "$way" = paused ]; then
    sudo loginctl enable-linger "$user"
    service=(--setenv "XDG_RUNTIME_DIR=/run/user/$uid" --setenv "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus")
  fi
  sudo systemd-run --quiet --wait --pipe --collect -p "User=$user" -p "WorkingDirectory=$home" "${service[@]}" \
    python3 -I -u "$home/check_ocr_image.py" run --expect "$way" --reference "$work/reference" "${archive[@]}" \
    --wrapper "$work/files/docker_wrapper" --dockerfile "$work/files/Dockerfile" --job-toml "$work/files/job.toml" \
    --work "$home/work"
}
ways=(paused frozen killed) jobs=()
for way in "${ways[@]}"; do
  run "$way" > "$work/$way.log" 2>&1 &
  jobs+=("$!")
done
for job in "${jobs[@]}"; do wait "$job" || failed=1; done
for way in "${ways[@]}"; do echo "::group::$way"; cat "$work/$way.log"; echo "::endgroup::"; done
(cd "$work" && grep -HE '^FAIL|failed$' "${ways[@]/%/.log}") || true
rm -f "$work/files/image.tar"
exit "$failed"
