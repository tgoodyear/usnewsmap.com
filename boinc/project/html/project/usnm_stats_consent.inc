<?php
// BOINC statistics export: every account is in it unless its owner opts out in project
// preferences (docs/boinc/design.md, Privacy).
//
// Once the STATSEXPORT consent type is enabled, db_dump exports only accounts whose latest
// consent row says yes, and the preferences form shows a missing row as an unticked box. So each
// account without a row gets one, marked source='default' and consent_not_required=1 because
// nobody ticked it. It is dated to the account's creation, so any choice made on the form is
// newer and wins. An account that already has a row is never touched.

require_once(__DIR__."/../inc/boinc_db.inc");

function usnm_stats_consent_defaults() {
    $db = BoincDb::get();
    $type = BoincConsentType::lookup("shortname='STATSEXPORT'");
    if (!$db || !$type) return false;
    $id = (int)$type->id;
    $missing = "FROM DBNAME.user u WHERE u.authenticator NOT LIKE 'deleted%' AND NOT EXISTS"
        ." (SELECT 1 FROM DBNAME.consent c WHERE c.userid=u.id AND c.consent_type_id=$id)";
    $any = $db->do_query("SELECT u.id $missing LIMIT 1");
    if (!$any) return false;
    if ($any->num_rows) {
        // Two default rows with one date would list the account twice in the export, so only one
        // caller inserts at a time.
        $lock = $db->do_query("SELECT GET_LOCK('DBNAME.stats_consent', 5) AS held");
        if (!$lock || !(int)$lock->fetch_object()->held) return false;
        $ok = $db->do_query("INSERT INTO DBNAME.consent (userid, consent_type_id, consent_time,"
            ." consent_flag, consent_not_required, source)"
            ." SELECT u.id, $id, u.create_time, 1, 1, 'default' $missing");
        $db->do_query("SELECT RELEASE_LOCK('DBNAME.stats_consent')");
        if (!$ok) return false;
    }
    // Enabled only after the rows exist: a dump in between would otherwise list nobody.
    return $type->enabled ? true : (bool)BoincConsentType::update("enabled=1 WHERE id=$id");
}
