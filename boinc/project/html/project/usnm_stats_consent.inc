<?php
// BOINC statistics export: every account is in it unless its owner opts out in project
// preferences (docs/boinc/design.md, Privacy).
//
// Once the STATSEXPORT consent type is enabled, db_dump exports only accounts whose latest
// consent row says yes, and the preferences form shows a missing row as an unticked box. So each
// account without a row gets one, marked source='default' and consent_not_required=1 because
// nobody ticked it. It is dated one second before the account's creation, so any choice made on
// the form is newer and wins. An account that already has a row is never touched.

require_once(__DIR__."/../inc/boinc_db.inc");
require_once(__DIR__."/../inc/util.inc");

// Insert the default for one account, or for every account without a row (null).
function usnm_stats_consent_insert($id, $userid) {
    $db = BoincDb::get();
    // A join, not a subquery: MySQL doesn't allow an INSERT's own table in a subquery.
    $missing = "FROM DBNAME.user u LEFT JOIN DBNAME.consent c ON c.userid=u.id AND c.consent_type_id=$id"
        ." WHERE c.userid IS NULL AND u.authenticator NOT LIKE 'deleted%'";
    if ($userid !== null) $missing .= " AND u.id=".(int)$userid;
    $any = $db->do_query("SELECT u.id $missing LIMIT 1");
    if (!$any) return false;
    if (!$any->num_rows) return true;
    // Two default rows with one date would list the account twice in the export, so only one
    // caller inserts at a time.
    $lock = $db->do_query("SELECT GET_LOCK('DBNAME.stats_consent', 5) AS held");
    if (!$lock || !(int)$lock->fetch_object()->held) return false;
    $ok = $db->do_query("INSERT INTO DBNAME.consent (userid, consent_type_id, consent_time,"
        ." consent_flag, consent_not_required, source)"
        ." SELECT u.id, $id, u.create_time-1, 1, 1, 'default' $missing");
    $db->do_query("SELECT RELEASE_LOCK('DBNAME.stats_consent')");
    return (bool)$ok;
}

// The hourly task: every account, then turn the consent type on.
function usnm_stats_consent_defaults() {
    $type = BoincConsentType::lookup("shortname='STATSEXPORT'");
    if (!$type) return false;
    $id = (int)$type->id;
    if (!usnm_stats_consent_insert($id, null)) return false;
    // Enabled only after the rows exist: a dump in between would otherwise list nobody.
    return $type->enabled ? true : (bool)BoincConsentType::update("enabled=1 WHERE id=$id");
}

// The preferences pages: only the account looking at them. An unticked box would opt the account
// out when it saves any other preference, so without the default the page stops.
function usnm_stats_consent_page() {
    $user = get_logged_in_user(false);
    if (!$user) return;
    $type = BoincConsentType::lookup("shortname='STATSEXPORT'");
    if ($type && !$type->enabled) return;  // no box is shown yet
    if (!$type || !usnm_stats_consent_insert((int)$type->id, $user->id)) {
        error_page("Your statistics export setting couldn't be read. Please try again in a minute.");
    }
}
