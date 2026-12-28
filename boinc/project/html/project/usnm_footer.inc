<?php

function project_footer($show_return, $show_date, $prefix) {
    echo '<footer class="text-center" style="padding: 1.5rem 0;">';
    echo '<a href="https://boinc.berkeley.edu/">Powered by BOINC</a>';
    if ($show_date) {
        echo '<br><small>'.tra('Generated').' '.time_str(time()).'</small>';
    }
    echo '</footer>';
}

// Shown above the stock text on info.php (rules and privacy).
function project_rules_policies() {
    $prefs = url_base()."prefs.php?subset=project";
    echo "<h3>Statistics sites</h3>
    <p>Once a day this project publishes its statistics at <a href=\"/stats/\">/stats/</a>, where anyone can read them. BOINC statistics sites use them to show credit across projects. Your account is included unless you opt out.
    <p>For each account with credit, the files list the account name, country, website address if you gave one, team, credit, the date you joined and the ID that links your account across BOINC projects. For each computer with credit, they list an ID, its processor, memory, disk, operating system, time zone, speeds and credit. A computer is linked to your account only if you let this site show your computers. Email addresses, IP addresses and computer names are not in the files.
    <p>To opt out, open your <a href=\"$prefs\">project preferences</a>, choose Edit preferences, and clear the box about exporting your data to BOINC statistics sites. You and your computers are left out of the next daily export. Statistics sites may keep what they copied earlier. If you delete your account, the files list its ID and your computers' IDs, so that statistics sites can delete their copies. If you founded a team, your account name stays in the team list as its founder.
    ";
    return true;
}
