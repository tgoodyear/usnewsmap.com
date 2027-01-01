#!/usr/bin/env bash
# Container entrypoint for the stock BOINC server image.
#
#   --serve              (default) wait for the project, render config.xml into tmpfs, start
#                        Apache and the daemons under supervisord
#   --init-project       create the schema and the project
#                        tree on the share with the stock make_project, register the app
#   --ensure-project     lifecycle job: skip a completed init; otherwise initialise safely
#   --make-upload-keys --dir DIR
#                        write upload_private and upload_public into DIR
#   --ensure-secrets     the secrets job (infra/boinc/modules/secrets-job.bicep): create
#                        mysql-runtime-password and the upload key pair in Key Vault, each only
#                        if absent. A failed lookup stops the job; it is never read as absence
#
# UNVERIFIED: none of this has run; see docs/boinc/apps/images.md.
set -euo pipefail
mode=serve keydir=""
while [ $# -gt 0 ]; do
  case "$1" in
    --serve) mode=serve; shift ;;
    --init-project) mode=init-project; shift ;;
    --ensure-project) mode=ensure-project; shift ;;
    --make-upload-keys) mode=make-upload-keys; shift ;;
    --ensure-secrets) mode=ensure-secrets; shift ;;
    --dir) [ $# -ge 2 ] || { echo "--dir needs a value" >&2; exit 2; }; keydir="$2"; shift 2 ;;
    *) echo "entrypoint.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ "$mode" = make-upload-keys ]; then
  [ -n "$keydir" ] || { echo "--make-upload-keys needs --dir DIR" >&2; exit 2; }
  umask 077
  exec /usr/local/boinc/lib/crypt_prog -genkey 1024 "$keydir/upload_private" "$keydir/upload_public"
fi

if [ "$mode" = ensure-secrets ]; then
  # shellcheck source=secrets.sh
  . /usr/local/lib/usnm-boinc/secrets.sh
  ensure_secrets
  exit 0
fi

# shellcheck source=lib.sh
. /usr/local/lib/usnm-boinc/lib.sh

