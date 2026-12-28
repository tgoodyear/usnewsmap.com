#!/usr/bin/env php
<?php
// The daily email summary task (config.xml.template): BOINC's notify.php, with the recipients'
// addresses kept out of the task's output file. mail.log has each message's result.
ob_start(function ($out) {
    return preg_replace('/^sending to .*$/m', 'summary handed to sendmail', $out);
});
require "./notify.php";
