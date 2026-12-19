# Security updates only, on the exact running image: the same upgrade and PHP and Apache floors
# as the server and bridge images, and no change to the project's code or files. This is the quick
# rollout after a Debian security advisory (docs/boinc/server/onprem.md, "Security updates"). There
# are no COPYs, so any directory is a context:
#
#   podman build --build-arg RUNTIME_IMAGE=<running image> --build-arg SECURITY_REFRESH=<date> \
#     -t localhost/usnm-boinc-bridge:<running tag>-security \
#     -f boinc/images/server/security-overlay.Containerfile boinc/images/server
#
# Where the build cannot start its own network (inside a container, "failed to read from
# slirp4netns sync pipe"), add --network=host: the build only downloads packages.
ARG RUNTIME_IMAGE
FROM ${RUNTIME_IMAGE}
# Debian security updates at build time (#969): the image this builds on is pinned, so its
# packages are frozen at whatever it was built with. A new SECURITY_REFRESH (a date) makes a
# cached build run this layer again. PHP_FLOOR and APACHE_FLOOR are the oldest php8.2 and
# apache2 the image may ship: DLA-4993-1 (17 December 2026)
# and DSA-6323-1 (CVE-2026-49975, 6 June 2026). The build fails below either; raise it after
# the next PHP or Apache advisory, here, in the other Containerfiles and in
# boinc/scripts/onprem/usnm-image-security-check.service.
ARG SECURITY_REFRESH=2026-12-17
ARG PHP_FLOOR=8.2.37-1~deb12u1
ARG APACHE_FLOOR=2.4.67-1~deb12u3
RUN echo "security refresh $SECURITY_REFRESH" \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get -y -o Dpkg::Options::=--force-confold upgrade \
 && rm -rf /var/lib/apt/lists/* \
 && php_version="$(dpkg-query -W -f='${Version}' php8.2-common)" \
 && if ! dpkg --compare-versions "$php_version" ge "$PHP_FLOOR"; then \
      echo "php8.2-common $php_version is older than $PHP_FLOOR" >&2; exit 1; fi \
 && apache_version="$(dpkg-query -W -f='${Version}' apache2)" \
 && if ! dpkg --compare-versions "$apache_version" ge "$APACHE_FLOOR"; then \
      echo "apache2 $apache_version is older than $APACHE_FLOOR" >&2; exit 1; fi
