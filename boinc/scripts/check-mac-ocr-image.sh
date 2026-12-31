#!/usr/bin/env bash
# Run a published usnm_ocr version on a Mac as BOINC would, with a pause and a restart.
# See check_mac_ocr_image.py. For a disposable Mac such as a CI runner, never a volunteer's: it
# installs Podman and puts files where BOINC's installer puts them.
#
#   check-mac-ocr-image.sh --version 1.14
set -euo pipefail
version=
while [ $# -gt 0 ]; do
  case "$1" in
    --version) version=${2:?}; shift 2 ;;
    *) version=; break ;;
  esac
done
[ -n "$version" ] || { sed -n '2,6s/^# \{0,1\}//p' "$0" >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd)
data='/Library/Application Support/BOINC Data'
home='/Library/Application Support/BOINC podman'
[ ! -e "$data" ] && [ ! -e "$home" ] || { echo "BOINC is installed here: use a disposable Mac" >&2; exit 1; }
podman_version=5.8.11
case $(uname -m) in
  x86_64) arch=amd64 sha=a564e3ebb73dba10ae581781a02c3eec1b0c52bcd22b87051e9a3e68a65de308 ;;
  arm64) arch=arm64 sha=884d355fd114222b5168e598dd35d525d19039bc5d671f832085f692bc319c5c ;;
  *) echo "unexpected processor" >&2; exit 1 ;;
esac
work=$(mktemp -d "$HOME/mac-ocr-image.XXXXXX")
curl -fsSL --retry 4 --retry-all-errors -o "$work/podman.pkg" \
  "https://github.com/containers/podman/releases/download/v$podman_version/podman-installer-macos-$arch.pkg"
echo "$sha  $work/podman.pkg" | shasum -a 256 -c -
sudo installer -pkg "$work/podman.pkg" -target /

# The wrapper runs Podman through BOINC's helper, whose second shell reads the arguments again.
# Without the user boinc_project, which the installer makes, the helper runs Podman as this user.
commit=$(sed -n 's/^ARG BOINC_COMMIT=//p' "$here/../images/base/Containerfile")
[[ $commit =~ ^[0-9a-f]{40}$ ]]
curl -fsS --retry 4 --retry-all-errors -o "$work/Run_Podman.cpp" "https://raw.githubusercontent.com/BOINC/boinc/$commit/client/Run_Podman.cpp"
clang++ -o "$work/Run_Podman" "$work/Run_Podman.cpp"
sudo mkdir -p "$data" "$home"
sudo chown "$(id -un)" "$data" "$home"
cp "$work/Run_Podman" "$data/"

# BOINC's own size for the VM is Podman's default: 2 GB of memory.
machine() { HOME=$home XDG_CONFIG_HOME=$home XDG_DATA_HOME=$home /opt/podman/bin/podman machine "$@"; }
sysctl -n machdep.cpu.brand_string hw.ncpu hw.memsize
machine init --cpus 2 --memory 2048 --volume "$work:$work"
machine start
exec python3 "$here/check_mac_ocr_image.py" --version "$version" --work "$work/check"
