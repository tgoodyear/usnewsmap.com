import { useEffect } from "react";
import { TITLES } from "../route";
import { Brand } from "../components/Brand";

const ext = { target: "_blank", rel: "noopener noreferrer" } as const;

/**
 * `/privacy`: what the site collects. Every statement here is checked
 * against the code and the deployment (09 §9.4.2); change them together.
 */
export default function PrivacyPage() {
  useEffect(() => {
    document.title = TITLES.privacy;
  }, []);
  return (
    <div className="app privacy-page">
      <header className="topbar">
        <Brand />
      </header>
      <main className="privacy">
        <h1>Privacy</h1>
        <p className="privacy-updated">Last updated 13 December 2026.</p>
        <p>
          US News Map has no accounts and sets no cookies. It shows no ads and runs no analytics or tracking scripts
          from other companies. Your browser's ordinary cache keeps copies of the site's files, as it does for any
          website.
        </p>
        <p>
          The site does keep three things in your browser's local storage. One is whether the place lists in the side
          panel are shown or hidden. Another is the words you mark right or wrong on a page's text view, saved per page
          so you can see what you marked. The third is a random key that goes with your marks, made the first time you
          mark a word. The place-list setting never leaves your browser. A mark and its key are sent to the server only
          at the moment you make the mark, as described under Word marks below. Nothing else reads any of them. Clear
          the site's data in your browser's settings to remove them.
        </p>

        <h2>Page views</h2>
        <p>When you open a page on this site, your browser sends the site's server a short page-view record with:</p>
        <ul>
          <li>
            the page's name and title (search, dataset details, privacy, OCR credits, blog or page not found), never
            your search or which blog post you read;
          </li>
          <li>
            the site that linked you here, cut down to its domain (for example https://www.google.com), or "direct" if
            there was none;
          </li>
          <li>any utm_source, utm_medium and utm_campaign tags in the link you followed.</li>
        </ul>
        <p>
          The server adds the page's fixed address (such as https://usnewsmap.com/datasets, with no search in it) and
          your browser family (such as Firefox) and device type (desktop, mobile or tablet), worked out from your
          browser's user agent. The user agent itself is not kept. The server then passes the record to Microsoft Azure
          Application Insights with your IP address. Azure uses the address to look up an approximate location (city,
          region and country), then stores 0.0.0.0 in its place. There is no user ID, session ID or other identifier
          that links page views to each other or to you.
        </p>
        <p>
          If your browser sends Do Not Track or Global Privacy Control, the site sends no page views, and the server
          discards any that arrive with either signal.
        </p>

        <h2>Word marks</h2>
        <p>
          When you mark a word right or wrong on a page's text view, your browser sends the server four things: the
          page's id, the word's id on that page, your verdict (right or wrong) and a random key kept in this browser. It
          sends no name, no search and no text, and nothing is sent unless you press Right or Wrong.
        </p>
        <p>
          The key is 32 random characters. Your browser makes it the first time you mark a word and keeps it in its
          local storage. It is not made from anything about you or your device, and it is not tied to a name or an
          account. The site uses it to count how many different browsers marked a word. Every mark from this browser
          carries the same key, so the marks from one browser can be linked to each other through it. To reset it, clear
          the site's data in your browser's settings. Your next mark then gets a new key with no link to the old one. If
          your browser sends Do Not Track or Global Privacy Control, or can't keep the key, your mark is sent without a
          key, and the server drops any key that arrives with either signal. Marks made before the key was added have
          none.
        </p>
        <p>
          The server stores each mark with its key, if it has one, and the day it arrived, never the time, and never
          with your IP address, browser details or location. Marks are stored in random order, so their order says
          nothing about who made them. Do Not Track and Global Privacy Control do not stop a mark, because you send it
          yourself. Mark nothing and nothing is sent. Only the site's maintainer can read the stored marks and their
          keys. As with every request, Cloudflare sees the request itself, as described below.
        </p>

        <h2>Check site</h2>
        <p>
          On check.usnewsmap.com you can help check OCR by saying which of two readings of a word matches the print. It
          has no accounts and sets no cookies. Every check-site page loads Cloudflare Turnstile, a browser check, which
          sees your IP address and browser details under the Cloudflare privacy policy linked below. Opening a language
          page runs the check, even if you never answer, and the site then gives your browser a random id, valid for 30
          days and kept in its local storage, so that each browser's answer to a word counts once. Local storage also
          keeps whether you turned letter names on.
        </p>
        <p>
          Each answer is stored with that random id, the time it arrived, the choice you made, whether the page's font
          loaded and whether letter names were showing. It is never stored with your IP address, browser details or
          location. Answers are kept indefinitely and published under CC0: each language page links a download that
          gives every word's readings, how many people chose each answer and the outcome, without the random ids. The
          check site runs on Cloudflare Workers, with the answers in Cloudflare D1 and the word images in Cloudflare R2,
          and it keeps Cloudflare Worker invocation logs, with request headers including IP addresses, for up to seven
          days, like the main site's.
        </p>
        <h2>Searches</h2>
        <p>
          The anonymous search log described below never stores the words you search for with your IP address or
          anything else about you. Cloudflare may retain the full request address, including search words, with your IP
          address as described below. The server keeps a record of each request it answers: the kind of request (such as
          search results or map places), its status and how long it took. These records leave out the page address, your
          search and your IP address. So that a repeated search is fast, the server caches search results for up to 14
          days. A cached result includes the search words but nothing about who searched.
        </p>
        <p>
          The site keeps the words of every search indefinitely, to understand what people look for. Each search is
          stored with only the filters you chose (such as dates, states and match type), the number of pages found and
          the day it happened. It is never stored with your IP address, browser details, location or any identifier. If
          your browser sends Do Not Track or Global Privacy Control, your searches are not recorded. Only the site's
          maintainer can read this record. If a list of searches is ever published, it will include only searches made
          at least five times.
        </p>
        <p>
          The sitemap lists site information and curated example pages, not searches taken from visitor logs. Each
          example has a descriptive URL and predefined search terms and filters. Previously published search links still
          work, but are no longer listed for indexing.
        </p>
        <p>
          To prioritize pages for improved OCR, the server may also keep the IDs of eligible newspaper pages shown in
          search results. It stores only page IDs grouped by day, not your search, filters, IP address or identity, and
          does not collect them when Do Not Track or Global Privacy Control is enabled. These IDs are used by the OCR
          system and the daily list is deleted after processing.
        </p>
        <p>
          To stop any one client from overloading the service, the server counts requests per IP address. It keeps a
          salted hash of the address in memory for this and never writes it anywhere.
        </p>

        <h2>Cloudflare</h2>
        <p>
          Requests to this site pass through Cloudflare before reaching our on-prem servers, with Microsoft Azure as the
          fallback when those servers are unavailable. Cloudflare terminates HTTPS and can see your IP address, the full
          address you request (including search words in a path or query string), and request headers. Cloudflare caches
          static files, versioned lookup data and, for about two weeks, the summary results of searches, stored with the
          search words but nothing about who searched. It does not cache lists of matching pages or this site's HTML
          pages. A later visitor making the same search gets the cached result from Cloudflare, and the site then
          reports the search to our servers, so it is still recorded as described above. Do Not Track and Global Privacy
          Control do not prevent this processing, but no search is reported or recorded when you use them.
        </p>
        <p>
          We enable Cloudflare Worker invocation logs to diagnose availability and failures. These operational logs
          retain request headers, including IP addresses, and geolocation. URL query strings are redacted, but paths and
          other request metadata are not anonymized. Cloudflare currently retains these invocation logs for up to seven
          days. They are separate from the anonymous search log described above, and Do Not Track or Global Privacy
          Control does not suppress these operational logs.
        </p>
        <p>
          Cloudflare may retain sampled security request records containing your IP address and the requested address
          for up to 31 days, visible to the maintainer. The exact fields available vary by Cloudflare's security
          features. It acts as a processor for customer logs and content passing through its network, and as a
          controller for other visitor information described in the{" "}
          <a href="https://www.cloudflare.com/privacypolicy/" {...ext}>
            Cloudflare privacy policy
          </a>
          . We disable optional Cloudflare analytics, content rewriting and cookie-based challenges for this site.
        </p>

        <h2>Storage and retention</h2>
        <p>
          Microsoft Azure processes and stores the site's reports in its East US 2 region (Virginia, United States).
          Page views, request records and the server's error reports are deleted after 90 days, and its other logs after
          30 days. The search words and the word marks described above, with their keys, are kept indefinitely. The
          on-prem servers also keep published search data, response caches, stored word marks and operational service
          journals; Cloudflare's records are separate as described above.
        </p>

        <h2>Legal basis</h2>
        <p>
          The site uses this data for aggregate statistics, such as visits per day and which sites send visitors, and to
          keep the service working. That is a legitimate interest, and the site's anonymous reports keep no IP address,
          cookie or identifier. The same legitimate interest covers using Cloudflare to deliver and protect the site.
          The site doesn't ask for consent because the only things it stores on your device are the place-list setting
          and your own marks described at the top of this page, which you set yourself, the random key for word marks,
          which it needs to count how many different browsers marked a word, and, on the check site, the random id and
          the letter-names setting described above, which it needs to count each browser's answer once. A word mark and
          its key are sent only when you make the mark.
        </p>

        <h2>Other sites</h2>
        <p>
          The map background uses OpenFreeMap data. Overview tiles, styles, sprites and fonts are hosted by this site.
          Detailed or out-of-area tiles and additional font ranges are requested from OpenFreeMap's servers, under the{" "}
          <a href="https://openfreemap.org/privacy/" {...ext}>
            OpenFreeMap privacy policy
          </a>
          . Newspaper pages open on the Library of Congress website, under the{" "}
          <a href="https://www.loc.gov/legal/security-copyright-and-privacy/privacy-policy/" {...ext}>
            Library of Congress privacy policy
          </a>
          .
        </p>

        <h2>Contact</h2>
        <p>
          US News Map is maintained by Trevor Goodyear. For questions about this page, use the contact form at{" "}
          <a href="https://goodyeartechnical.com/contact/" {...ext}>
            goodyeartechnical.com/contact
          </a>
          .
        </p>
      </main>
      <footer className="credits">
        <a href="/">Search</a> · <a href="/datasets">Dataset details</a> · <a href="/credits">OCR credits</a> ·{" "}
        <a href="/blog">Blog</a>
      </footer>
    </div>
  );
}
