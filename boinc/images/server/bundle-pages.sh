#!/bin/sh
# CGI for a bundle's scans (apache-project.conf.template). The program reads the request from the
# environment. It is in the bridge image, which is the one that serves; without it the request
# gets 503, and the BOINC client asks again later.
if [ ! -x /usr/local/bin/usnm-boinc ]; then
  printf 'Status: 503 Service Unavailable\r\nContent-Type: text/plain\r\n\r\nnot available\n'
  exit 0
fi
# One request, one thread: the default is a thread for each CPU.
export TOKIO_WORKER_THREADS=1
exec /usr/local/bin/usnm-boinc bundle-pages serve --project "$USNM_PROJECT"
