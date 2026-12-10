# Research: example searches by language

Records the research behind the searches added for the home page's "Browse examples by language" list on 2026-12-09. Current definitions are in `web/src/examples.json`; this ledger is not rewritten when they change.

## Scope and method

Each language with pages in the index (`/v1/meta`, index `pages-v20261120-1`) has at least 10 example searches limited to its papers (`view.lang`), counting the language examples already in the file. Topics are events, people and institutions that each community's press covered, chosen from institutional references (Library of Congress, National Park Service, Smithsonian, National Archives, Britannica, ethnic-history archives) and searched in the papers' own language, script and period spelling.

Every search was run against the live aggregate API with its saved query, window and language, at no more than two concurrent requests. It was kept only when it returned matching pages from at least one place and the first and last snippets were read as on topic. Counts are matching pages, not articles, and are a dated observation.

Known limits:

- Hebrew has 3 searches: its 99 pages are one paper, the Rhode Island Israelite (1894-95), whose text is Yiddish with some English ([#2443](https://github.com/tgoodyear/usnewsmap.com/issues/2443)).
- Creek has 7: its 4 pages are one 1876 issue of the Indian Journal, in English.
- Several languages are one or two papers, so many searches find one place and few pages (Icelandic, Croatian, Swedish, Slovak, Serbian, Hungarian, Hawaiian, Dakota, Navajo). Choctaw, Navajo and much of the Dakota and Hawaiian corpus is English text on pages catalogued in that language.
- Japanese-script pages found are all from the 1942-45 camp papers; romanized queries match only English text.
- Many Britannica source URLs returned 403 to scripted checks and were not opened.

Language examples are left out of the home page's cards, which mix eras three to a row: most of these papers are from 1900-1929, and with them that era would hold more than a third of all examples. They are listed under both "Browse examples" sections, in the sitemap and in the cache warm-up like every example.

| Language   | Examples |
| ---------- | -------: |
| Cherokee   |       12 |
| Choctaw    |       12 |
| Creek      |        7 |
| Croatian   |       10 |
| Czech      |       13 |
| Dakota     |       13 |
| Danish     |       10 |
| English    |       10 |
| Finnish    |       12 |
| French     |       10 |
| German     |       11 |
| Hawaiian   |       10 |
| Hebrew     |        3 |
| Hungarian  |       12 |
| Icelandic  |       10 |
| Italian    |       10 |
| Japanese   |       14 |
| Lithuanian |       12 |
| Navajo     |       12 |
| Norwegian  |       11 |
| Polish     |       10 |
| Romanian   |       12 |
| Russian    |       11 |
| Serbian    |       14 |
| Slovak     |       12 |
| Slovenian  |       10 |
| Spanish    |       11 |
| Swedish    |       13 |
| Yiddish    |       11 |

## Queries changed after research

Every example's query must be unique (legacy `/search/<query>` links resolve to one example), so searches that repeated another's wording were narrowed and re-checked live:

| ID                               | Query                                                   | Pages / places |
| -------------------------------- | ------------------------------------------------------- | -------------: |
| `titanic-choctaw`                | `Titanic AND (okchaya OR chukka OR ship OR steamer)`    |          9 / 1 |
| `armistice-1918-choctaw`         | `armistice AND (Germany OR Kaiser OR Versailles)`       |          8 / 1 |
| `influenza-1918-choctaw`         | `influenza AND (epidemic OR quarantine OR deaths)`      |         28 / 1 |
| `titanic-czech`                  | `Titanic AND (loď OR lodi OR parník*)`                  |         44 / 3 |
| `influenza-1918-dakota`          | `influenza AND (epidemic OR quarantine OR agency)`      |         10 / 1 |
| `titanic-danish`                 | `Titanic AND (dampskib* OR isbjerg*)`                   |         11 / 1 |
| `fort-sumter-1861`               | `Sumter AND (Anderson OR Beauregard OR bombardment)`    |     2080 / 166 |
| `emancipation-proclamation-1862` | `Emancipation AND Proclamation AND (Lincoln OR slaves)` |     4435 / 163 |
| `titanic-finnish`                | `Titanic AND (laiva OR jäävuori* OR haaksirikko)`       |          3 / 1 |
| `sputnik-1957-finnish`           | `Sputnik AND (avaruu* OR satelliit* OR Venäjän)`        |          2 / 1 |
| `armistice-1918-french`          | `armistice AND (Foch OR Compiègne OR Allemagne)`        |         68 / 2 |
| `pearl-harbor-croatian`          | `"Pearl Harbor" AND (Japan* OR Amerik* OR rata)`        |         11 / 1 |
| `sputnik-croatian`               | `Sputnik AND (Zemlji OR mjesec OR umjetni*)`            |          1 / 1 |
| `titanic-norwegian`              | `Titanic AND (dampskib* OR isfjell* OR forlis*)`        |         54 / 3 |
| `titanic-slovenian`              | `Titanic AND (ladja OR ledeno* OR potonil*)`            |          1 / 1 |
| `titanic-swedish`                | `Titanic AND (ångaren OR isberg* OR förlist*)`          |          2 / 1 |
| `cherokee-syllabary-cherokee`    | `ᏣᎳᎩ AND (ᎠᏂ OR ᎠᎴ OR ᎾᏍᎩ)`                             |         93 / 1 |

| `cook-north-pole-claim-danish` | `Cook AND Nordpolen` | 30 / 2 |
| `copper-country-strike-1913-finnish` | `Calumet AND lakko` | 17 / 2 |
| `russo-japanese-peace-icelandic` | `Roosevelt AND Japan` | 6 / 1 |
| `andree-balloon-expedition-swedish` | `Andrée AND Ballong` | 3 / 1 |

A final replay of every saved aggregate, exactly as the site sends it, found four two-word searches that had been checked as both words anywhere on the page but are sent as an exact phrase, which matched nothing. They were rewritten with an explicit `AND` (the last four rows above). All 305 then return matching pages and places.

Titles and blurbs were then edited to the site's length limits; the ledger below keeps the queries as first verified.

## Ledger

### Choctaw (`cho`)

Choctaw: the 9,114 pages are one paper (De Queen Bee, De Queen, Arkansas, 1897-1922) plus 4 pages of the Indian Journal; text is English, so English queries used. Entries are national and Choctaw-Nation events as covered by that paper.

Source URLs: reachability curl-checked (200, or 403 from bot-blocking sites: britannica, densho, cdc, loc, si.edu); pages not read in full. okhistory.org entry ids not content-checked.

## maine-cuba-1898-choctaw

- query: `Maine AND (Havana OR Cuba)` lang=cho window 1898-02-01..1898-04-30 bucket=week era=1877-1900
- observed: 21 pages, 1 place(s); first hit 1898-02-04 De Queen Bee
- snippet: 1898-02-04 De Queen Bee: roundup with Cuban relief food shipments and the Maine leaving Key West; later items on Maine marines.
- source: https://history.state.gov/milestones/1866-1898/spanish-american-war

## dawes-commission-choctaw

- query: `"Dawes Commission"` lang=cho window 1897-01-01..1902-12-31 bucket=month era=1877-1900
- observed: 8 pages, 1 place(s); first hit 1897-08-20 De Queen Bee
- snippet: 1897-08-20 De Queen Bee: biography of a Choctaw leader who in 1891-95 treated with the Dawes Commission for the Choctaw Nation.
- source: https://www.okhistory.org/publications/enc/entry?entry=DA015

## mccurtain-chief-choctaw

- query: `Choctaw AND McCurtain` lang=cho window 1902-01-01..1902-12-31 bucket=month era=1900-1929
- observed: 1 pages, 1 place(s); first hit 1902-10-17 De Queen Bee
- snippet: 1902-10-17 De Queen Bee: "McCurtain Now Governor", saying the disputed Choctaw governorship was settled in his favor.
- source: https://www.okhistory.org/publications/enc/entry?entry=MC043

## oklahoma-statehood-choctaw

- query: `statehood AND Oklahoma` lang=cho window 1906-01-01..1907-12-31 bucket=month era=1900-1929
- observed: 9 pages, 1 place(s); first hit 1906-04-13 De Queen Bee
- snippet: 1907-11-29 De Queen Bee: article "The State of Oklahoma" on admission to the Union and the 1906 statehood bill.
- source: https://www.britannica.com/place/Oklahoma-state

## titanic-choctaw

- query: `Titanic` lang=cho window 1912-04-01..1912-05-31 bucket=week era=1900-1929
- observed: 13 pages, 1 place(s); first hit 1912-04-19 De Queen Bee
- snippet: 1912-04-19 De Queen Bee: front-page report that the Titanic, largest ship afloat, sank with 1,500 lost.
- source: https://www.britannica.com/topic/Titanic

## five-civilized-tribes-choctaw

- query: `"Five Civilized Tribes"` lang=cho window 1912-01-01..1913-12-31 bucket=month era=1900-1929
- observed: 11 pages, 1 place(s); first hit 1912-02-16 De Queen Bee
- snippet: 1912-02-16 De Queen Bee: notice of sealed bids to the Commissioner to the Five Civilized Tribes at Muskogee.
- source: https://www.okhistory.org/publications/enc/entry?entry=FI022

## panama-canal-opening-choctaw

- query: `"Panama canal" AND (opening OR opened OR completion)` lang=cho window 1913-01-01..1914-12-31 bucket=month era=1900-1929
- observed: 36 pages, 1 place(s); first hit 1913-01-24 De Queen Bee
- snippet: 1913-01-24 De Queen Bee: Japanese shipping expected to benefit from the canal completion; 1914-11-20 plans for the formal opening of the Panama Canal announced.
- source: https://history.state.gov/milestones/1899-1913/panama-canal

## red-cross-wwi-choctaw

- query: `"Red Cross"` lang=cho window 1917-04-01..1919-12-31 bucket=month era=1900-1929
- observed: 283 pages, 1 place(s); first hit 1917-05-04 De Queen Bee
- snippet: 1917-05-04 De Queen Bee: explanation of Red Cross work for soldiers and sailors and its regional divisions.
- source: https://www.loc.gov/collections/red-cross-in-world-war-i/about-this-collection/

## liberty-loans-choctaw

- query: `"Liberty loan" OR "Liberty bonds"` lang=cho window 1917-04-01..1919-12-31 bucket=month era=1900-1929
- observed: 291 pages, 1 place(s); first hit 1917-05-18 De Queen Bee
- snippet: 1917-05-18 De Queen Bee: local bank offering to take subscriptions for the new Liberty Loan.
- source: https://www.britannica.com/topic/Liberty-Loan

## armistice-1918-choctaw

- query: `armistice` lang=cho window 1918-11-01..1918-12-15 bucket=week era=1900-1929
- observed: 12 pages, 1 place(s); first hit 1918-11-01 De Queen Bee
- snippet: 1918-11-01 De Queen Bee: Allies at Versailles weigh terms for a German armistice as Austria-Hungary and Turkey also ask for one.
- source: https://www.archives.gov/research/military/ww1

## influenza-1918-choctaw

- query: `influenza` lang=cho window 1918-09-01..1919-04-30 bucket=week era=1900-1929
- observed: 95 pages, 1 place(s); first hit 1918-10-11 De Queen Bee
- snippet: 1918-10-11 De Queen Bee: an entertainer's engagement depends on the influenza epidemic easing enough to lift the state health ban.
- source: https://www.cdc.gov/flu/pandemic-resources/1918-commemoration/1918-pandemic-history.htm

## woman-suffrage-1920-choctaw

- query: `suffrage` lang=cho window 1919-01-01..1920-12-31 bucket=month era=1900-1929
- observed: 39 pages, 1 place(s); first hit 1919-01-17 De Queen Bee
- snippet: 1919-01-17 De Queen Bee: state body endorses a national woman suffrage law; 1920-10 Arkansas amendment text on equal suffrage.
- source: https://www.archives.gov/milestone-documents/19th-amendment

### Cherokee (`chr`)

Cherokee: 324 pages of the Cherokee Phoenix (1828-1833), English with Cherokee syllabary columns. Native-script query works (Tsalagi, 140 pages). Cholera idea dropped (existing example uses bare 'cholera').

Source URLs: reachability curl-checked (200, or 403 from bot-blocking sites: britannica, densho, cdc, loc, si.edu); pages not read in full. okhistory.org entry ids not content-checked.

## cherokee-syllabary-cherokee

- query: `ᏣᎳᎩ` lang=chr window 1828-01-01..1833-12-31 bucket=year era=1828-1860
- observed: 140 pages, 1 place(s); first hit 1828-03-06 Cherokee Phoenix
- snippet: 1828-03-06 Cherokee Phoenix: masthead notice in syllabary giving subscription terms for the Cherokee-language edition.
- source: https://www.britannica.com/biography/Sequoyah

## cherokee-constitution-cherokee

- query: `constitution AND "New Echota"` lang=chr window 1828-01-01..1828-12-31 bucket=week era=1828-1860
- observed: 9 pages, 1 place(s); first hit 1828-03-06 Cherokee Phoenix
- snippet: 1828-03-06 Cherokee Phoenix: printing of the Constitution of the Cherokee Nation, formed at New Echota in July 1827.
- source: https://www.nps.gov/trte/index.htm

## george-guess-cherokee

- query: `"George Guess"` lang=chr window 1828-07-01..1828-08-31 bucket=week era=1828-1860
- observed: 1 pages, 1 place(s); first hit 1828-07-23 Cherokee Phoenix
- snippet: 1828-07-23 Cherokee Phoenix: treaty text providing payment to George Guess for the benefit he conferred on the Cherokee people.
- source: https://www.britannica.com/biography/Sequoyah

## elias-boudinot-cherokee

- query: `Boudinot AND Cherokee` lang=chr window 1828-01-01..1833-12-31 bucket=year era=1828-1860
- observed: 15 pages, 1 place(s); first hit 1828-06-11 Cherokee Phoenix
- snippet: 1832-09-29 Cherokee Phoenix: New York Spectator item reporting that Boudinot has resigned as editor.
- source: https://www.britannica.com/biography/Elias-Boudinot

## john-ross-cherokee

- query: `"John Ross"` lang=chr window 1828-01-01..1833-12-31 bucket=year era=1828-1860
- observed: 21 pages, 1 place(s); first hit 1828-04-24 Cherokee Phoenix
- snippet: 1828-04-24 Cherokee Phoenix: letter from William Hicks and John Ross to a friend, assuring respect and esteem.
- source: https://www.britannica.com/biography/John-Ross-Cherokee-chief

## georgia-guard-cherokee

- query: `"Georgia guard"` lang=chr window 1830-01-01..1832-12-31 bucket=month era=1828-1860
- observed: 10 pages, 1 place(s); first hit 1831-04-16 Cherokee Phoenix, and Indians' Advocate
- snippet: 1831-04-16 Cherokee Phoenix: a Cherokee resident arrested by a detachment of the Georgia Guard.
- source: https://www.georgiaencyclopedia.org/articles/history-archaeology/cherokee-removal/

## worcester-butler-cherokee

- query: `Worcester AND Butler` lang=chr window 1831-01-01..1832-12-31 bucket=month era=1828-1860
- observed: 7 pages, 1 place(s); first hit 1831-07-30 Cherokee Phoenix, and Indians' Advocate
- snippet: 1831-07-30 Cherokee Phoenix: account of arrests of missionaries, with Dr. Butler brought in as prisoner and Mr. Worcester ill.
- source: https://www.britannica.com/event/Worcester-v-Georgia

## cherokee-nation-v-georgia-cherokee

- query: `"Supreme Court" AND Georgia AND Cherokee` lang=chr window 1831-01-01..1831-12-31 bucket=month era=1828-1860
- observed: 17 pages, 1 place(s); first hit 1831-01-08 Cherokee Phoenix, and Indians' Advocate
- snippet: 1831-01-08 Cherokee Phoenix: editorial on Congress and Georgia's claim that Cherokees are tenants at will.
- source: https://www.britannica.com/event/Cherokee-Nation-v-Georgia

## removal-act-cherokee

- query: `"Indian removal" OR "removal of the Indians" OR "removal of the Cherokees"` lang=chr window 1828-01-01..1833-12-31 bucket=year era=1828-1860
- observed: 29 pages, 1 place(s); first hit 1828-04-24 Cherokee Phoenix
- snippet: 1828-04-24 Cherokee Phoenix: editors say they oppose the removal of the Cherokees.
- source: https://www.britannica.com/event/Indian-Removal-Act

## georgia-gold-cherokee

- query: `"gold region" OR "gold mines" OR "gold mine"` lang=chr window 1829-01-01..1833-12-31 bucket=year era=1828-1860
- observed: 13 pages, 1 place(s); first hit 1829-08-05 Cherokee Phoenix, and Indians' Advocate
- snippet: 1829-08-05 Cherokee Phoenix: news that a gold mine was discovered in Davidson County, North Carolina; 1833 act on guarding the gold region.
- source: https://www.georgiaencyclopedia.org/articles/history-archaeology/cherokee-removal/

## western-cherokees-cherokee

- query: `"Western Cherokees" OR "Cherokees west" OR "Arkansas Cherokees"` lang=chr window 1828-01-01..1833-12-31 bucket=year era=1828-1860
- observed: 7 pages, 1 place(s); first hit 1828-09-03 Cherokee Phoenix
- snippet: 1828-09-03 Cherokee Phoenix: editorial on the treaty with the Cherokees west of the Mississippi.
- source: https://www.britannica.com/topic/Cherokee

## lafayette-cherokee

- query: `Lafayette AND Florida` lang=chr window 1829-01-01..1829-12-31 bucket=month era=1828-1860
- observed: 1 pages, 1 place(s); first hit 1829-06-17 Cherokee Phoenix, and Indians' Advocate
- snippet: 1829-06-17 Cherokee Phoenix: dispute over Lafayette's Florida land grant and the town of Tallahassee.
- source: https://www.britannica.com/biography/Marquis-de-Lafayette

### Czech (`cze`)

- id: columbian-exposition-czech
  query: `"světová výstava" OR "světové výstavy"`
  window: 1893-01-01..1893-12-31 (bucket month)
  observed: 110 pages, 2 places; first hit 1893-01-11 Týdenní Hlasatel
  snippet: Jan 1893 Hlasatel: railway workers organise for the time of the world exhibition
  source: https://www.britannica.com/event/Worlds-Columbian-Exposition

- id: dvorak-america-czech
  query: `"Antonín Dvořák"~2`
  window: 1892-09-01..1895-12-31 (bucket month)
  observed: 14 pages, 2 places; first hit 1892-09-14 Týdenní Hlasatel
  snippet: 14 Sep 1892 Hlasatel: article on Antonin Dvorak translated from the Century magazine
  source: https://www.britannica.com/biography/Antonin-Dvorak

- id: titanic-czech
  query: `Titanic`
  window: 1912-04-01..1912-05-31 (bucket week)
  observed: 44 pages, 3 places; first hit 1912-04-17 Pokrok Západu
  snippet: 17 Apr 1912 Pokrok Zapadu: Titanic sank near Newfoundland, over 1,400 drowned
  source: https://www.britannica.com/event/Titanic

- id: sarajevo-1914-czech
  query: `Sarajevo OR Sarajeva`
  window: 1914-06-20..1914-08-31 (bucket week)
  observed: 3 pages, 1 places; first hit 1914-07-01 Pokrok Západu
  snippet: 1 Jul 1914 Pokrok Zapadu: Franz Ferdinand travelled to Sarajevo; Aug 1914 Serbs near Sarajevo
  source: https://www.britannica.com/event/Sarajevo-assassination

- id: jan-hus-1915-czech
  query: `"Mistra Jana Husa" OR "Mistr Jan Hus" OR "Mistra Husa"`
  window: 1915-06-01..1915-08-31 (bucket week)
  observed: 11 pages, 1 places; first hit 1915-06-16 Pokrok Západu
  snippet: 16 Jun 1915 Pokrok Zapadu: excursion with badge of the 500th anniversary of Master Jan Hus
  source: https://www.britannica.com/biography/Jan-Hus

- id: lusitania-czech
  query: `Lusitania OR Lusitanie`
  window: 1915-05-01..1915-06-30 (bucket week)
  observed: 23 pages, 2 places; first hit 1915-05-06 The Tabor Independent
  snippet: 30 Jun 1915 Pokrok Zapadu: sinking of the Lusitania, over 100 Americans died, US protest
  source: https://www.britannica.com/event/Lusitania

- id: czechoslovak-legions-czech
  query: `legie OR legií OR legionáři`
  window: 1917-01-01..1920-12-31 (bucket month)
  observed: 805 pages, 5 places; first hit 1917-02-14 Pokrok Západu
  snippet: 14 Feb 1917 Pokrok Zapadu: program to organise Czech-Slovak volunteer legions in Allied armies
  source: https://www.britannica.com/event/Czechoslovak-Legion

- id: czechoslovak-republic-1918-czech
  query: `"československá republika" OR "československé republiky"`
  window: 1918-10-01..1918-12-31 (bucket week)
  observed: 96 pages, 3 places; first hit 1918-10-19 Svět = World
  snippet: 31 Dec 1918 Svet: contract with the government of the Czechoslovak republic for monthly coal shipments
  source: https://www.britannica.com/biography/Tomas-Masaryk

- id: stefanik-1919-czech
  query: `Štefánik OR Štefánika`
  window: 1919-04-01..1919-06-30 (bucket week)
  observed: 14 pages, 3 places; first hit 1919-04-09 Svět = World
  snippet: 27 Jun 1919 Telegraf: tribute to the first commander of the legion army, Dr. Stefanik
  source: https://www.britannica.com/biography/Milan-Rastislav-Stefanik

- id: prohibition-czech
  query: `prohibice OR prohibici`
  window: 1919-01-01..1933-12-31 (bucket month)
  observed: 2059 pages, 5 places; first hit 1919-01-07 Svět = World
  snippet: 7 Jan 1919 Svet: legislature decides national prohibition question; Dec 1933 Telegraf: recalls years of Prohibition
  source: https://www.britannica.com/event/Prohibition-United-States-history-1920-1933

- id: munich-agreement-czech
  query: `Mnichov OR Mnichově OR mnichovskou OR mnichovská`
  window: 1938-09-15..1938-12-31 (bucket week)
  observed: 22 pages, 1 places; first hit 1938-09-30 Telegraf
  snippet: 30 Sep 1938 Telegraf: powers meet in Munich over Hitler's demands on Czechoslovakia
  source: https://www.britannica.com/event/Munich-Agreement

- id: lidice-czech
  query: `Lidice OR Lidic`
  window: 1942-06-01..1942-12-31 (bucket week)
  observed: 50 pages, 1 places; first hit 1942-06-12 Telegraf
  snippet: 12 Jun 1942 Telegraf: mining village Lidice razed, men executed, women and children removed
  source: https://www.britannica.com/event/Lidice

- id: heydrich-1942-czech
  query: `Heydrich OR Heydricha`
  window: 1942-05-01..1942-12-31 (bucket week)
  observed: 26 pages, 1 places; first hit 1942-05-29 Telegraf
  snippet: 29 May 1942 Telegraf: bloody hangman Reinhard Heydrich cannot subdue a people ready to fight
  source: https://www.britannica.com/biography/Reinhard-Heydrich

Note: Britannica source URLs are from memory (site blocks bots, not fetched); USHMM URL verified 200.

### Dakota (`dak`)

Dakota: two papers: Dakota Tawaxitku Kin (Dakota Friend, 1850-52, St. Paul; bilingual) and The Oglala Light (Pine Ridge, 1905-1920, mostly English). Two short entries have 1-2 pages (missionaries, Buffalo Bill, Traverse des Sioux).

Source URLs: reachability curl-checked (200, or 403 from bot-blocking sites: britannica, densho, cdc, loc, si.edu); pages not read in full. okhistory.org entry ids not content-checked.

## traverse-des-sioux-dakota

- query: `"Traverse des Sioux" OR Mendota` lang=dak window 1850-01-01..1851-12-31 bucket=month era=1828-1860
- observed: 2 pages, 1 place(s); first hit 1850-11-01 Dakota Tawaxitku Kin, Or, the Dakota Friend
- snippet: 1850-11-01 Dakota Friend: bilingual report on the flight of the Sisseton from Traverse des Sioux, from a letter by Mr. Hopkins.
- source: https://www.mnopedia.org/event/treaty-traverse-des-sioux-1851

## dakota-treaty-promises-dakota

- query: `treaty` lang=dak window 1850-01-01..1852-12-31 bucket=month era=1828-1860
- observed: 4 pages, 1 place(s); first hit 1851-02-01 Dakota Tawaxitku Kin, Or, the Dakota Friend
- snippet: 1851-02-01 Dakota Friend: account of a view that conditions of a past treaty had not been fulfilled, with an official reply that they had.
- source: https://www.mnopedia.org/event/treaty-traverse-des-sioux-1851

## minnesota-territory-dakota

- query: `Minnesota AND (territory OR Pembina)` lang=dak window 1850-01-01..1852-12-31 bucket=month era=1828-1860
- observed: 8 pages, 1 place(s); first hit 1851-04-01 Dakota Tawaxitku Kin, Or, the Dakota Friend
- snippet: 1851-04-01 Dakota Friend: issue dated St. Paul, Minnesota, with Dakota-language text.
- source: https://www.mnopedia.org/

## missionaries-dakota

- query: `missionar*` lang=dak window 1850-01-01..1852-12-31 bucket=month era=1828-1860
- observed: 1 pages, 1 place(s); first hit 1851-03-01 Dakota Tawaxitku Kin, Or, the Dakota Friend
- snippet: 1851-03-01 Dakota Friend: history piece saying missionary religion made slow progress while women and children learned letters.
- source: https://www.mnopedia.org/event/treaty-traverse-des-sioux-1851

## red-cloud-dakota

- query: `"Red Cloud"` lang=dak window 1905-01-01..1920-12-31 bucket=year era=1900-1929
- observed: 61 pages, 1 place(s); first hit 1905-12-01 The Oglala Light
- snippet: 1905-12-01 Oglala Light: history of the Spotted Tail and Red Cloud Agencies.
- source: https://www.britannica.com/biography/Red-Cloud

## wounded-knee-dakota

- query: `"Wounded Knee"` lang=dak window 1905-01-01..1920-12-31 bucket=year era=1900-1929
- observed: 103 pages, 1 place(s); first hit 1905-12-01 The Oglala Light
- snippet: 1905-12-01 Oglala Light: history of the Pine Ridge agency recalling tension that ended at Wounded Knee.
- source: https://www.britannica.com/event/Wounded-Knee-Massacre

## buffalo-bill-1906-dakota

- query: `"Buffalo Bill"` lang=dak window 1906-01-01..1906-12-31 bucket=month era=1900-1929
- observed: 1 pages, 1 place(s); first hit 1906-02-01 The Oglala Light
- snippet: 1906-02-01 Oglala Light: about fifty Pine Ridge Indians joined the Buffalo Bill show and left for France and Italy.
- source: https://www.britannica.com/biography/Buffalo-Bill

## carlisle-school-dakota

- query: `Carlisle` lang=dak window 1905-01-01..1920-12-31 bucket=year era=1900-1929
- observed: 156 pages, 1 place(s); first hit 1906-02-01 The Oglala Light
- snippet: 1906-02-01 Oglala Light: an artist appointed art teacher at Carlisle by the Indian Commissioner.
- source: https://www.archives.gov/research/native-americans

## influenza-1918-dakota

- query: `influenza` lang=dak window 1918-09-01..1919-06-30 bucket=month era=1900-1929
- observed: 13 pages, 1 place(s); first hit 1918-10-01 The Oglala Light
- snippet: 1918-10-01 Oglala Light: ration issue allowed to go ahead as the influenza situation had eased.
- source: https://www.cdc.gov/flu/pandemic-resources/1918-commemoration/1918-pandemic-history.htm

## red-cross-wwi-dakota

- query: `"Red Cross" OR "Liberty loan"` lang=dak window 1917-04-01..1919-12-31 bucket=month era=1900-1929
- observed: 46 pages, 1 place(s); first hit 1917-05-01 The Oglala Light
- snippet: 1917-05-01 Oglala Light: Pine Ridge led its class in selling Red Cross seals.
- source: https://www.loc.gov/collections/red-cross-in-world-war-i/about-this-collection/

## allotment-dakota

- query: `allotment` lang=dak window 1905-01-01..1920-12-31 bucket=year era=1900-1929
- observed: 63 pages, 1 place(s); first hit 1906-01-01 The Oglala Light
- snippet: 1906-01-01 Oglala Light: editorial on helping an Indian develop his own allotment under supervision.
- source: https://www.archives.gov/milestone-documents/dawes-act

## sun-dance-dakota

- query: `"sun dance"` lang=dak window 1905-01-01..1920-12-31 bucket=year era=1900-1929
- observed: 12 pages, 1 place(s); first hit 1908-05-01 The Oglala Light
- snippet: 1908-05-01 Oglala Light: student essay on old dances including the Ghost dance and Sun dance.
- source: https://www.britannica.com/topic/Sun-Dance

## roosevelt-indian-policy-dakota

- query: `Roosevelt` lang=dak window 1905-01-01..1909-03-31 bucket=month era=1900-1929
- observed: 8 pages, 1 place(s); first hit 1905-05-01 The Oglala Light
- snippet: 1905-05-01 Oglala Light: official notice and a list of President Roosevelt's new cabinet.
- source: https://www.britannica.com/biography/Theodore-Roosevelt-president-of-United-States

### Danish (`dan`)

Verified live against index pages-v20261120-1 on 2026-12-09 (US Eastern). Single plain words verified with mode=phrase (implicit in the app); all others without mode. Britannica pages could not be fetched by script (HTTP 403 to bots), so those source URLs are standard slugs not opened by me; the NPS URL returned 200.

## danish-west-indies-sale-danish

- query: `Vestindien` (mode=phrase)
- window: 1916-01-01 to 1917-12-31, bucket=month
- observed: 54 pages, 3 places
- inspected first hit: 1916-01-05, St. Croix Avis - OCR excerpt: "… Udvalgsbetænkning | i 4. Fortsut Beluudline as Forslag til Lov | | om Embeder i Danusk Vestindien, og ; Forelægvelso f Udvalgsbetævknving, ! Koloninlrandet, St. Croix, den 30&quot; Dece"
- source: https://www.britannica.com/place/United-States-Virgin-Islands

## jacob-riis-danish

- query: `"Jacob Riis"`
- window: 1890-01-01 to 1914-12-31, bucket=month
- observed: 33 pages, 3 places
- inspected first hit: 1903-11-06, St. Paul Tidende - OCR excerpt: "… skandinavi ske Blade i Amerika og Moderlandet har skrevet om tt NORDEN&quot;. Det siger Jacob Riis, vor berømte Landsmand. Det skriver Zakarias Nielsen, Sophus Bauditz, Valdemar …"
- source: https://www.britannica.com/biography/Jacob-Riis

## schleswig-reunification-1920-danish

- query: `Genforeningen OR Sønderjylland`
- window: 1920-01-01 to 1920-12-31, bucket=week
- observed: 180 pages, 2 places
- inspected first hit: 1920-01-02, St. Paul Tidende - OCR excerpt: "… faa at «tz A5o»«e«k Fredstraktaten. icit træder i Kraft 6. Januar.—Af stemning i Sønderjylland først i Februar. Ugens Begivenheder. Paris, 30. Dec. Udveksling af Fredstraktatens …"
- source: https://www.britannica.com/place/Denmark

## christian-ix-death-1906-danish

- query: `"Christian IX" OR "Kristian IX"`
- window: 1906-01-01 to 1906-03-31, bucket=week
- observed: 6 pages, 2 places
- inspected first hit: 1906-01-05, Danskeren - OCR excerpt: "… til de mange tyste Solda ter, der var til Stets, holdt paa Tyst —- bad for Kong Christian IX. J 1868 blev han residetende Kapel lan i Runda-T lwotfta han 1875 fotftyttedes …"
- source: https://www.britannica.com/biography/Christian-IX

## titanic-danish

- query: `Titanic` (mode=phrase)
- window: 1912-04-01 to 1912-07-31, bucket=week
- observed: 47 pages, 3 places
- inspected first hit: 1912-04-19, Danskeren - OCR excerpt: "… Toben tidlig i Manng jndcn l Eimer cftcr, at Den gigantiIte Whjtc Zrar Linie danwcr Titanic var jtødt Intod et Jsbjerg nd for :1-’cmfuundlandszsbans form-. Af de ca. 2,1U0 …"
- source: https://www.britannica.com/topic/Titanic

## folk-high-schools-danish

- query: `Folkehøjskole OR Højskole`
- window: 1880-01-01 to 1915-12-31, bucket=year
- observed: 934 pages, 3 places
- inspected first hit: 1886-06-23, Stjernen - OCR excerpt: "… fabrikete IM),«(»IZtetttil at antteudeo i Btsgniugen tti dcu tidligere outtalte Hojskole on Borstelnenr Tet« et« Zauditsnlighed sor, at Buttningen vil dlioe fterdig til …"
- source: https://www.britannica.com/topic/folk-high-school

## mont-pelee-eruption-danish

- query: `Mont Pelée OR Martinique`
- window: 1902-05-01 to 1902-08-31, bucket=week
- observed: 15 pages, 1 places
- inspected first hit: 1902-05-10, Danskeren - OCR excerpt: "… Meddelelser lyder paa, lat 4s,),000 Mennesier er omtomne ved Vulkanudbruddet paa Martinique, og tun 20 Mennefter Ud af et Jndbygger antal af 40,000 er undflupne. Et Kabelgram …"
- source: https://www.britannica.com/place/Mount-Pelee

## cook-north-pole-claim-danish

- query: `Cook Nordpolen`
- window: 1909-09-01 to 1909-12-31, bucket=week
- observed: 30 pages, 2 places
- inspected first hit: 1909-09-03, Danskeren - OCR excerpt: "… frtt pag Fothngetcto. L 18. Aarg. 1lsiordjsolejtW ( r naaetl Dr. Frederick Albert Cook er den heldige Forsker Han er nu paa Vej fra Grønland til Kobenhavn om Bord paa …"
- source: https://www.britannica.com/biography/Frederick-Albert-Cook

## hc-andersen-centennial-danish

- query: `"H. C. Andersen"`
- window: 1905-03-01 to 1905-06-30, bucket=week
- observed: 36 pages, 2 places
- inspected first hit: 1905-03-03, St. Paul Tidende - OCR excerpt: "… i et for nuftigt Forhold tit Produftionspri ferne og Produktionsomkostningerne. H. C. Andersen Kantate. Hr. Emil Ferdinand Madsen, Co manche,. Ja., har flrevet en H. C. An dersen …"
- source: https://www.britannica.com/biography/Hans-Christian-Andersen

## panama-canal-danish

- query: `Panamakanalen` (mode=phrase)
- window: 1904-01-01 to 1914-12-31, bucket=month
- observed: 66 pages, 2 places
- inspected first hit: 1904-02-02, Danskeren - OCR excerpt: "… baqelalde og give Undiiyldnsing for lldtalelser anqaaende hans For&quot;bin helfe med Panamakanalen og Revo lutionen paa Jsthmen. Gesandten siger, at hvis der itke in Ven en timlig …"
- source: https://www.britannica.com/topic/Panama-Canal

Dropped (0 hits or off-topic): Grundtvig 1872, Fireburn 1878, Dybbol, Spanish-American War, Danish West Indies hurricane 1867. Danish pages thin before 1887 and after 1922.

### English (`eng`)

Sources: LoC Chronicling America topic guides / Britannica / NPS / Smithsonian (e.g. https://www.loc.gov/collections/chronicling-america/about-this-collection/ , https://www.britannica.com/ , https://www.nps.gov/).

- fort-sumter-1861: "Fort Sumter" 1861-04-10..05-15 week; 2291 pages/167 places; Daily Tribune 1861-04-10 on forces sent to relieve Fort Sumter. https://www.nps.gov/fosu/
- dred-scott-decision-1857: "Dred Scott" 1857-03-01..05-31; 1328/122; NY Daily Tribune 1857-03-02 on the Court's expected ruling. https://www.britannica.com/event/Dred-Scott-decision
- emancipation-proclamation-1862: "Emancipation Proclamation" 1862-09-20..1863-01-31; 2438/158; Springfield Weekly Republican 1862-09-20 on whether to issue it. https://www.archives.gov/exhibits/featured-documents/emancipation-proclamation
- lincoln-assassination-1865: Lincoln AND assassination 1865-04-15..05-31; 2714/147; NY Daily Tribune 1865-04-15 report of the shooting. https://www.loc.gov/collections/abraham-lincoln-papers/
- little-bighorn-1876: "Little Bighorn" OR "Custer massacre" OR "Custer's last" 1876-06-25..08-31; 389/117; Evening Star 1876-07-06 "Custer's last charge". https://www.nps.gov/libi/
- wright-brothers-kitty-hawk-1903: "Wright brothers" OR "Orville Wright" OR "Wilbur Wright" 1903-12-10..1904-01-31; 185/104; Minneapolis Journal 1904-01-26 on one of the Wright brothers flying (note: some early hits are an ad for a firm named Wright Brothers; most are the aviators). https://www.nps.gov/wrbr/
- lindbergh-paris-flight-1927: Lindbergh AND (Paris OR Atlantic) 1927-05-19..06-30; 3138/112; Chesterfield Advertiser 1927-06-30 on his flight New York to Paris. https://airandspace.si.edu/collection-objects/lindbergh-spirit-st-louis
- armistice-1918: Armistice AND Germany 1918-11-08..12-15; 9878/521; Norwich Bulletin 1918-11-08 on armistice terms. https://www.britannica.com/event/Armistice-World-War-I-1918
- hindenburg-disaster-1937: Hindenburg AND (Lakehurst OR zeppelin OR airship) 1937-05-06..06-30; 377/49; Evening Star 1937-05-06 dirigible nearing Lakehurst. https://airandspace.si.edu/stories/editorial/hindenburg-disaster
- hiroshima-atomic-bomb-1945: "Hiroshima" AND "atomic bomb" 1945-08-06..09-15; 415/56; Evening Star 1945-08-06 US has developed an atomic bomb. https://www.archives.gov/research/military/ww2/photos

### Finnish (`fin`)

Verified live against index pages-v20261120-1 on 2026-12-09 (US Eastern). Single plain words verified with mode=phrase (implicit in the app); all others without mode. Britannica pages could not be fetched by script (HTTP 403 to bots), so those source URLs are standard slugs not opened by me; the NPS URL returned 200.

## finnish-civil-war-finnish

- query: `sisällissota OR punakaarti`
- window: 1918-01-01 to 1918-12-31, bucket=month
- observed: 11 pages, 3 places
- inspected first hit: 1918-01-24, Auttaja - OCR excerpt: "… työmäestöä ja uhkaa sitä nyt pistimillä ja kuulilla. So sialistit mäittÄvät «ttä punakaarti on »välttämätön työmäerrluokan suo jelemiseksi ja kohottamat kaikkia työ iäisiä …"
- source: https://www.britannica.com/place/Finland

## helsinki-olympics-1952-finnish

- query: `olympialaiset OR olympiakisat`
- window: 1952-06-01 to 1952-09-30, bucket=week
- observed: 6 pages, 1 places
- inspected first hit: 1952-06-05, Auttaja - OCR excerpt: "… todellinen “double-head er” tänä vuonna. Nämä kaksi historiallista tapausta ovat 1. Olympialaiset Helsingissä hei nä—elokuussa ja 2. Neuvosto liitolle suoritettavan sotakor vauksen …"
- source: https://www.britannica.com/place/Finland

## titanic-finnish

- query: `Titanic` (mode=phrase)
- window: 1912-04-01 to 1912-07-31, bucket=week
- observed: 10 pages, 1 places
- inspected first hit: 1912-04-25, Auttaja - OCR excerpt: "… joista ilmoitettiin että on marottama seutua jäämuorien takia. Siitä huolimatta ajoi Titanic täydel lä »vauhdilla, 26A mailia tunnissa. Jää, johon se törmäsi, oli sillä koh …"
- source: https://www.britannica.com/topic/Titanic

## sibelius-death-1957-finnish

- query: `Sibelius` (mode=phrase)
- window: 1957-09-01 to 1957-12-31, bucket=week
- observed: 7 pages, 1 places
- inspected first hit: 1957-09-26, Auttaja - OCR excerpt: "… puhui kansainvälisel le Union of Family Group ryh mälle joka oli tullut hänen P SIBELIUS KUOLLUT HELSINKI. Maailman kuuluisa säveltäjä Jean Si belius kuoli kotonaan viime …"
- source: https://www.britannica.com/biography/Jean-Sibelius

## mannerheim-death-1951-finnish

- query: `Mannerheim` (mode=phrase)
- window: 1951-01-01 to 1951-04-30, bucket=week
- observed: 4 pages, 1 places
- inspected first hit: 1951-02-01, Auttaja - OCR excerpt: "… viidenneksiosaksi koko ihmis kunnasta ja heidän lasketaan asuvan 64 miljoonassa kodissa. MANNERHEIM KUOLLUT Suomen k e n t tämarsalkka Carl Gustaf Mannerheim kuoli lauantai"
- source: https://www.britannica.com/biography/Carl-Gustaf-Emil-Mannerheim

## kekkonen-elected-1956-finnish

- query: `Kekkonen` (mode=phrase)
- window: 1956-01-01 to 1956-04-30, bucket=week
- observed: 5 pages, 1 places
- inspected first hit: 1956-01-26, Auttaja - OCR excerpt: "… . 19 päivän laskelmien mukaan ovat valitsijamiesää net jakautuneet seuraavasti: Kekkonen 89, Fagerholm 74, Kilpi 57, Tuomioja 54, Törn gren 19 ja Rydman 7. Kaikki aan 1 …"
- source: https://www.britannica.com/biography/Urho-Kekkonen

## copper-country-strike-1913-finnish

- query: `Calumet lakko`
- window: 1913-07-01 to 1914-03-31, bucket=week
- observed: 17 pages, 2 places
- inspected first hit: 1913-08-07, Auttaja - OCR excerpt: "1N:r032 Vlrisi» U»tist^ KaiwoSmieSten lakko Kuparlsaa rella jatkua. Kupariaiueen lakon takia on työt tömien lukumäärä tällä …"
- source: https://www.nps.gov/kewe/index.htm

## paavo-nurmi-finnish

- query: `"Paavo Nurmi"`
- window: 1920-01-01 to 1932-12-31, bucket=year
- observed: 10 pages, 2 places
- inspected first hit: 1920-11-26, Uusi Kotimaa - OCR excerpt: "… Antwerpenissä Pörhölä työntää kuulaa Jännittävin kohta 10,000 metrin juoksussa, No. 275 Paavo Nurmi. Urheilijoita odottavia kukitta a neitosia. ....Louhi Suomimatkaan liittyy seuraavat"
- source: https://www.britannica.com/biography/Paavo-Nurmi

## finland-independence-recognition-finnish

- query: `"Suomen itsenäisyys" OR "Suomen itsenäisyyden"`
- window: 1917-11-01 to 1918-03-31, bucket=month
- observed: 3 pages, 1 places
- inspected first hit: 1917-11-15, Auttaja - OCR excerpt: "… rauhanneumottelussa tule mat huolehtimaan, että Venäjän hal litus tulee hyrväksymäärl Suomen itsenäisyyden ja kansallisen olemisen oikeuden. &quot;Joka kansa, kuten presi dentti Wilson"
- source: https://www.britannica.com/place/Finland

## sputnik-1957-finnish

- query: `Sputnik` (mode=phrase)
- window: 1957-10-01 to 1957-12-31, bucket=week
- observed: 2 pages, 1 places
- inspected first hit: 1957-11-07, Auttaja - OCR excerpt: "… yritykset laitto mien, ennen sotaa maassa temmeltäneiden fasistityyppisj VENÄLÄISTEN SPUTNIK II AMMUTTU AVARUUKSIIN MAANANTAINA Nobelin palkinto U. S. kiinalaisille TUKHOLMA …"
- source: https://www.britannica.com/event/Sputnik

## iww-finnish

- query: `"I. W. W." OR "I.W.W."`
- window: 1916-01-01 to 1920-12-31, bucket=month
- observed: 84 pages, 3 places
- inspected first hit: 1916-05-23, Toveritar - OCR excerpt: "… nöyryy- ensiksi sanoi isäntä sanan avulla sanoi rovasti ja su- ajamjsen takiahan ne i w w:läi-&#39; wien&#39;BtHtoDlÄ SvIÄ Siihen rovasti suostui virk- hen oli isäntä tyytyväinen …"
- source: https://www.britannica.com/topic/Industrial-Workers-of-the-World

## prohibition-amendment-finnish

- query: `Kieltolaki` (mode=phrase)
- window: 1919-01-01 to 1932-12-31, bucket=year
- observed: 217 pages, 3 places
- inspected first hit: 1919-01-16, Uusi Kotimaa - OCR excerpt: "… Mbvistemksi. Ainoastaan kolme valtiota tarvi taan enää se hyväksymään. KongZMin hyväksymä kieltolaki tulee ehrojo viikon sisällä vahviste tuksi tarvittavassa määrässä, nimit täin 36 …"
- source: https://www.britannica.com/event/Prohibition-United-States-history

Dropped: Winter War 1939-40 (0 hits; the 1939-40 coverage is thin: 100 pages for 1939), Finnish armistice 1944 (the one hit was about the Warsaw Uprising), Kalevala 1935 (homonym with Kalevala, Minnesota), Karelia (generic word), Lapua movement (no on-topic hits).

### French (`fre`)

- maximilian-mexico-french: q=`Maximilien AND Mexique`; window 1862-01-01..1867-12-31; 186 pages / 5 places; snippet: 1867-12-14 New Orleans Tribune: abandonment of Mexico after Maximilian's fall; source: https://history.state.gov/milestones/1866-1898/french-intervention-mexico
- dreyfus-affair-french: q=`Dreyfus`; window 1898-02-01..1898-12-31; 80 pages / 6 places; snippet: 1898-12-30 Le Messager: Colonel Henry's confession and suicide; source: https://www.britannica.com/event/Dreyfus-Affair
- verdun-french: q=`Verdun`; window 1916-02-01..1916-12-31; 363 pages / 3 places; snippet: 1916-12-29 Echo de l'Ouest: Nivelle named to command the army of Verdun; source: https://www.britannica.com/event/Battle-of-Verdun
- franco-prussian-war-french: q=`Prussiens OR prussienne OR prussiennes`; window 1870-07-01..1871-02-28; 80 pages / 4 places; snippet: 1870-07-16 Le Louisianais: Prussians go to meet the French marching on the Rhine; source: https://www.britannica.com/event/Franco-German-War
- lincoln-assassination-french: q=`Lincoln`; window 1865-04-01..1865-05-31; 46 pages / 2 places; snippet: 1865-05-28 New Orleans Tribune: condolences on the attack on Lincoln; source: https://www.loc.gov/collections/abraham-lincoln-papers/about-this-collection/
- armistice-1918-french: q=`armistice`; window 1918-10-01..1918-12-31; 72 pages / 2 places; snippet: 1918-10-07 Le Messager: Germany requests an armistice via Switzerland; source: https://www.britannica.com/event/Armistice-World-War-I-1918
- petain-1940-french: q=`Pétain`; window 1940-05-01..1940-12-31; 321 pages / 1 places; snippet: 1940-12-31 Le Messager: US message to Marshal Pétain, chief of the French State; source: https://www.britannica.com/biography/Philippe-Petain
- franco-americains-french: q=`Franco-Américains OR franco-américain OR "Franco-Américain"`; window 1900-01-01..1940-12-31; 7758 pages / 6 places; snippet: 1940-12-31 Le Messager: representing the Franco-Américains of the state; source: https://www.loc.gov/classroom-materials/immigration/french/

No shortfall: 10 or more including existing entries.

### German (`ger`)

- general-sigel-german: "General Sigel" 1861-06..1865-12 month; 260/8; Der Lecha County Patriot 1861-07-10, 3rd regiment under General Sigel arriving at Springfield. https://www.britannica.com/biography/Franz-Sigel
- bismarck-german: Bismarck 1862..1898 year; 33811/29; Baltimore Wecker 1862-11-07 on the Bismarck-Schoenhausen ministry crisis. https://www.britannica.com/biography/Otto-von-Bismarck
- turnverein-german: Turnverein 1850..1900 year; 9619/28; Richmonder Anzeiger 1855-09-29 on the local Turnverein. https://www.loc.gov/collections/chronicling-america/articles-and-essays/ (German American press) ; https://www.britannica.com/topic/Turnverein
- achtundvierziger-german: Achtundvierziger~ocr 1848..1900 year; 864/25; Baltimore Wecker 1858-12-29 on political prisoners from the 48er years. https://www.britannica.com/topic/Forty-Eighters
- haymarket-german-1886: Haymarket 1886-05..12 week; 8 pages/3 places (small); Der Deutsche Correspondent 1886-05-10 on arrests for the Haymarket meeting. https://www.britannica.com/event/Haymarket-Square-riot
- lusitania-german-1915: Lusitania AND (versenkt OR Untergang OR Torpedo*) 1915-05-07..06-15 week; 233/22; Freie Presse fuer Texas 1915-05-07 on destruction of the Lusitania. https://www.britannica.com/topic/Lusitania
  Existing file lists 6 German entries (not 7); total is 12. No shortfall. Rejected: Sedan 1870 (hits were Napoleon I coincidences), Hecker 1848 (25 hits, name homonyms).

### Hawaiian (`haw`)

Hawaiian: 292 pages; coverage 1844-46, 1856-60, 1902-1922 (Maui News, Garden Island, Polynesian, Pacific Commercial Advertiser). Pages mix Hawaiian and English; some matches are English snippets on Hawaiian-tagged pages. Hits per entry are small (2-55 pages); Pearl Harbor and Liberty Loan entries are English-text matches. Okina/kahako absent in OCR, so plain spellings used.

Source URLs: reachability curl-checked (200, or 403 from bot-blocking sites: britannica, densho, cdc, loc, si.edu); pages not read in full. okhistory.org entry ids not content-checked.

## kuhio-delegate-hawaiian

- query: `Kuhio` lang=haw window 1904-01-01..1918-12-31 bucket=year era=1900-1929
- observed: 15 pages, 2 place(s); first hit 1904-09-03 The Maui News
- snippet: 1904-09-03 Maui News: Hawaiian-language report on the Republican convention naming Kuhio delegate to Washington.
- source: https://www.britannica.com/biography/Jonah-Kuhio-Kalanianaole

## pele-kilauea-hawaiian

- query: `Pele` lang=haw window 1856-01-01..1860-12-31 bucket=month era=1828-1860
- observed: 2 pages, 1 place(s); first hit 1856-08-07 The Pacific Commercial Advertiser
- snippet: 1856-08-14 Pacific Commercial Advertiser: Hawaiian-language article on Pele, a woman living in Kilauea, and the awe people held for her power.
- source: https://www.nps.gov/havo/learn/historyculture/index.htm

## home-rule-party-hawaiian

- query: `"Home Rule"` lang=haw window 1904-01-01..1905-12-31 bucket=month era=1900-1929
- observed: 3 pages, 1 place(s); first hit 1904-09-03 The Maui News
- snippet: 1904-09-03 Maui News: Hawaiian-language piece urging a kind of "Home Rule" self-government for the Territory; 1905-06-10 English item on Home Rule party leaders in Kula.
- source: https://www.britannica.com/place/Hawaii-state/History

## kalaupapa-leprosy-hawaiian

- query: `Kalaupapa OR lepera` lang=haw window 1904-01-01..1922-12-31 bucket=year era=1900-1929
- observed: 23 pages, 1 place(s); first hit 1904-10-29 The Maui News
- snippet: 1904-10-29 Maui News: Hawaiian-language item on a person ordered to live at Kalaupapa and Kalawao; 1908-1910 legislative appropriations for the leprosy (lepera) work.
- source: https://www.nps.gov/kala/index.htm

## territory-of-hawaii-hawaiian

- query: `Teritori AND Hawaii` lang=haw window 1904-01-01..1922-12-31 bucket=year era=1900-1929
- observed: 55 pages, 3 place(s); first hit 1904-09-03 The Maui News
- snippet: 1904-09-03 Maui News: Hawaiian-language political address on the Territory of Hawaii; 1922-09-12 official primary-election notice for delegate and legislature.
- source: https://www.britannica.com/place/Hawaii-state/History

## kingdom-treaties-hawaiian

- query: `kuikahi` lang=haw window 1844-01-01..1860-12-31 bucket=month era=1828-1860
- observed: 13 pages, 1 place(s); first hit 1844-07-20 Polynesian
- snippet: 1844-07-20 Polynesian: Hawaiian-language rules on how ministers sign names to treaties (kuikahi); 1860-06-28 legislature debating treaty laws with foreign countries.
- source: https://history.state.gov/countries/hawaii

## liliuokalani-pension-hawaiian

- query: `Liliuokalani` lang=haw window 1908-01-01..1910-12-31 bucket=month era=1900-1929
- observed: 4 pages, 1 place(s); first hit 1908-10-17 The Maui News
- snippet: 1908-10-17 Maui News: Hawaiian-language political platform asking that the continuing payment for Queen Liliuokalani be kept up.
- source: https://www.britannica.com/biography/Liliuokalani

## pearl-harbor-base-hawaiian

- query: `"Pearl Harbor" AND (naval OR navy OR drydock OR dock)` lang=haw window 1910-01-01..1918-12-31 bucket=month era=1900-1929
- observed: 3 pages, 1 place(s); first hit 1910-10-15 The Maui News
- snippet: 1910-10-15 Maui News: territorial budget listing naval defenses including Pearl Harbor and its dry dock.
- source: https://www.nps.gov/valr/

## victory-liberty-loan-hawaiian

- query: `Liberty AND (loan OR bond)` lang=haw window 1919-04-01..1919-06-30 bucket=week era=1900-1929
- observed: 2 pages, 1 place(s); first hit 1919-05-02 The Maui News
- snippet: 1919-05-02 Maui News: Liberty Loan committee advertisement urging readers to buy Victory Liberty Loan bonds.
- source: https://www.britannica.com/topic/Liberty-Loan

## kalakaua-hawaiian

- query: `Kalakaua` lang=haw window 1904-01-01..1921-12-31 bucket=year era=1900-1929
- observed: 10 pages, 1 place(s); first hit 1904-10-29 The Maui News
- snippet: 1904-10-29 Maui News: Hawaiian-language sermon-style text referring to King Kalakaua; 1921-05-06 obituary of the widow of Kalakaua's chamberlain.
- source: https://www.britannica.com/biography/Kalakaua

### Hebrew (`heb`)

- id: zion-society-1895-hebrew
  query: `בני ציון`
  window: 1895-01-01..1895-12-31 (bucket month)
  observed: 3 pages, 1 places; first hit 1895-05-03 Rhode Island Israelite
  snippet: 3 May 1895 Rhode Island Israelite: local society report naming the Bnei Zion society
  source: https://www.loc.gov/classroom-materials/jewish-american-heritage/

- id: providence-community-1895-hebrew
  query: `פראווידענס`
  window: 1895-01-01..1895-12-31 (bucket month)
  observed: 10 pages, 1 places; first hit 1895-01-01 Rhode Island Israelite
  snippet: 1 Jan 1895 Rhode Island Israelite: Providence leather dealer advertisement/news; Jul 1895 theatre notice for Providence audiences
  source: https://www.loc.gov/item/sn92063918/

- id: jewish-holidays-1895-hebrew
  query: `פורים OR פסח`
  window: 1895-01-01..1895-12-31 (bucket month)
  observed: 5 pages, 1 places; first hit 1895-04-26 Rhode Island Israelite
  snippet: 26 Apr 1895 Rhode Island Israelite: Passover observance news
  source: https://www.loc.gov/classroom-materials/jewish-american-heritage/

Shortfall: corpus has only 99 heb pages, all Rhode Island Israelite 1894-95, text is Yiddish in Hebrew script; only 3 distinct topics supported (not 10).

Note: Britannica source URLs are from memory (site blocks bots, not fetched); USHMM URL verified 200.

### Croatian (`hrv`)

## macek-simovic-1941-croatian

- query: `Maček` (mode=phrase)
- window: 1941-03-01 to 1941-04-30, bucket=week
- observed: 3 pages, 1 place(s)
- snippet: 1941-03-06, Radnička Borba = Workers' Struggle: … Glas nika, njegov rubrikaš M. Biljčević, kojeg je jednom stomak zaboleo kada je _Maček_ popretio sa Hitle rom ako Beograd ne udovolji nje govim tražnjama, napada one ko …
- source: https://www.britannica.com/biography/Vladko-Macek

## pavelic-1941-croatian

- query: `Pavelić` (mode=phrase)
- window: 1941-03-01 to 1941-12-31, bucket=month
- observed: 2 pages, 1 place(s)
- snippet: 1941-09-11, Radnička Borba = Workers' Struggle: … švajcarska, javljaju da se ulizica nacizma-fašizma i glava "hrvatske" vlade, dr. Ante _Pavelić_ dao u poteri protiv komu nista, organizujući militarizovanu vojsku Ja ih istrebi …
- source: https://www.britannica.com/biography/Ante-Pavelic

## pearl-harbor-croatian

- query: `Pearl Harbor` (mode=phrase)
- window: 1941-12-01 to 1942-03-31, bucket=week
- observed: 11 pages, 1 place(s)
- snippet: 1941-12-11, Radnička Borba = Workers' Struggle: … zapenusice nevnom krvi palifl u uniformama iedne druge zemlje. Ia panske navae _Pearl Harbor_, Washngtony "prego edsavnc iapanske Wade Sekretarom Hullom, tojest, "dokumenat' …
- source: https://www.britannica.com/event/Pearl-Harbor-attack

## normandy-invasion-croatian

- query: `invazija OR Normandija`
- window: 1944-06-01 to 1944-08-31, bucket=week
- observed: 4 pages, 1 place(s)
- snippet: 1944-06-15, Radnička Borba = Workers' Struggle: VOL. xxxm GOD. XXXVBL Važne medjimarodne vesti, Francuska Tok st/je _invazija_ evropskog kontinenta započela na oba lama Francuske i odvojen jedan mali deo francuskog …
- source: https://www.britannica.com/event/Normandy-Invasion

## partisans-croatian

- query: `partizani` (mode=phrase)
- window: 1943-01-01 to 1945-12-31, bucket=month
- observed: 138 pages, 1 place(s)
- snippet: 1943-01-14, Radnička Borba = Workers' Struggle: … Piše W. S. Amerikanski Srbobran polemiše sa Slobodnom Reči u članku I naslovom "_Partizani_ u našoj zemlji". U broju od 17. decembra. Sr bobran kaže: Nesretna Jugoslavija …
- source: https://www.britannica.com/biography/Josip-Broz-Tito

## tito-croatian

- query: `Tito` (mode=phrase)
- window: 1954-01-01 to 1959-12-31, bucket=year
- observed: 187 pages, 1 place(s)
- snippet: 1954-01-13, Zajedničar = Fraternalist: … American aid to Yugoslavia on the grounds that the United States can't trust President _Tito_ any more than it can any other world figure of Communist stripe Arguing that "a …
- source: https://www.britannica.com/biography/Josip-Broz-Tito

## suez-crisis-croatian

- query: `Suez OR Sueski OR Suezki`
- window: 1956-07-01 to 1956-12-31, bucket=week
- observed: 6 pages, 1 place(s)
- snippet: 1956-08-08, Zajedničar = Fraternalist: … v i e u pod svojim vodstvom. Fran cuska će vlada upotrebiti sva sredstva, da se _Sueski_ kanal internacionalizira, ne radi po sebnih kapitalističkih intere sa dioničara …
- source: https://www.britannica.com/event/Suez-Crisis

## hungarian-revolution-croatian

- query: `Madjarska OR Mađarskoj OR Madžarska OR Budimpešta`
- window: 1956-10-15 to 1957-01-31, bucket=week
- observed: 4 pages, 1 place(s)
- snippet: 1956-11-07, Zajedničar = Fraternalist: … aerodrome u Ma džarskoj i smjestile se oko Budimpešte. Time se je situa cija pogoršala. _Madžarska_ vlada apelira na organizaciju Ujedinjenih Na roda za zaštitu i pomoć u njenoj borbi …
- source: https://www.britannica.com/event/Hungarian-Revolution-1956

## sputnik-croatian

- query: `Sputnik` (mode=phrase)
- window: 1957-09-01 to 1958-03-31, bucket=month
- observed: 7 pages, 1 place(s)
- snippet: 1957-10-23, Zajedničar = Fraternalist: … način griješiti i u grijehu ustrajati, ništa se stvarna nepolučuje. "Iskustvenji _Sputnik_ Zemli" Zadnjih dana Rusi su rodili i krstili svoj umjetni mjesec, koji se već nekoliko …
- source: https://www.britannica.com/topic/Sputnik

## mestrovic-croatian

- query: `Meštrović` (mode=phrase)
- window: 1954-01-01 to 1959-12-31, bucket=year
- observed: 167 pages, 1 place(s)
- snippet: 1954-01-13, Zajedničar = Fraternalist: … postavljen u predvorju rodilišta. Ovaj rad, koji je ginekološkom odjelu poklonio Ivan _Meštrović_, stoji sada u dvorištu kao simbol rodilišta i ukras grada. Poznati lijevaš "Likuma …
- source: https://www.britannica.com/biography/Ivan-Mestrovic

## General

- Corpus is thin: 3 titles, 4,605 pages (Radnicka Borba 1941-46, Zajedničar 1954-59, a few 1906-18 pages). Latin script. Only 10 entries; several have just 2-7 pages (Pavelic, Macek, Sputnik, Hungarian Revolution). Trieste was dropped (snippets were shipping ads). Britannica URLs not fetchable by script (403), slugs unverified.

### Hungarian (`hun`)

- id: trianon-hungarian
  query: `Trianon OR trianoni`
  window: 1920-01-01..1923-12-31 (bucket month)
  observed: 35 pages, 1 places; first hit 1920-09-23 Amerikai Magyar Hirlap = American Magyar
  snippet: 23 Sep 1920 Amerikai Magyar Hirlap: Trianon peace treaty turned workers into a nation of beggars
  source: https://www.britannica.com/event/Treaty-of-Trianon

- id: horthy-regent-hungarian
  query: `Horthy`
  window: 1920-01-01..1922-12-31 (bucket month)
  observed: 15 pages, 1 places; first hit 1920-02-26 Amerikai Magyar Hirlap = American Magyar
  snippet: 26 Feb 1920 Amerikai Magyar Hirlap: compares Horthy with Hungarian statesmen
  source: https://www.britannica.com/biography/Miklos-Horthy

- id: rothermere-hungarian
  query: `Rothermere OR Rothermeret`
  window: 1927-06-01..1928-12-31 (bucket month)
  observed: 15 pages, 1 places; first hit 1927-08-25 Amerikai Magyar Hirlap = American Magyar
  snippet: 25 Aug 1927 Amerikai Magyar Hirlap: Lord Rothermere's revision campaign welcomed by Hungarians
  source: https://www.britannica.com/biography/Harold-Sidney-Harmsworth-1st-Viscount-Rothermere

- id: lindbergh-hungarian
  query: `Lindbergh`
  window: 1927-05-01..1927-07-31 (bucket week)
  observed: 4 pages, 1 places; first hit 1927-06-16 Amerikai Magyar Hirlap = American Magyar
  snippet: 16 Jun 1927 Amerikai Magyar Hirlap: Captain Lindbergh to miss a planned gala
  source: https://www.britannica.com/biography/Charles-A-Lindbergh

- id: gombos-hungarian
  query: `Gömbös OR Gömböst`
  window: 1932-01-01..1936-12-31 (bucket month)
  observed: 62 pages, 2 places; first hit 1932-09-02 Toledo
  snippet: 2 Sep 1932 Toledo: Defence Minister Gombos represented at an event
  source: https://www.britannica.com/biography/Gyula-Gombos

- id: hitler-1933-hungarian
  query: `Hitler`
  window: 1933-01-01..1934-12-31 (bucket month)
  observed: 67 pages, 2 places; first hit 1933-01-27 Toledo
  snippet: 27 Jan 1933 Toledo: street fighting in Berlin between Hitler's followers and Communists
  source: https://www.britannica.com/biography/Adolf-Hitler

- id: eucharistic-congress-hungarian
  query: `eucharisztikus OR Eucharisztikus`
  window: 1938-04-01..1938-07-31 (bucket week)
  observed: 32 pages, 2 places; first hit 1938-04-01 Toledo
  snippet: 1 Apr 1938 Toledo: advertisement for Budapest events including the Eucharistic Congress
  source: https://www.britannica.com/event/Eucharistic-Congress

- id: eisenhower-1944-45-hungarian
  query: `Eisenhower OR Eisenhowert`
  window: 1944-01-01..1945-12-31 (bucket month)
  observed: 6 pages, 1 places; first hit 1944-05-05 Toledo
  snippet: 5 May 1944 Toledo: Federation statement on General Eisenhower ahead of the invasion; 11 May 1945 report of the surrender at Reims
  source: https://www.britannica.com/biography/Dwight-D-Eisenhower

- id: truman-1945-hungarian
  query: `Truman OR Trumant`
  window: 1945-04-01..1945-07-31 (bucket week)
  observed: 7 pages, 1 places; first hit 1945-04-20 Toledo
  snippet: 20 Apr 1945 Toledo: Harry S. Truman the new president after Roosevelt's death
  source: https://www.britannica.com/biography/Harry-S-Truman

- id: american-hungarian-federation-hungarian
  query: `"Amerikai Magyar Szövetség"`
  window: 1944-01-01..1949-12-31 (bucket month)
  observed: 106 pages, 1 places; first hit 1944-01-07 Toledo
  snippet: 7 Jan 1944 Toledo: New Year greeting in the name of the American Hungarian Federation
  source: https://www.loc.gov/collections/chronicling-america/about-this-collection/

- id: mindszenty-hungarian
  query: `Mindszenty OR Mindszentyt`
  window: 1948-12-01..1949-12-31 (bucket month)
  observed: 17 pages, 1 places; first hit 1949-01-07 Toledo
  snippet: 7 Jan 1949 Toledo: American Hungarian Federation protests Mindszenty's imprisonment
  source: https://www.britannica.com/biography/Jozsef-Mindszenty

- id: kossuth-centennial-hungarian
  query: `Kossuth`
  window: 1952-01-01..1952-12-31 (bucket month)
  observed: 29 pages, 1 places; first hit 1952-01-11 Toledo
  snippet: 11 Jan 1952 Toledo: convention marks the 100th anniversary of Kossuth's American visit
  source: https://www.britannica.com/biography/Lajos-Kossuth

Note: Britannica source URLs are from memory (site blocks bots, not fetched); USHMM URL verified 200.

### Icelandic (`ice`)

Verified live against index pages-v20261120-1 on 2026-12-09 (US Eastern). Single plain words verified with mode=phrase (implicit in the app); all others without mode. Britannica pages could not be fetched by script (HTTP 403 to bots), so those source URLs are standard slugs not opened by me; the NPS URL returned 200.

## mont-pelee-eruption-icelandic

- query: `eldgos OR Martinique OR Soufriere`
- window: 1902-04-01 to 1902-07-31, bucket=month
- observed: 2 pages, 1 places
- inspected first hit: 1902-05-01, Vínland - OCR excerpt: "… mikla í Vestur-Indíum á dögunum. Ein af btærri eyjunum í feim eyjaklasa heit ir Martinique og er eign Frakka. Norm an til á eynni stóð borgin St.Pierre. H6r um bil fimm mílar …"
- source: https://www.britannica.com/place/Mount-Pelee

## russo-japanese-peace-icelandic

- query: `Roosevelt Japan`
- window: 1905-05-01 to 1905-10-31, bucket=month
- observed: 6 pages, 1 places
- inspected first hit: 1905-07-01, Vínland - OCR excerpt: "… Rússar og Japanar leggi niður vopnin og semji frið sín á milli. £að er kunnugt að Roosevelt forseti heíir lengi róið að pví öllum Ar um að koma á sættum, en alt til pessa …"
- source: https://www.britannica.com/event/Treaty-of-Portsmouth

## iceland-telegraph-1905-icelandic

- query: `ritsími` (mode=phrase)
- window: 1905-01-01 to 1906-12-31, bucket=month
- observed: 1 pages, 1 places
- inspected first hit: 1905-05-01, Vínland - OCR excerpt: "… verður lagður að landi si austur-strönd Islands, eg paðan verður land veg lagður ritsími til Reykjavíkur, sem er éini bærinn par í landi, er nokkuÖ kveður að. Stjórnin …"
- source: https://www.britannica.com/place/Iceland

## king-frederik-viii-iceland-visit-icelandic

- query: `Friðrik konungur` (mode=phrase)
- window: 1907-06-01 to 1907-09-30, bucket=week
- observed: 2 pages, 1 places
- inspected first hit: 1907-07-01, Vínland - OCR excerpt: "… hlytur að hafa hin mikilvægustu áhrif á samkomulag pjóðanna og framkvæmdir málsins. Friðrik konungur hefir hingað til fetað dyggilega í fótspor föður síns, og s/nt pað í öllu að hann …"
- source: https://www.britannica.com/place/Iceland

## hannes-hafstein-icelandic

- query: `"Hannes Hafstein"`
- window: 1902-01-01 to 1908-12-31, bucket=year
- observed: 4 pages, 1 places
- inspected first hit: 1903-08-01, Vínland - OCR excerpt: "… Stefansson kennari. fEYJAFJARDARsYsLU: Klemens J6nsson syslum. meo 1862 atkv. og Hannes Hafstein sJslum. med 2t3 atkv. fNoRDUR- PINGEYJARsIsLU: Ami J0nsso pr6fastur a Skdtust0oum …"
- source: https://www.britannica.com/place/Iceland

## icelandic-election-1903-icelandic

- query: `Valtýr OR Valtyr`
- window: 1903-01-01 to 1903-12-31, bucket=month
- observed: 3 pages, 1 places
- inspected first hit: 1903-08-01, Vínland - OCR excerpt: "… pingmenn. KJ6sAR- og GULLBR1NGUsYsLU: B 0rn Kr~istjansson kaupm.me6 265 atkv. og DR.. Valtyr Gu6mundsson med 229 atkv. 1~REYKJAv1K: .Tryggvi Gunnarsson bankastj6ri med 244 …"
- source: https://www.britannica.com/place/Iceland

## san-francisco-earthquake-icelandic

- query: `jarðskjálfti OR jarðskjálftinn OR jarðskjálftar`
- window: 1906-04-01 to 1906-09-30, bucket=month
- observed: 3 pages, 1 places
- inspected first hit: 1906-04-01, Vínland - OCR excerpt: "… kaupenda byrjar pví með pessu blaðiogheldur áfram til samsvarandi blaðs næsta ár. Jarðskjálftinn í Californíu. Það er alvanalegt að vart vérði við jarð skjálfta í Californíu, en …"
- source: https://www.britannica.com/event/San-Francisco-earthquake-of-1906

## western-icelanders-icelandic

- query: `Vestur-Íslendingar OR Vestur-Islendingar`
- window: 1902-01-01 to 1908-12-31, bucket=year
- observed: 39 pages, 1 places
- inspected first hit: 1902-03-01, Vínland - OCR excerpt: "Vestur-íslendingar. $ &amp; w a€€«€€€€€€€€€€€«€€€€«€€€:€ay NORDUR.DAKOTA. Á Gardar voru nýlega Gifting …"
- source: https://www.britannica.com/place/Iceland

## russia-unrest-1905-icelandic

- query: `Rússlandi` (mode=phrase)
- window: 1905-01-01 to 1905-12-31, bucket=month
- observed: 18 pages, 1 places
- inspected first hit: 1905-01-01, Vínland - OCR excerpt: "… jafnvel hið heimsfræga vígi Englendinga: Gibraltar, jafnist ekki á við hana. Á Rússlandi eru óeirðir altaf að fara í vöxt OÍT nú er svo komið.að búist er við að öll pjó …"
- source: https://www.britannica.com/place/Russia

## panama-canal-icelandic

- query: `Panama` (mode=phrase)
- window: 1902-01-01 to 1904-12-31, bucket=month
- observed: 20 pages, 1 places
- inspected first hit: 1902-05-01, Vínland - OCR excerpt: "… ágreiningur hef ur verið um það, nú síðast, hvort heldur skyldi grafa skurðinn gegn um Panama, par sem landið er mjóst, eða gegn um Nicaragua, far sem landið er miklu breiðara …"
- source: https://www.britannica.com/topic/Panama-Canal

Shortfall/limits: Icelandic corpus is one title (Vinland, Minneota MN), 540 pages, 1902-1908 only; every entry is therefore Vinland. Hit counts are small (1-39 pages). Weakest entries: iceland-telegraph-1905 (1 page, an announcement of the planned cable and land line) and mont-pelee (2). 10 entries written; nothing from the existing list counted (none existed).

### Italian (`ita`)

- italo-turkish-war-italian: q=`Tripoli`; window 1911-09-01..1912-12-31; 1085 pages / 4 places; snippet: 1911-09-04 L'Italia: Italy stirs, remembering Tripoli; source: https://www.britannica.com/event/Italo-Turkish-War
- ethiopia-invasion-italian: q=`Etiopia OR Abissinia`; window 1935-09-01..1936-07-31; 109 pages / 3 places; snippet: 1935-09-05 La Sentinella: poets invited to go to Ethiopia; source: https://www.britannica.com/event/Italo-Ethiopian-War
- sacco-vanzetti-italian: q=`"Sacco e Vanzetti" OR "Sacco-Vanzetti"`; window 1927-04-01..1927-09-30; 43 pages / 3 places; snippet: 1927-04-09 La Sentinella: last hope of Sacco and Vanzetti in appeal; source: https://www.britannica.com/event/Sacco-and-Vanzetti-case
- messina-earthquake-italian: q=`terremoto AND Messina`; window 1908-12-01..1909-02-28; 131 pages / 4 places; snippet: 1909-02-27 L'Italia: article on the Sicily and Calabria earthquake; source: https://www.britannica.com/event/Messina-earthquake-of-1908
- matteotti-italian: q=`Matteotti`; window 1924-06-01..1924-12-31; 12 pages / 2 places; snippet: 1924-06-21 La Sentinella: Matteotti suppressed for documents he carried; source: https://www.britannica.com/biography/Giacomo-Matteotti
- balbo-flight-italian: q=`Balbo`; window 1933-06-01..1933-09-30; 25 pages / 2 places; snippet: 1933-06-10 La Sentinella: seaplane formation under Italo Balbo to cross the Atlantic; source: https://www.britannica.com/biography/Italo-Balbo
- badoglio-armistice-italian: q=`Badoglio`; window 1943-07-01..1943-10-31; 58 pages / 4 places; snippet: 1943-10-29 L'Araldo: antifascist parties approve Badoglio's action; source: https://www.britannica.com/biography/Pietro-Badoglio
- dante-600-italian: q=`Dante`; window 1921-01-01..1921-12-31; 176 pages / 4 places; snippet: 1921-01-02 La Libera Parola: anniversary of the death of Dante; source: https://www.britannica.com/biography/Dante-Alighieri
- italian-neutrality-italian: q=`neutralità OR neutralita`; window 1914-08-01..1915-05-31; 454 pages / 3 places; snippet: 1914-08-02 L'Italia: Belgian neutrality and the outbreak of war; source: https://www.britannica.com/event/World-War-I

No shortfall: 10 or more including existing entries.

### Japanese (`jpn`)

Japanese search: lang=jpn text is native script (kanji/kana, mixed old/new character forms); the index folds shinjitai/kyujitai (戦争 and 戰爭 both give 2214 pages), so modern forms work. /v1/meta lists a separate ja index (11,173 pages) but lang=jpn native-script queries work directly. Romanized queries (nippon, Japan) hit English text on pages tagged jpn. All Japanese-script pages found are 1942-1945 (WRA camp papers: Manzanar Free Press, Poston Chronicle, Topaz Times, Rocky Shimpo, Colorado Times, Heart Mountain, Minidoka, Gila, Tule Lake/Denson); script queries over 1900-1941 returned 0. jpn-tagged pages of 1911-22 (Hawaii papers) are English text.

Source URLs: reachability curl-checked (200, or 403 from bot-blocking sites: britannica, densho, cdc, loc, si.edu); pages not read in full. okhistory.org entry ids not content-checked.

## hiroshima-atomic-bomb-japanese

- query: `原子爆弾` lang=jpn window 1945-08-01..1945-09-30 bucket=week era=1929-1945
- observed: 30 pages, 3 place(s); first hit 1945-08-07 Kakushu Jiji = Colorado Times
- snippet: 1945-08-07 Kakushu Jiji (Colorado Times): headline report that the atomic bomb was dropped on Hiroshima and the President announced the new weapon.
- source: https://www.britannica.com/event/atomic-bombings-of-Hiroshima-and-Nagasaki

## potsdam-declaration-japanese

- query: `ポツダム AND 宣言` lang=jpn window 1945-07-20..1945-10-31 bucket=week era=1929-1945
- observed: 37 pages, 1 place(s); first hit 1945-08-11 Kakushu Jiji = Colorado Times
- snippet: 1945-08-11 Kakushu Jiji (Colorado Times): surrender-terms article saying the Allies would base conditions on the 26 July Potsdam Declaration.
- source: https://www.britannica.com/event/Potsdam-Declaration

## evacuation-order-japanese

- query: `強制立退` lang=jpn window 1942-06-01..1945-12-31 bucket=month era=1929-1945
- observed: 36 pages, 11 place(s); first hit 1943-01-16 Hāto Maunten Senchineru : Japanese Edition of Heart Mountain Sentinel
- snippet: 1943-01-16 Heart Mountain Sentinel (Japanese edition): residents meet administrators; it avoids opinions on the forced evacuation of Japanese Americans.
- source: https://www.archives.gov/milestone-documents/executive-order-9066

## nisei-volunteers-1943-japanese

- query: `二世 AND 志願` lang=jpn window 1943-01-01..1943-06-30 bucket=week era=1929-1945
- observed: 126 pages, 10 place(s); first hit 1943-01-29 Topaz Times
- snippet: 1943-01-29 Topaz Times: extra edition with the full report to the camp director on the Army's decision to accept Nisei volunteers.
- source: https://encyclopedia.densho.org/442nd_Regimental_Combat_Team/

## 442nd-combat-team-japanese

- query: `第四四二` lang=jpn window 1943-08-01..1945-12-31 bucket=month era=1929-1945
- observed: 171 pages, 12 place(s); first hit 1943-08-19 Topaz Times
- snippet: 1943-08-19 Topaz Times: a volunteer expected to join the 442nd combat team at Camp Shelby, Mississippi.
- source: https://encyclopedia.densho.org/442nd_Regimental_Combat_Team/

## tule-lake-japanese

- query: `ツールレーキ` lang=jpn window 1943-10-01..1944-03-31 bucket=month era=1929-1945
- observed: 82 pages, 8 place(s); first hit 1943-10-01 Denson Tribune
- snippet: 1943-10-01 Denson Tribune (Arkansas): welcome meeting for families transferred from Tule Lake.
- source: https://www.nps.gov/tule/index.htm

## draft-reinstated-japanese

- query: `徴兵` lang=jpn window 1944-01-01..1944-06-30 bucket=week era=1929-1945
- observed: 428 pages, 11 place(s); first hit 1944-01-04 Topaz Times
- snippet: 1944-01-04 Topaz Times: notice telling draft-age evacuees to keep in touch with their local draft boards.
- source: https://encyclopedia.densho.org/Draft_resistance/

## pearl-harbor-japanese

- query: `真珠湾` lang=jpn window 1942-12-01..1943-02-28 bucket=week era=1929-1945
- observed: 11 pages, 7 place(s); first hit 1943-01-01 Topaz Times
- snippet: 1943-01-01 Topaz Times: New Year essay saying the bombs on Pearl Harbor decided the writers' fate in an instant.
- source: https://www.nps.gov/valr/

## tojo-resigns-japanese

- query: `東條 AND 內閣` lang=jpn window 1944-07-01..1944-08-31 bucket=week era=1929-1945
- observed: 10 pages, 1 place(s); first hit 1944-07-19 Rokkī Shimpō = Rocky Shimpo
- snippet: 1944-07-19 Rokki Shimpo (Rocky Shimpo): report that Tojo gave up his concurrent post and a new chief of staff was named.
- source: https://www.britannica.com/biography/Tojo-Hideki

## macarthur-occupation-japanese

- query: `マッカーサー` lang=jpn window 1945-08-15..1945-12-31 bucket=week era=1945-1963
- observed: 39 pages, 2 place(s); first hit 1945-09-01 Manzanar Free Press
- snippet: 1945-09-01 Manzanar Free Press: dispatch describing MacArthur's headquarters; 1945-12-17 Rocky Shimpo on purge directives from MacArthur.
- source: https://www.britannica.com/biography/Douglas-MacArthur

## manzanar-japanese

- query: `マンザナ` lang=jpn window 1942-06-01..1945-12-31 bucket=month era=1929-1945
- observed: 853 pages, 12 place(s); first hit 1942-06-18 Manzanar Free Press
- snippet: 1942-06-18 Manzanar Free Press: a Bank of America branch will open for Manzanar residents.
- source: https://www.nps.gov/manz/index.htm

## poston-japanese

- query: `ポストン` lang=jpn window 1942-06-01..1945-12-31 bucket=month era=1929-1945
- observed: 1399 pages, 12 place(s); first hit 1942-09-10 Manzanar Free Press
- snippet: 1942-09-10 Manzanar Free Press: religious notice saying a priest has been assigned to Poston.
- source: https://encyclopedia.densho.org/Poston/

## granada-amache-japanese

- query: `グラナダ` lang=jpn window 1942-06-01..1945-12-31 bucket=month era=1929-1945
- observed: 874 pages, 12 place(s); first hit 1942-09-29 Manzanar Free Press
- snippet: 1942-09-29 Manzanar Free Press: description of the Colorado camp at Granada, population and climate.
- source: https://www.nps.gov/amch/

## kibei-japanese

- query: `帰米` lang=jpn window 1942-06-01..1945-12-31 bucket=month era=1929-1945
- observed: 311 pages, 11 place(s); first hit 1942-09-03 The Daily Tulean Dispatch
- snippet: 1942-09-03 Daily Tulean Dispatch (Tule Lake): English instruction classes for Kibei.
- source: https://encyclopedia.densho.org/Kibei/

### Lithuanian (`lit`)

## outbreak-wwi-lithuanian

- query: `karas OR karą OR karo`
- window: 1914-07-25 to 1914-09-30, bucket=week
- observed: 211 pages, 1 place(s)
- snippet: 1914-07-31, Lietuva: … traukta, toacl ir ją turės kas kitas atsto vauti; jeigu visoj Europoj kils di delis _karas_, Europos tautoms rei kės atstovų jieškoti kituose kraš tuose, kurie, neturėdami …
- source: https://www.britannica.com/event/World-War-I

## russian-revolution-lithuanian

- query: `"Rusijos revoliucija" OR "Rusijos revoliuciją" OR "Rusijos revoliucijos"`
- window: 1917-03-01 to 1917-06-30, bucket=week
- observed: 30 pages, 1 place(s)
- snippet: 1917-03-02, Lietuva: … kad jis nei socializmo istorijos kaip reik nepažįsta. Nėra jokių fak tų, kad ir _Rusijos revoliuciją_ 1904-1905 metais buių socialistai iškėlę. Juk žinome, kad toj re voliucijoj dalyvavo …
- source: https://www.britannica.com/event/Russian-Revolution-1917

## independence-1918-lithuanian

- query: `nepriklausoma OR nepriklausomybė OR nepriklausomybės OR nepriklausomą`
- window: 1918-02-01 to 1918-04-30, bucket=week
- observed: 19 pages, 1 place(s)
- snippet: 1918-02-01, Lietuva: … žo dį pasakyti yra musų teisė ir prie dermė. Lietuva per amžius džiau gėsi savo _nepriklausomybe_, gi lai ke šios karės ji net daugiau nu kentėjo ir daugiau aukų panešė, negu kitos …
- source: https://www.britannica.com/place/Lithuania

## zeligowski-vilnius-lithuanian

- query: `Želigovskis~ocr OR Zeligowski~ocr`
- window: 1920-10-01 to 1920-11-15, bucket=week
- observed: 13 pages, 1 place(s)
- snippet: 1920-10-15, Draugas: … LENKAMS NORISI PLEBISCITO LIETUVOS TERITORIJOSE. VARSA V A, Spal. 14. — Lenkų gener. _Zeligowski_ (Zell gouski, kaip telegramų tekste buvo paduodama), kurs su Len kų karuomene paėmė …
- source: https://www.britannica.com/place/Vilnius

## us-recognition-lithuanian

- query: `"pripažino Lietuvą" OR "pripažinimas Lietuvos" OR "Lietuvos pripažinimas"`
- window: 1922-07-20 to 1922-09-30, bucket=week
- observed: 23 pages, 1 place(s)
- snippet: 1922-07-25, Draugas: … pradžiugę anglų an,gleka siai. Nes iki šiolei jie turi menkai darbo. GHILE RESPUBLIKA _PRIPAŽINO LIETUVĄ_. WASHINGTON, liepos 25. — Iš Kauno gauta "Eltos" kablegrama, kad respublika Chile …
- source: https://www.britannica.com/place/Lithuania

## stalingrad-lithuanian

- query: `Stalingrad OR Stalingrado OR Stalingradas`
- window: 1943-01-01 to 1943-12-31, bucket=month
- observed: 5 pages, 1 place(s)
- snippet: 1943-01-29, Dirva = Field: … baigia išnaikinti arba suimti nelaisvėn paskuti nius Vokiečius likusius ap suptus _Stalingrado_ fronte. Sako, iš,- 220,000 Vokiečių, apsuktų f/tenai, mažai kas liko ir tie patys …
- source: https://www.britannica.com/event/Battle-of-Stalingrad

## normandy-invasion-lithuanian

- query: `invazija OR Normandijoje OR Normandija`
- window: 1944-06-01 to 1944-07-31, bucket=week
- observed: 10 pages, 1 place(s)
- snippet: 1944-06-09, Dirva = Field: … išstatyti ku 4V -A* ,"7 Cv «&/ 24 |^o.<p></p>EUROPOS ALI ANTAI IŠLI PO PRANCŪZI JOJE _Invazija_ Alijantų įsi veržimas Europon pradėti išlaisvinti ją iš Vokiečių prasidėjo Birželio …
- source: https://www.britannica.com/event/Normandy-Invasion

## roosevelt-petition-lithuanian

- query: `Roosevelto OR Rooseveltas OR Rooseveltą`
- window: 1945-04-10 to 1945-05-31, bucket=week
- observed: 16 pages, 1 place(s)
- snippet: 1945-04-13, Dirva = Field: … Rooseveltienės ir jos įteikė peticiją su milijonu parašu, prašančią Prezidento _Roosevelto_ pagalbos Lietuvos nepriklausomybei atkurti/') Ir Kongreso atstovų skaičių sutaršo …
- source: https://www.britannica.com/biography/Franklin-D-Roosevelt

## nuremberg-trials-lithuanian

- query: `Nuernbergo OR Niurnbergo OR Nurnbergo`
- window: 1946-01-01 to 1948-12-31, bucket=month
- observed: 27 pages, 1 place(s)
- snippet: 1946-01-25, Dirva = Field: VI.-, rj,r w I u DOKUMENTAS NUO KURiO RU SAI RAUSTA _Nuernbergo_ teisme, kite tę­ siama Vokiečių kaltinimas už karo žiaurumus, buvo patiekta svarbus …
- source: https://www.britannica.com/event/Nurnberg-Trials

## displaced-persons-lithuanian

- query: `tremtiniai OR tremtinių OR tremtiniams`
- window: 1948-06-01 to 1949-12-31, bucket=month
- observed: 485 pages, 1 place(s)
- snippet: 1948-06-04, Dirva = Field: _TREMTINIŲ_ GYVE NIMO ŽINIOS LIETUVIAI EINA IŠVIEN SU LATVIAIS Daugelyje Vakarų Vokieti jos …
- source: https://www.trumanlibrary.gov/education/presidential-inquiries/displaced-persons-act

## nato-treaty-lithuanian

- query: `"Šiaurės Atlanto" OR "Atlanto sutartis" OR "Atlanto paktas"`
- window: 1949-04-01 to 1949-05-31, bucket=week
- observed: 3 pages, 1 place(s)
- snippet: 1949-04-08, Dirva = Field: … politikoje Europos valstybių užsienių reikalų ministerial atvyko Washingtoną pasirašyti _Šiaurės Atlanto_ sutarties. Syrijoje įvyko karinis suki limas. Valžią paėmė kraštuti niai nacionalistai …
- source: https://www.britannica.com/topic/North-Atlantic-Treaty-Organization

## korean-war-lithuanian

- query: `Korėja OR Korėjoje OR Korėjos`
- window: 1950-06-20 to 1950-09-30, bucket=week
- observed: 29 pages, 1 place(s)
- snippet: 1950-06-22, Dirva = Field: … diktatorium. ti iš visos Azijos problemų. Kal bant apie Japoniją, reikia ne užmiršti ir _Korėjos_, ir Formo zos ... Dėl Formozos MacArthur dytojas per 50 metų. Jis valdė vyriausybė …
- source: https://www.britannica.com/event/Korean-War

## General

- Latin script (Lietuva, Draugas, Katalikas 1910-22; Dirva 1943-51). Britannica URLs unverified (403); Lithuania link is the country article.

### Creek (`mus`)

Creek (mus): only 4 pages exist, all one issue (Indian Journal, Muskogee, 1876-05-25), in English. 7 entries written; 10 were not possible because the single issue carries no more distinct verifiable topics. Each has 1-3 pages.

Source URLs: reachability curl-checked (200, or 403 from bot-blocking sites: britannica, densho, cdc, loc, si.edu); pages not read in full. okhistory.org entry ids not content-checked.

## centennial-exhibition-creek

- query: `Centennial AND Exhibition` lang=mus window 1876-05-01..1876-06-30 bucket=week era=1865-1877
- observed: 3 pages, 1 place(s); first hit 1876-05-25 The Indian Journal
- snippet: 1876-05-25 Indian Journal (Muskogee): report on the formal opening exercises with President Grant, and a description of the Centennial grounds.
- source: https://www.britannica.com/event/Centennial-Exposition

## black-hills-creek

- query: `"Black Hills" OR Custer` lang=mus window 1876-05-01..1876-06-30 bucket=week era=1865-1877
- observed: 1 pages, 1 place(s); first hit 1876-05-25 The Indian Journal
- snippet: 1876-05-25 Indian Journal: item on the Black Hills appropriation tied to the Sioux giving up the land; notes on miners returning near Custer.
- source: https://www.nps.gov/libi/learn/historyculture/index.htm

## sioux-indian-territory-creek

- query: `Sioux AND "Indian Territory"` lang=mus window 1876-05-01..1876-06-30 bucket=week era=1865-1877
- observed: 1 pages, 1 place(s); first hit 1876-05-25 The Indian Journal
- snippet: 1876-05-25 Indian Journal: Washington dispatch of 23 May on the Cabinet's view that some Sioux might move to Indian Territory.
- source: https://www.okhistory.org/publications/enc/entry?entry=IN012

## burlingame-treaty-creek

- query: `Burlingame` lang=mus window 1876-05-01..1876-06-30 bucket=week era=1865-1877
- observed: 1 pages, 1 place(s); first hit 1876-05-25 The Indian Journal
- snippet: 1876-05-25 Indian Journal: article on efforts to change the Burlingame treaty to bar further Chinese immigration.
- source: https://history.state.gov/milestones/1866-1898/chinese-immigration

## choctaw-election-creek

- query: `Choctaw AND election` lang=mus window 1876-05-01..1876-06-30 bucket=week era=1865-1877
- observed: 1 pages, 1 place(s); first hit 1876-05-25 The Indian Journal
- snippet: 1876-05-25 Indian Journal: a Choctaw newspaper backs Allen Wright for Principal Chief; item that a general election is approaching with three candidates.
- source: https://www.okhistory.org/publications/enc/entry?entry=CH047

## stockbridge-indians-creek

- query: `Stockbridge` lang=mus window 1876-05-01..1876-06-30 bucket=week era=1865-1877
- observed: 1 pages, 1 place(s); first hit 1876-05-25 The Indian Journal
- snippet: 1876-05-25 Indian Journal: letter from the Stockbridge Indians of Wisconsin asking about Indian Territory.
- source: https://www.mohican.com/

## union-agency-creek

- query: `"Union Agency"` lang=mus window 1876-05-01..1876-06-30 bucket=week era=1865-1877
- observed: 1 pages, 1 place(s); first hit 1876-05-25 The Indian Journal
- snippet: 1876-05-25 Indian Journal: directory entry for the US Union Agency serving the Cherokee, Creek, Choctaw, Chickasaw and Seminole nations.
- source: https://www.okhistory.org/publications/enc/entry?entry=UN001

### Navajo (`nav`)

Navajo: one paper, Adahoonilgii (Navajo Service bulletin, 1943-1957), English with Navajo sections; Navajo-orthography OCR is noisy so English terms used. Several entries have 2-7 pages.

Source URLs: reachability curl-checked (200, or 403 from bot-blocking sites: britannica, densho, cdc, loc, si.edu); pages not read in full. okhistory.org entry ids not content-checked.

## navajo-hopi-act-navajo

- query: `"Navajo-Hopi" OR "Navajo Hopi"` lang=nav window 1950-01-01..1950-12-31 bucket=month era=1945-1963
- observed: 6 pages, 1 place(s); first hit 1950-06-01 Adahooniłigii
- snippet: 1950-06-01 Adahoonilgii: council actions and ten-year plans under the newly passed Navajo-Hopi Rehabilitation Act.
- source: https://www.govinfo.gov/app/details/STATUTE-64/STATUTE-64-Pg44

## blizzards-1949-navajo

- query: `blizzard` lang=nav window 1949-01-01..1949-12-31 bucket=month era=1945-1963
- observed: 4 pages, 1 place(s); first hit 1949-03-01 Adahooniłigii
- snippet: 1949-03-01 Adahoonilgii: abbreviated issue because staff effort was concentrated on blizzard relief.
- source: (none verified; the snippet itself is the only source for the blizzard relief)

## long-walk-navajo

- query: `"Long Walk" OR Bosque` lang=nav window 1953-01-01..1953-12-31 bucket=month era=1945-1963
- observed: 7 pages, 1 place(s); first hit 1953-03-01 Adahooniłigii
- snippet: 1953-03-01 Adahoonilgii: history serial introducing the figures in the Bosque Redondo story, including General Carleton.
- source: https://www.nmhistoricsites.org/bosque-redondo

## uranium-navajo

- query: `uranium` lang=nav window 1947-01-01..1957-12-31 bucket=year era=1945-1963
- observed: 30 pages, 1 place(s); first hit 1947-09-01 Adahooniłigii
- snippet: 1947-09-01 Adahoonilgii: Navajo-language explanation of the bomb and the metal uranium.
- source: https://www.epa.gov/navajo-nation-uranium-cleanup

## war-bonds-navajo

- query: `"War Bonds"` lang=nav window 1943-01-01..1945-12-31 bucket=month era=1929-1945
- observed: 2 pages, 1 place(s); first hit 1943-08-02 Adahooniłigii
- snippet: 1943-08-02 Adahoonilgii: Window Rock notice urging War Bonds purchases, in Navajo.
- source: https://home.treasury.gov/about/history

## war-work-navajo

- query: `"war work" OR "war jobs"` lang=nav window 1943-01-01..1944-12-31 bucket=month era=1929-1945
- observed: 3 pages, 1 place(s); first hit 1943-10-01 Adahooniłigii
- snippet: 1943-10-01 Adahoonilgii: many Navajos have left the reservation for war work, school attendance noted.
- source: https://americanindian.si.edu/nk360/navajo-code-talkers/

## tuberculosis-navajo

- query: `tuberculosis OR polio` lang=nav window 1947-01-01..1957-12-31 bucket=year era=1945-1963
- observed: 50 pages, 1 place(s); first hit 1947-05-01 Adahooniłigii
- snippet: 1947-05-01 Adahoonilgii: story of an elderly man with tuberculosis who should have gone to a sanatorium.
- source: https://www.ihs.gov/aboutihs/overview/

## oil-lease-navajo

- query: `oil AND lease` lang=nav window 1953-01-01..1953-12-31 bucket=month era=1945-1963
- observed: 2 pages, 1 place(s); first hit 1953-05-01 Adahooniłigii
- snippet: 1953-05-01 Adahoonilgii: tribe to receive about $3,000,000 from an oil and gas lease sale of 528,000 acres.
- source: https://www.navajonationcouncil.org/

## korean-war-navajo

- query: `Korea AND (war OR soldier*)` lang=nav window 1950-06-01..1953-12-31 bucket=month era=1945-1963
- observed: 5 pages, 1 place(s); first hit 1950-09-01 Adahooniłigii
- snippet: 1950-09-01 Adahoonilgii: Navajo-language item on the land called Korea and soldiers sent there.
- source: https://www.archives.gov/research/military/korean-war

## tribal-council-navajo

- query: `"Tribal Council"` lang=nav window 1943-01-01..1957-12-31 bucket=year era=1945-1963
- observed: 221 pages, 1 place(s); first hit 1943-09-01 Adahooniłigii
- snippet: 1943-09-01 Adahoonilgii: Tribal Council resolution on grazing permits.
- source: https://www.navajonationcouncil.org/

## veterans-navajo

- query: `veterans` lang=nav window 1946-01-01..1948-12-31 bucket=month era=1945-1963
- observed: 22 pages, 1 place(s); first hit 1946-11-01 Adahooniłigii
- snippet: 1946-11-01 Adahoonilgii: Navajo-language report mentioning Veterans Affairs and an address by Chee Dodge.
- source: https://www.va.gov/education/about-gi-bill-benefits/

## window-rock-navajo

- query: `"Window Rock"` lang=nav window 1943-01-01..1957-12-31 bucket=year era=1945-1963
- observed: 327 pages, 1 place(s); first hit 1943-08-02 Adahooniłigii
- snippet: 1943-08-02 Adahoonilgii: Window Rock, Arizona dateline of a war bonds notice.
- source: https://www.navajonationcouncil.org/

### Norwegian (`nor`)

Verified live against index pages-v20261120-1 on 2026-12-09 (US Eastern). Single plain words verified with mode=phrase (implicit in the app); all others without mode. Britannica pages could not be fetched by script (HTTP 403 to bots), so those source URLs are standard slugs not opened by me; the NPS URL returned 200.

## norway-union-dissolution-1905-norwegian

- query: `Folkeafstemningen OR Karlstad`
- window: 1905-06-01 to 1905-12-31, bucket=week
- observed: 82 pages, 3 places
- inspected first hit: 1905-08-04, Decorah-Posten Og Ved Arn - OCR excerpt: "… Badger e Nontrakt med Soo-Banen, at alt bliver taget af den til en By ved Navn Karlstad. Roseau og Badger maa saale des yr 10 Mil forbi (Yreenbush, hvor Jim Hill har sin …"
- source: https://www.britannica.com/place/Norway

## amundsen-south-pole-norwegian

- query: `Sydpolen` (mode=phrase)
- window: 1911-12-01 to 1912-06-30, bucket=week
- observed: 41 pages, 2 places
- inspected first hit: 1911-12-01, Decorah-Posten Og Ved Arn - OCR excerpt: "… Blandt os, som har været sammen med Amundsen, var der bare en Mening: Han vil naa Sydpolen. Der findes ikke Tvil, der eristerer intet hvis. Paa Bladets Forespørgsel om, naar …"
- source: https://www.britannica.com/biography/Roald-Amundsen

## nansen-fram-expedition-norwegian

- query: `Nansen Fram`
- window: 1893-06-01 to 1897-06-30, bucket=month
- observed: 88 pages, 2 places
- inspected first hit: 1893-06-07, Fergus Falls Ugeblad - OCR excerpt: "… gaar Kristianiasjsrden bred og blank, glit rende i Solskinnet. Bed Vinduet sad Fru Nansen og læste, nede ved Stranden hoppede nogle Krager sra Sten til Sten, de er Fruens …"
- source: https://www.britannica.com/biography/Fridtjof-Nansen

## titanic-norwegian

- query: `Titanic` (mode=phrase)
- window: 1912-04-01 to 1912-07-31, bucket=week
- observed: 76 pages, 3 places
- inspected first hit: 1912-04-16, Decorah-Posten Og Ved Arn - OCR excerpt: "… Danmark med WHITE STAR. AMERIOAN eller WHITESTAR-DOMINION LINJERNE. «Olnmpic»» og «Titanic» ti horende WhHite SEtar Line, dc største Tampskibe i Verden samt andre store, …"
- source: https://www.britannica.com/topic/Titanic

## syttende-mai-norwegian

- query: `"Syttende Mai"`
- window: 1890-01-01 to 1920-12-31, bucket=year
- observed: 139 pages, 4 places
- inspected first hit: 1890-05-21, Decorah-Posten - OCR excerpt: "… J. A. Wilson (nrte Marie Jatopson Wig. i» Decorah og Omegn. Den 200de Mai 18M0. Syttende Mai blev ikke iaar seiret med nogen stor Inttetrfr men Stndrnterne ved Luther College …"
- source: https://www.britannica.com/place/Norway

## kensington-runestone-norwegian

- query: `Runesten OR Kensington`
- window: 1898-10-01 to 1899-12-31, bucket=week
- observed: 9 pages, 2 places
- inspected first hit: 1899-02-24, Decorah-Posten - OCR excerpt: "… paa 1de Side.) Fra Konagressen. MMldfund. («n 2ten, der angive at være en nuorsk Runesten, findes ved Nen sington, Minnesota. &#39; Pros. Curme siger, den er sru 1362. Fra Kensing"
- source: https://www.britannica.com/topic/Kensington-Stone

## ibsen-death-1906-norwegian

- query: `Ibsen` (mode=phrase)
- window: 1906-05-20 to 1906-07-31, bucket=week
- observed: 34 pages, 3 places
- inspected first hit: 1906-05-22, Decorah-Posten Og Ved Arn - OCR excerpt: "… Kjerulfs, Ole Vig, JIvar Aasen, Aasmund Binje, Camilla Collett, M. J. Monrad, Henrik Ibsen, Bjørn stjerne Bjørnson, Engebret Hougen, Henrik Krohn, Jonas Lie, Lorenz Dietrichson …"
- source: https://www.britannica.com/biography/Henrik-Ibsen

## bjornson-death-1910-norwegian

- query: `Bjørnson` (mode=phrase)
- window: 1910-04-01 to 1910-07-31, bucket=week
- observed: 65 pages, 3 places
- inspected first hit: 1910-04-01, Decorah-Posten Og Ved Arn - OCR excerpt: "… læet skal først feires til Høsten, da Bankens nye Bygning paa Odnes skal indvies. Bjørnson. Paris, 14de Marts: Bjørnstjerne Bjørnsons Tilstand er ikke foruroligende i Øieblikket …"
- source: https://www.britannica.com/biography/Bjornstjerne-Bjornson

## knute-nelson-senate-1895-norwegian

- query: `"Knute Nelson" OR "Knud Nelson"`
- window: 1895-01-01 to 1895-04-30, bucket=week
- observed: 20 pages, 2 places
- inspected first hit: 1895-01-01, Rodhuggeren - OCR excerpt: "… Han re! i Kongressen, vat valgt i bet gamle Ste Distrikt til at efterfølge Hon. Knute Nelson, og rigtigt vel ubsørte han sine Forpligtelser ber. I hele Staten kan man ikke …"
- source: https://www.britannica.com/biography/Knute-Nelson

## norway-centennial-1914-norwegian

- query: `Hundredaarsfesten OR Grundlovsjubilæet`
- window: 1914-04-01 to 1914-06-30, bucket=week
- observed: 10 pages, 3 places
- inspected first hit: 1914-04-09, Minneapolis Tidende - OCR excerpt: "… Guvernør Hanna har ud nævnt som specielle Udsendinge fra Fargo North Dakota til Hundredaarsfesten i Norge Redaktør Peer Strømme fra Grand Forks, Ole Løvdokken fra Walcot og Dr. …"
- source: https://www.britannica.com/place/Norway

## san-francisco-earthquake-norwegian

- query: `"San Francisco" OR Jordskjælv`
- window: 1906-04-15 to 1906-06-30, bucket=week
- observed: 91 pages, 2 places
- inspected first hit: 1906-04-17, Decorah-Posten Og Ved Arn - OCR excerpt: "… »s tidligere Redaktør, som nu er Medarbeider ved det anseede Blad »Chronicle» i San Francisco, har i Bladets sidste 2øndagsnummer leveret en udmærket Skildring af Holmenkolrendet …"
- source: https://www.britannica.com/event/San-Francisco-earthquake-of-1906

Dropped: women's suffrage 1913 (2 hits, not clearly Norwegian), U-boat war (1 hit).

### Polish (`pol`)

- paderewski-polish: q=`Paderewski`; window 1917-01-01..1919-12-31; 1096 pages / 5 places; snippet: 1919-12-26 Przewodnik Katolicki: Paderewski finishing work as premier; source: https://www.britannica.com/biography/Ignacy-Jan-Paderewski
- pilsudski-polish: q=`Piłsudski`; window 1918-01-01..1921-12-31; 907 pages / 5 places; snippet: 1918-01-28 Dziennik Chicagoski: article on Piłsudski in Weichselmünde; source: https://www.britannica.com/biography/Jozef-Pilsudski
- lattimer-massacre-polish: q=`Lattimer`; window 1897-08-01..1898-03-31; 107 pages / 4 places; snippet: 1897-09-08 Dziennik Chicagoski: strikers marched on Lattimer and Elbervale mines; 1898-03-26 Ameryka: relief for widows; source: https://www.nps.gov/articles/000/lattimer-massacre.htm
- grunwald-500-polish: q=`Grunwald`; window 1910-05-01..1910-09-30; 124 pages / 3 places; snippet: 1910-05-03 Dziennik Chicagoski: notice that 15 July 1910 marks 500 years since the battle; source: https://www.britannica.com/event/Battle-of-Grunwald
- haller-army-polish: q=`"Armia Hallera" OR "armii Hallera" OR "armja Hallera" OR "armię Hallera"`; window 1918-10-01..1919-12-31; 65 pages / 5 places; snippet: 1919-12-11 Zgoda: Jewish soldiers as a separate division of Haller's army; source: https://www.britannica.com/biography/Jozef-Haller
- upper-silesia-plebiscite-polish: q=`plebiscyt AND Śląsk*`; window 1921-01-01..1921-06-30; 245 pages / 4 places; snippet: 1921-01-01 Jedność-Polonia: appeal about communists and the plebiscite in Upper Silesia; source: https://www.britannica.com/place/Upper-Silesia
- versailles-treaty-polish: q=`"traktat pokojowy" OR "traktatu pokojowego" OR "Traktat Wersalski"`; window 1919-04-01..1919-09-30; 457 pages / 5 places; snippet: 1919-04-01 Dziennik Chicagoski: peace treaty text cabled from Paris to Washington; source: https://www.britannica.com/event/Treaty-of-Versailles-1919
- polish-national-alliance-polish: q=`"Związek Narodowy Polski"`; window 1880-01-01..1900-12-31; 242 pages / 4 places; snippet: 1886-10-07 Wiarus: dispute over the Związek Narodowy Polski in the press; source: https://www.britannica.com/topic/Polish-National-Alliance
- polish-soviet-war-polish: q=`bolszewicy AND (Warszawa OR Warszawy)`; window 1920-05-01..1920-10-31; 458 pages / 4 places; snippet: 1920-05-01 Dziennik Chicagoski: Warsaw communique on Bolshevik resistance near Kiev; source: https://www.britannica.com/event/Polish-Soviet-War

No shortfall: 10 or more including existing entries.

### Romanian (`rum`)

## bela-kun-romanian

- query: `"Bela Kun" OR "Béla Kun"`
- window: 1919-04-01 to 1919-08-31, bucket=month
- observed: 3 pages, 1 place(s)
- snippet: 1919-05-24, America: … asa fel ca ali atii sa null poata descifra Gu IL surinta, Leon Trotzky trims lui _Bela Kun_ urmatoarea radio grama: Zine piept Gu orr ce pref. Fa intr una ochi dulci aliatilor …
- source: https://www.britannica.com/biography/Bela-Kun

## bessarabia-romanian

- query: `Basarabia` (mode=phrase)
- window: 1920-04-01 to 1920-12-31, bucket=month
- observed: 98 pages, 1 place(s)
- snippet: 1920-04-06, America: … char sc:siuni din votarea accstci legi. Gu toate accstea proiectul Leg: agrarc din _Basarabia_ trecut Gu uSurinta, in doua zile, prin toate scctiunilc. Partidul liberal declarat …
- source: https://www.britannica.com/place/Bessarabia

## coronation-alba-iulia-romanian

- query: `încoronarea OR încoronare OR Încoronarea`
- window: 1922-09-01 to 1922-11-30, bucket=week
- observed: 16 pages, 1 place(s)
- snippet: 1922-09-25, America: … serbarile incoronarii SuveranilOr vor avea loc i'm zilele de 10, 16 81 II Octombrie. _Incoronarea_ NM. LII. Regelui 81 Reginei sc va face in ziua de Is Octombrie in catedrala de …
- source: https://www.britannica.com/biography/Ferdinand-I-king-of-Romania

## antonescu-romanian

- query: `Antonescu` (mode=phrase)
- window: 1942-01-01 to 1944-12-31, bucket=year
- observed: 34 pages, 1 place(s)
- snippet: 1942-01-10, Românul American: … ideals over the scourge of Hitlerism and all it stands for. Our answer to Gen. lon _Antonescu_ and other Romanian Benedict Arnolds is more arms, more tanks, more planes, more …
- source: https://www.britannica.com/biography/Ion-Antonescu

## pearl-harbor-romanian

- query: `Pearl Harbor OR Pearl-Harbor`
- window: 1942-01-01 to 1942-12-31, bucket=month
- observed: 7 pages, 1 place(s)
- snippet: 1942-01-10, Românul American: … , Uniunea Sovietică şi China să se apuce de Statele Unite. ADUCETI-VA AMINTE DE _PEARL HARBOR_ In acest spirit trădător şi cri minal a fost deslănţuit atacul Ja ponezilor asupra …
- source: https://www.britannica.com/event/Pearl-Harbor-attack

## stalingrad-romanian

- query: `Stalingrad` (mode=phrase)
- window: 1943-01-01 to 1943-03-31, bucket=week
- observed: 2 pages, 1 place(s)
- snippet: 1943-01-30, Românul American: … copiilor lor pentru n fl predată Germanilor. Prizonierii de răsboiu capi ura ţi la _Stalingrad_ numele şi de unde vin nu pot fl menţionate — declară că de pe altarul biseri cilor …
- source: https://www.britannica.com/event/Battle-of-Stalingrad

## korean-war-romanian

- query: `Coreea` (mode=phrase)
- window: 1950-06-20 to 1950-12-31, bucket=month
- observed: 21 pages, 1 place(s)
- snippet: 1950-07-15, Românul American: … faţă în faţă cu sarcina de a crea un a devărat guvern central al po porului în _Coreea_. Astfel, la o conferinţă unde au participat reprezentanţii partidelor politice …
- source: https://www.britannica.com/event/Korean-War

## eisenhower-election-romanian

- query: `Eisenhower` (mode=phrase)
- window: 1952-09-01 to 1952-11-30, bucket=week
- observed: 6 pages, 1 place(s)
- snippet: 1952-09-06, Românul American: … este o lege pentru a în sclăvi pe muncitori”. Ţinuta lui Externă la Fel cu a lui _Eisenhower_ Stevenson a procedat apoi şi tot a recomandat abrogarea le gii Taft-Hartley, dar …
- source: https://www.britannica.com/biography/Dwight-D-Eisenhower

## suez-crisis-romanian

- query: `Suez` (mode=phrase)
- window: 1956-07-20 to 1956-12-31, bucket=month
- observed: 2 pages, 1 place(s)
- snippet: 1956-10-13, Românul American: … tanie a condamnat politica gu vernului Eden cu privire la problema Canalului de _Suez_. La conferinţa anuală ţinută ai ci la 1 octombrie, delegaţii au adoptat o rezoluţie …
- source: https://www.britannica.com/event/Suez-Crisis

## hungarian-revolution-romanian

- query: `Ungaria OR Budapesta`
- window: 1956-10-15 to 1957-01-31, bucket=week
- observed: 5 pages, 1 place(s)
- snippet: 1956-11-10, Românul American: … MILA, Business Manager 0 Punere la Punct Privitoare la Rolul Armatei O.R.S.S. în _Ungaria_ ca—soţia lui. Stefania Lănes cu îi dă bineţe şi o întreabă de sănătate. A ieşit …
- source: https://www.britannica.com/event/Hungarian-Revolution-1956

## cuban-missile-crisis-romanian

- query: `Cuba` (mode=phrase)
- window: 1962-10-15 to 1962-11-15, bucket=week
- observed: 5 pages, 1 place(s)
- snippet: 1962-10-20, Românul American: … puterea AHMED BEN BELLA Ben Bella Spune: Putem Avea Relaţii Bune cu S.U.A. şi cu _Cuba_ Prlm-ministrul Ahmed Ben Bella al Algeriei, care a vizi tat pe preşedintele Kennedy …
- source: https://www.britannica.com/event/Cuban-missile-crisis

## kennedy-assassination-romanian

- query: `Kennedy` (mode=phrase)
- window: 1963-11-15 to 1963-12-31, bucket=week
- observed: 7 pages, 1 place(s)
- snippet: 1963-11-30, Românul American: LYNDON B. JOHNSON preşedintele S.IT.A. Our 50th Year; No. 46 JOHN FITZGERALD _KENNEDY_. cel mai tînâr preşe dinte al patriei noastre adoptive, a fost asasinat mi şeleşte …
- source: https://www.britannica.com/event/Assassination-of-John-F-Kennedy

## General

- Latin script (America 1918-22; Romanian American 1942-63). Coverage gaps 1923-41. Great Union/Alba Iulia queries gave only OCR noise and were dropped. Cuba entry snippet is weak (Ben Bella remark). Britannica URLs unverified (403).

### Russian (`rus`)

## czech-legion-vladivostok-russian

- query: `Владивосток` (mode=phrase)
- window: 1918-06-01 to 1918-09-30, bucket=week
- observed: 1 pages, 1 place(s)
- snippet: 1918-07-06, Svobodnai︠a︡ Rossii︠a︡ = Free Russia: … СйОБОЛНАЧ РOССIЯ ЦЪНА А ОТДЬЛЬНАГО у А НОМЕРА А/оl. 2. ЧЕХO-СЛOВАIIКIЯ ШШ ЗАНЯЛИ _ВЛАДИВОСТОК_ Тгие *гапзlа*юп 1'11с(1 дуНЬ ШеРозlтазlег о!' он ,Iиlу О, 19/8 аз гецшгеД Ьу Ше …
- source: https://www.britannica.com/event/Russian-Civil-War

## lindbergh-russian

- query: `Линдберг` (mode=phrase)
- window: 1927-05-15 to 1927-06-30, bucket=week
- observed: 16 pages, 1 place(s)
- snippet: 1927-05-21, Rassvet = the Dawn: … ПАРИЖ РУЗВЕЛТ ФИЛД, н. И. Вчера, в 7.30 у*гра, молодой американс кий летчик, Чарльз _Линдберг_, ны летел на своем аэроплане “Дух Ст. Луиса" из Нью Норка н Па рпж. Летчик намерен …
- source: https://www.britannica.com/biography/Charles-A-Lindbergh

## la-olympics-russian

- query: `Олимпийские OR олимпиада OR олимпийских`
- window: 1932-07-15 to 1932-08-20, bucket=week
- observed: 5 pages, 1 place(s)
- snippet: 1932-08-01, Rassvet = the Dawn: … шахтерами, губернатор штата намерен отправить войска в район Дикси Бн. Открылись _олимпийские_ игры. ЛОС АНЖЕЛ ОС . В прош лую субботу вице-президент Кур тис открыл _олимпийские_ игры, г: которых участвует около 2.000
- source: https://www.britannica.com/sports/Olympic-Games

## roosevelt-election-russian

- query: `Рузвельт` (mode=phrase)
- window: 1932-06-01 to 1932-11-15, bucket=month
- observed: 63 pages, 1 place(s)
- snippet: 1932-06-22, Rassvet = the Dawn: … открывающейся 27-го июня в Чикаго, победителем вый дет нью-йоркский губернатор Франклин _Рузвельт_. Его счита ют чуть-.ш не верным кандида - том в президенты от демократи ческой …
- source: https://www.britannica.com/biography/Franklin-D-Roosevelt

## five-year-plan-russian

- query: `пятилетка OR пятилетний`
- window: 1930-09-01 to 1931-12-31, bucket=month
- observed: 128 pages, 1 place(s)
- snippet: 1930-09-08, Rassvet = the Dawn: … шахтеров) поль зуются квартирной площадью по 33 кз. фута на душу (см. офици альный “_Пятилетний_ план", том 2, часть 2, издание второе, Москва, 3930, стр. 282). Введены продо вольственные …
- source: https://www.britannica.com/event/Five-Year-Plans

## hitler-chancellor-russian

- query: `Гитлер` (mode=phrase)
- window: 1933-01-20 to 1933-04-30, bucket=week
- observed: 50 pages, 1 place(s)
- snippet: 1933-01-31, Rassvet = the Dawn: … утра до 7 час. вечера. Телефон реданцки: МСЖгое 7261. Уоl. XVII ЛИДЕР ФАШИСТОВ _ГИТЛЕР_ НАЗНАЧЕН ГЕРМАНСКИМ КАНЦЛЕРОМ ПЕРЛИН. —, Президент Гин денбург назначил дидера …
- source: https://www.britannica.com/biography/Adolf-Hitler

## us-recognizes-ussr-russian

- query: `признание Советского Союза OR признании Советов OR признание Советской`
- window: 1933-11-01 to 1933-12-31, bucket=week
- observed: 20 pages, 1 place(s)
- snippet: 1933-11-02, Rassvet = the Dawn: … право убежища. ,| (К лекции 4 ноября в Об-ве Просвещения в: Нью Иорне). Предстоящее _признание_ Сов. _Союза_ Соед. Штатами и восста новление нормальных дипломати ческих отношений выдвигает …
- source: https://history.state.gov/milestones/1921-1936/ussr

## chelyuskin-russian

- query: `Челюскин OR челюскинцы`
- window: 1934-02-01 to 1934-05-31, bucket=week
- observed: 9 pages, 1 place(s)
- snippet: 1934-02-16, Rassvet = the Dawn: … На этом пароходе находилась сов. научная экспедиция во главе с ир(«)|. Шмидтом. «_Челюскин_» был построен и Копенгагене и прошлом году и сне ииально предназначался для из …
- source: https://www.britannica.com/biography/Otto-Yulyevich-Schmidt

## kirov-murder-russian

- query: `Киров` (mode=phrase)
- window: 1934-11-25 to 1934-12-31, bucket=week
- observed: 13 pages, 1 place(s)
- snippet: 1934-12-04, Rassvet = the Dawn: … Ассоншэйгед Прасс, в Ленинграде, в помещении больше вшщой партии, убит Сергей Миро нович _Киров_, 46 лет, один из ста рых большевиков, любимец Ста лина, член Политбюро других высших …
- source: https://www.britannica.com/biography/Sergey-Mironovich-Kirov

## spanish-civil-war-russian

- query: `Испания OR Испании OR испанские`
- window: 1937-01-01 to 1937-12-31, bucket=month
- observed: 68 pages, 1 place(s)
- snippet: 1937-11-08, Rassvet = the Dawn: … отправить ис панским лойялистам и мятежни кам английский план отозвания волонтеров из _Испании_. НОВАЯ ДИПЛОМАТИЧЕСКАЯ ПОБЕДА МУССОЛИНИ НЫО ИОРК. Работу коми тета невмешательства …
- source: https://www.britannica.com/event/Spanish-Civil-War

## moscow-trials-trotsky-russian

- query: `Троцкий` (mode=phrase)
- window: 1937-01-01 to 1938-03-31, bucket=month
- observed: 19 pages, 1 place(s)
- snippet: 1937-11-15, Rassvet = the Dawn: … вдохновителя ми были: Крыленко, которого не ссмненно постигнет та же участь, и _Троцкий_, об‘явленный правите льством СССР, обер-шпионом, вре дителем и агентом Японии, …
- source: https://www.britannica.com/event/Moscow-Trials

## sudetenland-russian

- query: `Чехословакия OR Судеты OR Судетских`
- window: 1938-08-15 to 1938-09-26, bucket=week
- observed: 45 pages, 1 place(s)
- snippet: 1938-08-15, Rassvet = the Dawn: … враждебно относи тся к попытке помощи Чехослова кии. Польша давит на Румынию. Недавно _Чехословакия_ купи ла в России 30 аэропланов. РуПАРOХOДOВЛАДЕЛЬЦЬ! ПРОТЕСТУЮТ ЛОНДОН. Беспомощные …
- source: https://www.britannica.com/event/Munich-Agreement

## General

- Cyrillic (Rassvet, San Francisco 1925-38; one 1918 Free Russia issue). Coverage 1918-19, 1922-23, 1925-38. Czech Legion entry has 1 page with garbled OCR. Britannica URLs unverified (403).

### Slovak (`slo`)

- id: hlinka-slovak-autonomy-slovak
  query: `Hlinka OR Hlinku OR Hlinkom`
  window: 1920-01-01..1924-12-31 (bucket month)
  observed: 109 pages, 1 places; first hit 1920-01-02 Youngstownské Slovenské Noviny = Youngst
  snippet: 2 Jan 1920 Youngstownske Slovenske Noviny: Hlinka reported for Czecho-Slovak unity
  source: https://www.britannica.com/biography/Andrej-Hlinka

- id: masaryk-slovak
  query: `Masaryk OR Masaryka OR Masarykom`
  window: 1920-01-01..1936-12-31 (bucket month)
  observed: 495 pages, 1 places; first hit 1920-01-02 Youngstownské Slovenské Noviny = Youngst
  snippet: 2 Jan 1920 Youngstownske Slovenske Noviny: President Masaryk issues a pastoral letter
  source: https://www.britannica.com/biography/Tomas-Masaryk

- id: stefanik-slovak
  query: `Štefánik OR Štefánika OR Stefanik OR Stefanika`
  window: 1920-01-01..1936-12-31 (bucket month)
  observed: 365 pages, 1 places; first hit 1920-02-06 Youngstownské Slovenské Noviny = Youngst
  snippet: 25 Sep 1936 Youngstownske Slovenske Noviny: celebration of the birthday of Gen. M. R. Stefanik in New York
  source: https://www.britannica.com/biography/Milan-Rastislav-Stefanik

- id: steel-strike-slovak
  query: `oceliarskych OR oceliarski`
  window: 1919-09-01..1920-03-31 (bucket week)
  observed: 5 pages, 1 places; first hit 1920-01-02 Youngstownské Slovenské Noviny = Youngst
  snippet: 2 Jan 1920 Youngstownske Slovenske Noviny: mayor lifts ban on meetings about the steelworkers' strike
  source: https://www.britannica.com/event/Steel-Strike-of-1919

- id: harding-slovak
  query: `Harding OR Hardinga`
  window: 1921-01-01..1923-12-31 (bucket month)
  observed: 99 pages, 1 places; first hit 1921-01-07 Youngstownské Slovenské Noviny = Youngst
  snippet: 7 Jan 1921 Youngstownske Slovenske Noviny: President-elect Harding keeps conferring in Marion, Ohio
  source: https://www.britannica.com/biography/Warren-G-Harding

- id: lindbergh-slovak
  query: `Lindbergh OR Lindbergha`
  window: 1927-05-01..1927-07-31 (bucket week)
  observed: 9 pages, 1 places; first hit 1927-05-13 Youngstownské Slovenské Noviny = Youngst
  snippet: 13 May 1927 Youngstownske Slovenske Noviny: Lindbergh sets out alone across the Atlantic
  source: https://www.britannica.com/biography/Charles-A-Lindbergh

- id: coolidge-slovak
  query: `Coolidge OR Coolidgea`
  window: 1923-01-01..1929-12-31 (bucket month)
  observed: 187 pages, 1 places; first hit 1923-08-03 Youngstownské Slovenské Noviny = Youngst
  snippet: 3 Aug 1923 Youngstownske Slovenske Noviny: Coolidge becomes president after Harding's death
  source: https://www.britannica.com/biography/Calvin-Coolidge

- id: prohibition-slovak
  query: `prohibícia OR prohibíciu OR prohibicia`
  window: 1920-01-01..1933-12-31 (bucket month)
  observed: 139 pages, 1 places; first hit 1920-01-02 Youngstownské Slovenské Noviny = Youngst
  snippet: 2 Jan 1920 Youngstownske Slovenske Noviny: Prohibition brings terrible consequences, poisonous liquor
  source: https://www.britannica.com/event/Prohibition-United-States-history-1920-1933

- id: mussolini-slovak
  query: `Mussolini OR Mussoliniho`
  window: 1922-01-01..1936-12-31 (bucket month)
  observed: 191 pages, 1 places; first hit 1922-12-15 Youngstownské Slovenské Noviny = Youngst
  snippet: 15 Dec 1922 Youngstownske Slovenske Noviny: clergy asked who Mussolini is
  source: https://www.britannica.com/biography/Benito-Mussolini

- id: hoover-slovak
  query: `Hoover OR Hoovera`
  window: 1928-01-01..1933-12-31 (bucket month)
  observed: 268 pages, 1 places; first hit 1928-01-13 Youngstownské Slovenské Noviny = Youngst
  snippet: 13 Jan 1928 Youngstownske Slovenske Noviny: Ohio primary dispute over Hoover as a candidate
  source: https://www.britannica.com/biography/Herbert-Hoover

- id: roosevelt-election-slovak
  query: `Roosevelt OR Roosevelta`
  window: 1932-10-01..1933-04-30 (bucket week)
  observed: 34 pages, 1 places; first hit 1932-10-07 Youngstownské Slovenské Noviny = Youngst
  snippet: 28 Apr 1933 Youngstownske Slovenske Noviny: Roosevelt plans for return of better times
  source: https://www.britannica.com/biography/Franklin-D-Roosevelt

- id: hitler-slovak
  query: `Hitler OR Hitlera`
  window: 1930-01-01..1936-12-31 (bucket month)
  observed: 170 pages, 1 places; first hit 1930-10-03 Youngstownské Slovenské Noviny = Youngst
  snippet: 3 Oct 1930 Youngstownske Slovenske Noviny: Fascist party led by Adolf Hitler wins election gains
  source: https://www.britannica.com/biography/Adolf-Hitler

Note: Britannica source URLs are from memory (site blocks bots, not fetched); USHMM URL verified 200.

### Slovenian (`slv`)

## titanic-slovenian

- query: `Titanic` (mode=phrase)
- window: 1912-04-10 to 1912-06-15, bucket=week
- observed: 18 pages, 2 place(s)
- snippet: 1912-04-18, Narodni Vestnik = National Herald: … 1494 človeških žrtev. N«w» Fnundlandi j«, 15 aprila^—• Največji parni", ua HVitu. _Titanic_". laat White Htar druibe, zadel ,ie sinou ok»'i M. »iiv ob velikanski, I'M« .'cvljev …
- source: https://www.britannica.com/topic/Titanic

## calumet-strike-slovenian

- query: `Calumet OR Calumetu`
- window: 1913-07-15 to 1914-05-01, bucket=month
- observed: 145 pages, 2 place(s)
- snippet: 1913-07-22, Proletarec: … solidarnost delavcev, lahko stre verige kapi talixma. Delavski pregled. Delavci, pozor! V _Calumetu_, Mich., iu okolici s«' pripravljajo rudarji na veliki strajk, kateri ima izbruhniti …
- source: https://www.nps.gov/kewe/learn/historyculture/index.htm

## colorado-coal-strike-slovenian

- query: `Ludlow OR Colorado`
- window: 1913-09-01 to 1914-06-30, bucket=month
- observed: 119 pages, 2 place(s)
- snippet: 1913-09-30, Proletarec: … bakra v Michiganu. Trinidad. Colo, 81. sept. - Prvi korak baronov premoga Y julnem _Colorado_ ie bill, da so pcklicali milico V dotiGno okrozie elm Sc je pri6ela stavka $500 …
- source: https://www.britannica.com/event/Ludlow-Massacre

## sarajevo-1914-slovenian

- query: `Sarajevo` (mode=phrase)
- window: 1914-06-20 to 1914-08-31, bucket=week
- observed: 14 pages, 2 place(s)
- snippet: 1914-07-02, Narodni Vestnik = National Herald: … progia-{morilci." •'»ojt. »»t ko vii-, Dalmacija, 30. juni i bodela moralu! ja.— It _Sarajevo_ »ta dospeli aem »red Wdiseein. N»*le- kaj posebnim vlakom trupli pre o, ki je vjyel …
- source: https://www.britannica.com/event/Assassination-of-Archduke-Franz-Ferdinand

## corfu-declaration-slovenian

- query: `Krfska OR Krf`
- window: 1917-05-01 to 1917-08-31, bucket=week
- observed: 5 pages, 1 place(s)
- snippet: 1917-08-07, Proletarec: … bi narod ostal čreda ovae, ki nima druge pravice, -kakor slediti ko - štrunu. _ _KRFSKA_ KONFERENCA. iDa se misli na tako nedemokratično reševa nje jugoslovanskega vprašanja …
- source: https://www.britannica.com/place/Yugoslavia

## spanish-influenza-slovenian

- query: `influenca` (mode=phrase)
- window: 1918-09-01 to 1918-12-31, bucket=week
- observed: 22 pages, 1 place(s)
- snippet: 1918-10-04, Glas Svobode: … nakopala ob porodu svojega sina. Poročila sta se nekako pred šestnajstimi meseci. _INFLUENCA_ ŠE NI PONEHA. LA. Washingt6n, D. C. — _Influenca_ se še širi v vojaških taboriščih. V štiri in dvajsetih urah, ki so kon čal
- source: https://www.cdc.gov/flu/pandemic-resources/1918-pandemic-h1n1.html

## carinthian-plebiscite-slovenian

- query: `plebiscit` (mode=phrase)
- window: 1920-09-01 to 1920-11-30, bucket=week
- observed: 4 pages, 1 place(s)
- snippet: 1920-10-05, Glas Svobode: … Nemčijo in prepreči zvezo med tema dvoma narodoma, če bi pred lagani avstrijski _plebiscit_ izpadel v prilog rečene zveze. (Avstrijski narodni zfbor je na prvega oktoibra …
- source: https://www.britannica.com/place/Carinthia

## treaty-of-rapallo-slovenian

- query: `Rapallo` (mode=phrase)
- window: 1920-10-01 to 1920-12-31, bucket=week
- observed: 4 pages, 1 place(s)
- snippet: 1920-11-09, Glas Svobode: … receno mesto tudi italijanska delegaciJa. Santa Margherita Sc nahaJa OBJ "a livu _Rapallo_ V blizini Genove. Pariz. 7. nov. = Bolgarska de legacija, XII Sc nahaja tukaj je …
- source: https://www.britannica.com/place/Yugoslavia

## roosevelt-1945-slovenian

- query: `"predsednik Roosevelt" OR "predsednika Roosevelta" OR "predsednikom Rooseveltom"`
- window: 1945-04-12 to 1945-05-15, bucket=week
- observed: 15 pages, 2 place(s)
- snippet: 1945-04-13, Enakopravnost: … obžalovanje nad smrtjo predsednika Rooee velta. Rekel je: "Ameriški narod žaluje ob smrti _predsednika Roosevelta_ ne glede na politično prepriča nje. Zed. države in vsi narodi sveta so izgubili …
- source: https://www.britannica.com/biography/Franklin-D-Roosevelt

## hiroshima-slovenian

- query: `atomska bomba OR atomske bombe`
- window: 1945-08-01 to 1945-08-31, bucket=week
- observed: 18 pages, 2 place(s)
- snippet: 1945-08-07, Enakopravnost: … konference velikih treh v Polsdamu, da je bila pred 16 urami nad Japonsko prvič rabljena _atomska_ _bomba_, ki poseda eksplozivno moč 20,000 tonov dinamita TNT. Kakor razvidno iz predsednikove …
- source: https://www.britannica.com/event/atomic-bombings-of-Hiroshima-and-Nagasaki

## General

- Latin script (Proletarec, Narodni Vestnik, Glas Svobode, Enakopravnost). Coverage 1906-22 and 1942-47. Britannica URLs unverified (403 to scripts); NPS link is the Keweenaw NHP history index, not a strike-specific page.

### Spanish (`spa`)

- guerra-con-espana-1898: "guerra con España" OR "Guerra Hispano-Americana" OR "guerra hispanoamericana" 1898-01..1899-12 month; 89/4; Boletin Mercantil de Puerto Rico 1898-01-23 on war desires against Spain. https://www.loc.gov/classroom-materials/united-states-history-primary-source-timeline/progressive-era-to-new-era-1900-1929/spanish-american-war/
- jose-marti-spanish: "José Martí" 1895..1898 month; 126/5; La Democracia 1898-12-21 on Martí's verse. https://www.britannica.com/biography/Jose-Marti
- canal-de-panama-spanish: "Canal de Panamá" 1903..1914 month; 1094/9; La Correspondencia de Puerto Rico 1903-01-10 on the Pacific and the Panama canal. https://www.britannica.com/topic/Panama-Canal
- porfirio-diaz-1910-spanish: "Porfirio Díaz" 1910..1911 month; 95/5; Boletin Mercantil de PR 1910-01-03 on Zelaya proposing union to President Díaz. https://www.britannica.com/biography/Porfirio-Diaz
- francisco-madero-spanish: "Francisco Madero" OR "Francisco I. Madero" 1910..1913 month; 213/7; El Nuevo Mexicano 1913-12-11 on hiding Madero's father. https://www.britannica.com/biography/Francisco-I-Madero
- zapata-morelos-spanish: Zapata AND Morelos 1911..1919 year; 260/7; La Prensa 1919-12-28 on pursuit of Zapata's followers after his death. https://www.britannica.com/biography/Emiliano-Zapata
- pancho-villa-1916-spanish: "Pancho Villa" 1916-03..07 week; 29/3 (small); El Tucsonense 1916-03-11, US troops ordered to capture Villa. https://www.britannica.com/biography/Pancho-Villa
- segunda-guerra-mundial-spanish: "Segunda Guerra Mundial" 1939..1945 month; 111/6; La Opinion 1939-05-17 on delaying the second world war. https://www.britannica.com/event/World-War-II
  No shortfalls.

### Serbian (`srp`)

## balkan-wars-serbian

- query: `Куманово OR Битољ OR Скопље`
- window: 1912-10-01 to 1913-01-31, bucket=week
- observed: 7 pages, 1 place(s)
- snippet: 1912-10-24, Amerikanski Srbobran: … шину, трећа д|ра.ма Новом Пазару чвтврта увдуж жељезначке пруге од Риотовца на _Скопље_. Из ЂустендимаБугарска, нреће удружена српско бу гарска војска према гранпци. Турска …
- source: https://www.britannica.com/event/Balkan-Wars

## salonika-front-serbian

- query: `Солунски фронт OR Солун`
- window: 1916-01-01 to 1918-12-31, bucket=month
- observed: 140 pages, 1 place(s)
- snippet: 1916-11-09, Amerikanski Srbobran: … I скорашње операцпјо. Ј АМЕРИКАНСКИ Пипбург. Па., 'Рчнн с. 9 Н '.Ф' 19ПЈ СРПСКИ _ФРОНТ_ _Солун_. 7. нов. У Бптољској областп води се жесто -Iга артиљеријска борба. Србп су разорили …
- source: https://www.britannica.com/event/Macedonian-Front

## kingdom-sch-1918-serbian

- query: `"Срба, Хрвата и Словенаца"`
- window: 1918-09-01 to 1919-06-30, bucket=month
- observed: 123 pages, 1 place(s)
- snippet: 1918-09-21, Amerikanski Srbobran: … Србије евуда се спомнљо са дпвљењом и иобожlпш попгговањем. Паше жеље за уједнљеље _Срба. Хрвата и Словенаца_ у једну моћпу незавнспу држа ву. свуда се лрпмају са љубављу и надим да ће велттка …
- source: https://www.britannica.com/place/Yugoslavia

## radic-shooting-serbian

- query: `Радић` (mode=phrase)
- window: 1928-06-01 to 1928-09-30, bucket=week
- observed: 35 pages, 1 place(s)
- snippet: 1928-06-21, Amerikanski Srbobran: … да формнра кабинет, нзабравши поје министре иамеђу иајбол.их ио штичких г.чава. _Радић_ рече, да не кели да иидн днктатуру, сугеришуци чосч.l нејасио, да човек који 6и …
- source: https://www.britannica.com/biography/Stjepan-Radic

## king-alexander-marseille-serbian

- query: `Марсеј` (mode=phrase)
- window: 1934-09-01 to 1935-03-31, bucket=week
- observed: 6 pages, 1 place(s)
- snippet: 1934-10-30, Amerikanski Srbobran: … доноси на првој страни у с црном оквиру: “КРАЉ АЛЕКСАНДАР. Приликом доласка у 1 _Марсеј_ жртва атентата. Ј И министар спољних послова Барту мртав. Атен татор линчован.” …
- source: https://www.britannica.com/biography/Alexander-king-of-Yugoslavia

## simovic-coup-serbian

- query: `Симовић` (mode=phrase)
- window: 1941-03-01 to 1941-05-31, bucket=week
- observed: 9 pages, 1 place(s)
- snippet: 1941-03-28, Amerikanski Srbobran: АМЕРИ КДНСКИ _ СРБОБРАН ВОЈСНА ИНДРОД ИЗВЕЛИ ПРЕВРАТ Генерал _Симовић_, и цела војска преко ноћи су зба= цили намесништво и поставили Краља на престо …
- source: https://www.britannica.com/place/Yugoslavia

## pearl-harbor-serbian

- query: `Перл Харбор` (mode=phrase)
- window: 1941-12-01 to 1942-02-28, bucket=week
- observed: 16 pages, 1 place(s)
- snippet: 1941-12-08, Amerikanski Srbobran: … погинуло 350 људи прилчком Јапаиског напада из ваздуха, и да је у изненадном нападу на _Перл Харбор_ у Хонолулу погот,ен амерички ратни брод “Оклахома, којн се налази у пламену. Извештаји …
- source: https://www.britannica.com/event/Pearl-Harbor-attack

## mihailovic-chetniks-1941-serbian

- query: `Дража Михаиловић` (mode=phrase)
- window: 1941-01-01 to 1942-12-31, bucket=month
- observed: 91 pages, 1 place(s)
- snippet: 1941-11-24, Amerikanski Srbobran: … ОДГОВОР ПУК. МИХАИЛО ВИћА, ГЛАВНОКОМАНДУЈУћЕГ СРПСКЕ ВОЈСКЕ Међутим, пуковник г. _Дража Михаиловић_ дао Је следећн од говор: “НЕ ЖЕЛИМ ДА ИСПИТУ ЈЕМ ДА ЛИ ЈЕДАН НЕМАЧКИ ОФИЦИР ИМА …
- source: https://www.britannica.com/biography/Draza-Mihailovic

## tito-partisans-serbian

- query: `Тито` (mode=phrase)
- window: 1943-01-01 to 1946-12-31, bucket=month
- observed: 1133 pages, 1 place(s)
- snippet: 1943-01-19, Amerikanski Srbobran: … него оно начнсто. право начнсто, ко је Генерал Дража Михаиловић н четннцн, а ко јс _Тито_, Нађ н партнзани? Са поздравом “Срби на окуп’ што је одавно чекало да се неком …
- source: https://www.britannica.com/biography/Josip-Broz-Tito

## mihailovic-trial-serbian

- query: `Михаиловић` (mode=phrase)
- window: 1946-03-01 to 1946-08-31, bucket=week
- observed: 127 pages, 1 place(s)
- snippet: 1946-03-11, Amerikanski Srbobran: … преузму бпвшу машинерију Јапана*' ца, саопштнла је Енглеска Совјетима КАЖУОНИ! _МИХАИЛОВИћ_ СЕ КРИЈЕ ПО ПЛАНИНАМА Праг, 10 марта Геперпл (Мајор Влалпмир Велсбнт. заме јник …
- source: https://www.britannica.com/biography/Draza-Mihailovic

## cominform-split-serbian

- query: `Информбиро` (mode=phrase)
- window: 1948-06-01 to 1948-12-31, bucket=month
- observed: 2 pages, 1 place(s)
- snippet: 1948-10-11, Amerikanski Srbobran: … балканског совјета" мора напустити, пошто је Тито "магаломан" како се каже у ре золуцији _Информбиро_-а. У Москви се ствара нови план, да се Македонија прикључи Бугао ској и тако совјетској …
- source: https://www.britannica.com/topic/Cominform

## trieste-dispute-serbian

- query: `Трст` (mode=phrase)
- window: 1953-01-01 to 1954-12-31, bucket=month
- observed: 84 pages, 1 place(s)
- snippet: 1953-03-10, Amerikanski Srbobran: … Балкан", сваког лана од 9 пре подне ло 9 увече. ГЛАВНО СТОВАРИШТЕ У СЛОБОДНОЈ ЛУЦИ _ТРСТ_. ГЛАВНА КАНЦЕЛАРИЈА У ЧИКАГУ ОКIЕКТ СОММЕКСЕ 54 КАЦВОIРН 5Т., Коот 908 СНIСАСO …
- source: https://www.britannica.com/place/Trieste

## tesla-death-serbian

- query: `Тесла` (mode=phrase)
- window: 1943-01-01 to 1943-03-31, bucket=week
- observed: 17 pages, 1 place(s)
- snippet: 1943-01-08, Amerikanski Srbobran: … Ц данас најбољн џ (Настиак ма 2-ој страми) т Иетак, 8 Јануара, 1943 УМРО НИКОЛА _ТЕСЛА_ Њујорк, 7 јан. (АП) —На српски Божиб умро је у Њујорку велики Србин и научник, …
- source: https://www.britannica.com/biography/Nikola-Tesla

## pupin-death-serbian

- query: `Пупин` (mode=phrase)
- window: 1935-03-01 to 1935-06-30, bucket=week
- observed: 14 pages, 1 place(s)
- snippet: 1935-03-04, Amerikanski Srbobran: … откуда је поцрпао госп. Др. Пупнн то своје огњено родољуб ље? Како 'е то г. Др. _Пупин_ у 1 својој красној књнзи “Ол паш |кака до научен.ака" написао, о снова томс њсговом …
- source: https://www.britannica.com/biography/Michael-Pupin

## General

- Script: Cyrillic (Amerikanski Srbobran, 1906-1963; coverage gaps 1900-05, 1908, 1913-15, 1922). Queries are Cyrillic. Exact-word searches miss OCR variants; first snippets inspected.
- Britannica pages returned HTTP 403 to automated checks, so those URLs were not fetched; slugs are from memory.

### Swedish (`swe`)

Verified live against index pages-v20261120-1 on 2026-12-09 (US Eastern). Single plain words verified with mode=phrase (implicit in the app); all others without mode. Britannica pages could not be fetched by script (HTTP 403 to bots), so those source URLs are standard slugs not opened by me; the NPS URL returned 200.

## andree-balloon-expedition-swedish

- query: `Andrée Ballong`
- window: 1897-06-01 to 1897-12-31, bucket=week
- observed: 3 pages, 1 places
- inspected first hit: 1897-08-04, Minnesota Stats Tidning - OCR excerpt: "… Henderson, Whitemouth uppgifvit sig pa aftonen den % juli ha sett en- kolossal ballong styra kurs i lnordostlig riktning. Aftonen var ovanligt lugn och klar och ballongen …"
- source: https://www.britannica.com/biography/Salomon-August-Andree

## john-ericsson-death-1889-swedish

- query: `"John Ericsson"`
- window: 1889-03-01 to 1889-06-30, bucket=week
- observed: 5 pages, 1 places
- inspected first hit: 1889-03-13, Skaffaren - OCR excerpt: "… storartade mekaniska uppfinningar 6fver hela verlden bekante svenske ingeni5ren kapten John Ericsson, afled den mars New York den h5ga aldern af 90 Or. Ericsson hade varit sjuk en- …"
- source: https://www.britannica.com/biography/John-Ericsson

## sweden-norway-union-1905-swedish

- query: `Karlstad OR Unionsupplösning OR unionen`
- window: 1905-06-01 to 1905-12-31, bucket=week
- observed: 11 pages, 1 places
- inspected first hit: 1905-06-02, Svenska Monitoren - OCR excerpt: "… prosten J.. O. Chrysander / Nora Sandsj0 och hade vid sin bortgang Ell fyllt 80 ar. KARLsTAD. Posttjsnsteman for skingrare. Hos k. bfhde har general poststyrelsen begart anstallande …"
- source: https://www.britannica.com/place/Sweden

## first-nobel-prizes-swedish

- query: `Nobel` (mode=phrase)
- window: 1901-12-01 to 1902-02-28, bucket=week
- observed: 5 pages, 1 places
- inspected first hit: 1902-01-03, Svenska Monitoren - OCR excerpt: "… adress tillställts Leo Tolstcy: “Till Leo Tolstoyl Med anledning ?f att det literära Nobel pri et nu f ör första gången bllfvit utdeladt, önska vi undertecknade, svenska …"
- source: https://www.britannica.com/biography/Alfred-Nobel

## swedish-general-strike-1909-swedish

- query: `Storstrejken OR Storstrejk`
- window: 1909-07-01 to 1909-10-31, bucket=week
- observed: 6 pages, 1 places
- inspected first hit: 1909-08-27, Svenska Monitoren - OCR excerpt: "HI It 7! K£ I 1 » /i 7 *&#39;? v ■■ &#39; k‘‘‘ STOCKHOLM. Storstrejken. De under veckan emottagna telegrammen från Stockholm tyda samstämmigt på att storstrejken numera kan a"
- source: https://www.britannica.com/place/Sweden

## linnaeus-bicentennial-swedish

- query: `Linné` (mode=phrase)
- window: 1907-05-01 to 1907-06-30, bucket=week
- observed: 2 pages, 1 places
- inspected first hit: 1907-06-14, Svenska Monitoren - OCR excerpt: "… Wendelberg Anderson från Freehold, Pa., kallad till synodens missionsfält i Montana. Linné-fest firades den 23 maj på kvällen i Armory i Duluth, Minn., på föranstaltande …"
- source: https://www.britannica.com/biography/Carolus-Linnaeus

## titanic-swedish

- query: `Titanic` (mode=phrase)
- window: 1912-04-01 to 1912-07-31, bucket=week
- observed: 9 pages, 1 places
- inspected first hit: 1912-04-12, Svenska Monitoren - OCR excerpt: "… tons dubbelpropeller-åugare afgå foljande dagar till och från &#39;‘Olympic” oeh ‘‘Titanic&quot; tillMrande White Star Line som Mr da sttirsta cxjhflnai-te Angara i vhrlden, samt …"
- source: https://www.britannica.com/topic/Titanic

## world-war-outbreak-swedish

- query: `Världskriget` (mode=phrase)
- window: 1914-07-01 to 1915-06-30, bucket=month
- observed: 3 pages, 1 places
- inspected first hit: 1914-10-23, Svenska Monitoren - OCR excerpt: "… tid. En immanfattande fraiiyrtällning af en världspolitik, hvilken ledt •am till världskriget, är därför imdgängligt för hvar och en som j vill döma dagens stora händel ■r i …"
- source: https://www.britannica.com/event/World-War-I

## san-francisco-earthquake-swedish

- query: `"San Francisco" jordbäfning OR jordbäfningen`
- window: 1906-04-15 to 1906-06-30, bucket=week
- observed: 3 pages, 1 places
- inspected first hit: 1906-04-20, Svenska Monitoren - OCR excerpt: "… hoiju velerare Michaelson och Bene dicks i Stockholm med fyrtitusen riksdaler. San Francisco ruiner Ed utbrot cfverallt / staden och intet vatten fanns att slacka lagorna. San Fr"
- source: https://www.britannica.com/event/San-Francisco-earthquake-of-1906

## stockholm-olympics-1912-swedish

- query: `Olympiska OR Olympiska spelen`
- window: 1912-06-01 to 1912-08-31, bucket=week
- observed: 3 pages, 1 places
- inspected first hit: 1912-07-19, Svenska Monitoren - OCR excerpt: "… flickor dock mer. Det är ett fasligt stim På gator och torg och gälen Allt för Olympiska spelen. (Här är glosan som rimmet stock holmsk, Men accenten är genuint skånsk.) “"
- source: https://www.britannica.com/event/Stockholm-1912-Olympic-Games

## spanish-american-war-swedish

- query: `"spanska kriget" OR Kuba`
- window: 1898-04-01 to 1898-09-30, bucket=week
- observed: 3 pages, 1 places
- inspected first hit: 1898-04-01, Svenska Monitoren - OCR excerpt: "… glittrande strålebad. I Oakland, Neb„ insamlades i onsdags för de nödlidandes på Kuba räkning två tons mjöl, bö nor, salt kött och andra matvaror i långa banor samt …"
- source: https://www.britannica.com/event/Spanish-American-War

## augustana-synod-swedish

- query: `Augustana synod OR Augustanasynoden`
- window: 1880-01-01 to 1924-12-31, bucket=year
- observed: 102 pages, 4 places
- inspected first hit: 1880-01-01, Minnesota Stats Tidning - OCR excerpt: "… tackande, och ALT arbete arnnar for samlingen CORA fore varen. Den Evang. Luth. Augustana.forsamlin. gen Norrdala (afveni Providence) har besok en- och AMMAN gang af nagon …"
- source: https://www.britannica.com/topic/Augustana-Synod

## swedish-emigration-swedish

- query: `Utvandring OR Utvandringen`
- window: 1880-01-01 to 1924-12-31, bucket=year
- observed: 87 pages, 4 places
- inspected first hit: 1880-05-13, Minnesota Stats Tidning - OCR excerpt: "… och begagna dem som husdjur, pa grund af deras vida karaktar. gUti Italien.s dar utvandringen under senare aren antagit f6rvsnande pro- .portioner. har5 man rf6rs6kt genom tyangsatgarde"
- source: https://www.britannica.com/place/Sweden

Note: Swedish pages are mostly Svenska Monitoren (Minnesota/Nebraska), so all event windows are from that paper; counts are small (2-11) except Augustana and emigration. Dropped (0 hits): Strindberg 1912, Oscar II death 1907.

### Yiddish (`yid`)

- id: beilis-trial-yiddish
  query: `בייליס`
  window: 1913-01-01..1913-12-31 (bucket month)
  observed: 37 pages, 1 places; first hit 1913-01-09 Der Morgen Zshurnal = the Jewish Morning
  snippet: Jan 1913 Morgen Zshurnal: hopes Beilis will be freed of the murder charge
  source: https://www.britannica.com/event/Beiliss-Affair

- id: titanic-yiddish
  query: `טיטאניק`
  window: 1912-04-01..1912-05-31 (bucket week)
  observed: 11 pages, 1 places; first hit 1912-04-18 Der Morgen Zshurnal = the Jewish Morning
  snippet: Apr 1912 Morgen Zshurnal: report of the Titanic disaster; OCR is noisy
  source: https://www.britannica.com/event/Titanic

- id: balfour-declaration-yiddish
  query: `דעקלאראציע OR באלפור`
  window: 1917-11-01..1918-01-31 (bucket week)
  observed: 20 pages, 1 places; first hit 1917-11-11 Yidishes Ṭageblaṭṭ = the Jewish Daily Ne
  snippet: Dec 1917 Yidishes Tageblatt: issue devoted to the English declaration for Eretz Yisrael
  source: https://www.britannica.com/event/Balfour-Declaration

- id: allenby-jerusalem-yiddish
  query: `אלענבי`
  window: 1917-11-01..1918-03-31 (bucket week)
  observed: 3 pages, 1 places; first hit 1917-12-23 Yidishes Ṭageblaṭṭ = the Jewish Daily Ne
  snippet: Dec 1917 Yidishes Tageblatt: Arabs in Palestine said to see Allenby as a messiah
  source: https://www.britannica.com/biography/Edmund-Allenby-1st-Viscount-Allenby

- id: kerensky-1917-yiddish
  query: `קערענסקי`
  window: 1917-03-01..1917-11-30 (bucket month)
  observed: 62 pages, 1 places; first hit 1917-03-05 Yidishes Ṭageblaṭṭ = the Jewish Daily Ne
  snippet: Mar-Nov 1917 Yidishes Tageblatt: Duma deputy Kerensky criticises the government; later Bolshevik-Kerensky fighting
  source: https://www.britannica.com/biography/Aleksandr-Kerensky

- id: sacco-vanzetti-yiddish
  query: `סאקא`
  window: 1927-04-01..1927-09-30 (bucket month)
  observed: 30 pages, 1 places; first hit 1927-04-10 Yidishes Ṭageblaṭṭ = the Jewish Daily Ne
  snippet: 10 Apr 1927 Yidishes Tageblatt: death sentence for Nicola Sacco and Bartolomeo Vanzetti by electric chair
  source: https://www.britannica.com/event/Sacco-and-Vanzetti-case

- id: western-wall-1929-yiddish
  query: `כותל`
  window: 1929-08-15..1929-09-30 (bucket week)
  observed: 14 pages, 1 places; first hit 1929-08-20 Der Morgen Zshurnal, Yidishes Ṭageblaṭ =
  snippet: 24 Sep 1929 Morgen Zshurnal: article on the Western Wall and the Balfour Declaration
  source: https://www.britannica.com/event/Western-Wall-riots

- id: hitler-1933-yiddish
  query: `היטלער`
  window: 1933-01-01..1933-12-31 (bucket month)
  observed: 555 pages, 1 places; first hit 1933-01-01 Der Morgen Zshurnal, Yidishes Ṭageblaṭ =
  snippet: Dec 1933 Morgen Zshurnal: Hitler to issue an order concerning Nazi children
  source: https://www.britannica.com/biography/Adolf-Hitler

- id: warsaw-ghetto-1943-yiddish
  query: `"וארשאווער געטא"~4 OR "ווארשאווער געטא"~4 OR "וארשע געטא"~4 OR "ווארשע געטא"~4`
  window: 1943-04-01..1943-07-31 (bucket week)
  observed: 28 pages, 1 places; first hit 1943-04-15 Der Morgen Zshurnal = Jewish Journal and
  snippet: 15 Apr 1943 Morgen Zshurnal: epidemic raging in the Warsaw ghetto
  source: https://encyclopedia.ushmm.org/content/en/article/warsaw-ghetto-uprising

- id: marshall-plan-yiddish
  query: `מארשאל פלאן`
  window: 1947-06-01..1948-12-31 (bucket month)
  observed: 216 pages, 1 places; first hit 1947-06-17 Der Morgen Zshurnal = Jewish Journal and
  snippet: 17 Jun 1947 Morgen Zshurnal: Britain to consult Russia on the Marshall Plan
  source: https://www.britannica.com/event/Marshall-Plan

- id: israel-statehood-yiddish
  query: `מדינת ישראל`
  window: 1948-05-01..1948-06-30 (bucket week)
  observed: 119 pages, 1 places; first hit 1948-05-16 Der Morgen Zshurnal = Jewish Journal and
  snippet: 16 May 1948 Morgen Zshurnal: New York celebrates the founding of the Jewish state at Madison Square Garden
  source: https://www.britannica.com/event/Israeli-War-of-Independence

Note: OCR is noisy; queries use spellings verified live. All hits are New York papers so places=1.

Note: Britannica source URLs are from memory (site blocks bots, not fetched); USHMM URL verified 200.
