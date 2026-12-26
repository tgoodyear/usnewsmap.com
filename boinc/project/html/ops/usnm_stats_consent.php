#!/usr/bin/env php
<?php
// Hourly task (config.xml): gives new accounts the default statistics-export choice.
require_once("../inc/util_ops.inc");
require_once("../project/usnm_stats_consent.inc");

if (!usnm_stats_consent_defaults()) {
    fwrite(STDERR, "usnm_stats_consent: could not set the statistics-export defaults\n");
    exit(1);
}
