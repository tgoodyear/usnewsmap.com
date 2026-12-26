#!/usr/bin/env python3
"""Fix what BOINC's own PHP gets wrong once the site sends email (docs/boinc/server/email.md).

Run at image build on the pinned source; entrypoint.sh copies the files to the project. Each text
must be there exactly once, so a new BOINC version that changes one stops the build."""
import argparse
from pathlib import Path

# (file under html/, stock text, replacement)
EDITS = (
    # The daily summary has no case for new threads in a subscribed forum, and deletes the notice.
    ("ops/notify.php",
     """            $x = subscribed_thread_email_line($notify);
            break;
""",
     """            $x = subscribed_thread_email_line($notify);
            break;
        case NOTIFY_SUBSCRIBED_FORUM:
            $x = subscribed_forum_email_line($notify);
            break;
"""),
    # The summary is built from adjacent rows of one account, but the query has no order.
    ("ops/notify.php",
     """notify.create_time > $t";
""",
     """notify.create_time > $t order by notify.userid, notify.id";
"""),
    # A forum post emails its subscribers one after another. If the mail relay is slow, stop after
    # 20 seconds in one page load; each message can still take its own time limit.
    ("inc/email.inc",
     """        return mail($email_addr, $subject, $body, $headers);
""",
     """        static $mail_seconds = 0;
        if (PHP_SAPI != "cli" && $mail_seconds > 20) {
            error_log("usnm-boinc mail: skipped, 20 seconds already spent on email in this page load");
            return false;
        }
        $started = microtime(true);
        $sent = mail($email_addr, $subject, $body, $headers);
        $mail_seconds += microtime(true) - $started;
        return $sent;
"""),
    # The old address gets the link that undoes an address change. Send it even if the message to
    # the new address fails.
    ("inc/email.inc",
     """    return send_email($user, $subject, $body_new) && """
     """send_email($user, $subject, $body_old, null, $user->previous_email_addr);
""",
     """    $old_sent = send_email($user, $subject, $body_old, null, $user->previous_email_addr);
    return send_email($user, $subject, $body_new) && $old_sent;
"""),
    # The privacy policy, now that Cloudflare delivers the site's email.
    ("user/info.php",
     "This address will not be shown on the %1 web site or shared with organizations.",
     "This address will not be shown on the %1 web site. Cloudflare delivers our email, so it "
     "receives your address and the text of each message we send you. We do not share your address "
     "with other organizations."),
    ("user/info.php",
     "Private messages sent on the %1 web site are visible only to the sender and recipient.",
     "Private messages sent on the %1 web site are shown only to the sender and recipient. If the "
     "recipient gets email about private messages, that email goes through Cloudflare. It has the "
     "sender's name and the subject, and an immediate email also has the message."),
)


def patch(html):
    texts = {}
    for name, stock, replacement in EDITS:
        text = texts.get(name) or (html / name).read_text(encoding="utf-8")
        if text.count(stock) != 1:
            raise SystemExit(f"patch-site-email: {name}: expected this text once, "
                             f"found it {text.count(stock)} times: {stock!r}")
        texts[name] = text.replace(stock, replacement)
    for name, text in texts.items():
        (html / name).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--html", type=Path, required=True, help="BOINC's html directory")
    patch(parser.parse_args().html)