init_project() {
  local marker="$PROJ/.usnm-initialised" mycnf="$SECRETS/mysql-admin.cnf" scratch="$SECRETS/scratch"
  [ ! -e "$marker" ] || fail "$PROJ is already initialised ($marker exists); refusing to run make_project again"
  if [ -e "$PROJ" ]; then
    [ -d "$PROJ" ] && [ -z "$(find "$PROJ" -mindepth 1 -maxdepth 1 -print -quit)" ] ||
      fail "$PROJ contains an incomplete project; refusing destructive automatic recovery"
  fi
  mkdir "$SHARE_DIR/.usnm-init.lock" || fail "another project initialisation holds the init lock"
  trap 'rmdir "$SHARE_DIR/.usnm-init.lock"' EXIT
  mkdir -p "$SECRETS"; chmod 700 "$SECRETS"
  kv_get mysql-admin-password "$SECRETS/db-admin"
  kv_get mysql-runtime-password "$SECRETS/db-runtime"
  (umask 077; { echo '[client]'; echo "host=$DB_HOST"; echo "user=$DB_ADMIN_USER"; echo "password=$(cat "$SECRETS/db-admin")"; } > "$mycnf")
  # make_project creates the database and the schema, and (as a side effect of its library)
  # a code-signing key pair and an upload key pair. Both go to a scratch directory that is
  # deleted below: the real upload keys come from Key Vault and the code-signing private key
  # must never exist on this server.
  mkdir -p "$scratch"
  # Removed on any exit, including a make_project failure under set -e.
  # Expanded now: the locals are gone by the time an EXIT trap runs under set -u.
  # shellcheck disable=SC2064 # expanded on purpose (see above)
  trap "rm -rf '$scratch' '$PROJ/keys'; rmdir '$SHARE_DIR/.usnm-init.lock'" EXIT
  # Never drop an existing database or overwrite a partial project during deployment.
  # make_project reads $USER, which a container is not given.
  (cd "$BOINC_SRC" && USER="${USER:-$(id -un)}" tools/make_project --no_query --srcdir "$BOINC_SRC" \
      --project_root "$PROJ" --key_dir "$scratch" \
      --url_base "https://$MASTER_HOST/" --html_user_url "https://$MASTER_HOST/$PROJECT/" \
      --html_ops_url "https://$MASTER_HOST/${PROJECT}_ops/" --project_host "$MASTER_HOST" \
      --db_host "$DB_HOST" --db_name "$DB_NAME" --db_user "$DB_ADMIN_USER" \
      --db_passwd "$(cat "$SECRETS/db-admin")" --user_name boincadm \
      "$PROJECT" 'usnewsmap OCR')
  rm -rf "$scratch" "$PROJ/config.xml" "$PROJ/keys"
  trap 'rmdir "$SHARE_DIR/.usnm-init.lock"' EXIT
  # The run-time user needs no schema rights. UNVERIFIED that these grants are enough.
  local rt; rt="$(cat "$SECRETS/db-runtime")"
  mysql --defaults-extra-file="$mycnf" --ssl --ssl-verify-server-cert \
    --ssl-ca=/usr/local/share/usnm/mysql-ca.pem <<SQL
CREATE USER IF NOT EXISTS '$DB_RUNTIME_USER'@'%' IDENTIFIED BY '$rt';
ALTER USER '$DB_RUNTIME_USER'@'%' IDENTIFIED BY '$rt';
GRANT SELECT, INSERT, UPDATE, DELETE ON \`$DB_NAME\`.* TO '$DB_RUNTIME_USER'@'%';
SQL
  fetch_secrets
  render_config
  cp "$TEMPLATES/project.xml" "$PROJ/project.xml"
  cp "$TEMPLATES/plan_class_spec.xml" "$PROJ/plan_class_spec.xml"
  # xadd, then the declared weight of each app it added (register-apps.php).
  (cd "$PROJ" && php "$TEMPLATES/register-apps.php")
  mkdir -p "$SHARE_DIR/handoff"
  chown -R boincadm:boincadm "$PROJ" "$SHARE_DIR/handoff" 2>/dev/null || log "chown on the share failed (UNVERIFIED semantics, design.md 2.3)"
  rm -f "$SECRETS/db-admin" "$mycnf"
  touch "$marker"
  log "project $PROJECT initialised"
}

# project_tree: fixes to the project tree on the share, safe to repeat at every start.
# - make_project made only cache/00..80 of the 256 the pages hash into (seen 2026-10-13);
# - the stock project.inc names the project "REPLACE WITH PROJECT NAME";
# - plan_class_spec.xml was copied once by init, so a changed template (the 9.0 client
#   minimum, 2026-10-14) never reached the share;
# - bin/feeder was copied once by make_project, so a scheduler patch it links (the Intel GPU
#   resource type, #736) never reached it. The daemons start after this, from the new copy.
# - copied files arrive group-writable, so the code trees are locked again last.
project_tree() {
  local i page inc="$PROJ/html/project/project.inc" cache_inc="$PROJ/html/project/cache_parameters.inc"
  python3 "$TEMPLATES/refresh-scheduler.py" --source "$BOINC_SRC/sched/cgi" --target "$PROJ/cgi-bin/cgi"
  # The previous revision's feeder holds bin/feeder open until it stops, and the SMB share
  # refuses to replace an open file; failing here would stop the new revision from ever
  # starting (2026-10-18). Keep the old feeder; the next start after the old revision is gone
  # replaces it.
  python3 "$TEMPLATES/refresh-scheduler.py" --source "$BOINC_SRC/sched/feeder" --target "$PROJ/bin/feeder" ||
    echo "usnm-boinc: warning: bin/feeder is in use by another revision; keeping the old feeder until the next start" >&2
  python3 "$TEMPLATES/refresh-plan-policy.py" --source "$TEMPLATES/plan_class_spec.xml" --target "$PROJ/plan_class_spec.xml"
  for i in $(seq 0 255); do mkdir -p "$PROJ/html/cache/$(printf %02x "$i")"; done
  sed -i -e 's|"REPLACE WITH PROJECT NAME"|"usnewsmap OCR"|' \
    -e 's|"REPLACE WITH COPYRIGHT HOLDER"|"Trevor Goodyear"|' "$inc"
  if [ -f "$cache_inc" ]; then
    sed -i -e "s|define('STATUS_PAGE_TTL', 3600);|define('STATUS_PAGE_TTL', 60);|" "$cache_inc"
  fi
  # Stock pages the image patches (patch-site-email.py, patch-status-trials.py); make_project
  # copied them only once.
  for page in inc/email.inc ops/notify.php user/info.php user/server_status.php; do
    cp "$BOINC_SRC/html/$page" "$PROJ/html/$page"
  done
  # The project's own web pages ship in the image, so a rollout updates them; overwrites the
  # copies on the share, never deletes stock files.
  cp -R "$TEMPLATES/html/." "$PROJ/html/"
  mkdir -p "$PROJ/html/user/.well-known"
  cp -R "$TEMPLATES/well-known/." "$PROJ/html/user/.well-known/"
  # Keep stock project settings while replacing its low-resolution badge/footer.
  sed -i 's/^function project_footer(/function stock_project_footer(/' "$inc"
  if ! grep -Fq 'require_once(__DIR__ . "/usnm_footer.inc");' "$inc"; then
    sed -i '/^<?php$/a require_once(__DIR__ . "/usnm_footer.inc");' "$inc"
  fi
  lock_code_trees
}

serve() {
  local marker="$PROJ/.usnm-initialised" placeholder=""
  if [ ! -e "$marker" ]; then
    log "project not initialised; answering the probe until init-project has run"
    python3 - <<'PY' &
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"not initialised\n")
http.server.HTTPServer(("", 80), H).serve_forever()
PY
    placeholder=$!
    until [ -e "$marker" ]; do sleep 10; done
    kill "$placeholder"; wait "$placeholder" 2>/dev/null || true
  fi
  fetch_secrets
  fetch_mail_relay
  render_config
  project_tree
  sed -e "s|@PROJ@|$PROJ|g" -e "s|@PROJECT@|$PROJECT|g" -e "s|@MASTER_HOST@|$MASTER_HOST|g" \
    "$TEMPLATES/apache-project.conf.template" > /etc/apache2/conf-enabled/boinc-project.conf
  exec /usr/bin/supervisord -n -c "$TEMPLATES/supervisord.conf"
}

case "$mode" in
  init-project) init_project ;;
  ensure-project)
    if [ -e "$PROJ/.usnm-initialised" ]; then
      [ -f "$PROJ/html/inc/boinc_db.inc" ] && [ -x "$PROJ/bin/xadd" ] ||
        fail "initialisation marker exists but the project tree is incomplete"
      log "project $PROJECT already initialised"
    else
      init_project
    fi ;;
  serve) serve ;;
esac
