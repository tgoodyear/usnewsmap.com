# 17: Visual design

This is the site's visual design manual: the principles, the tokens in `web/src/styles.css`, and the rules for combining components. It describes the site as it is. [07](07-frontend-design.md) describes how each part behaves (keyboard, focus, URL state, tests), and this document does not repeat it. The deliberate exceptions are in §17.8. When the CSS drifts from a rule here, bring the CSS to the rule; don't change the rule to fit the drift.

## 17.1 Principles

1. **The search and the map come first.** Everything else on a screen is quieter than the search box, the map and the result they produce. A new element earns its place by helping someone search or read a result.
2. **Plain surfaces.** One warm paper ground, white panels, fine 1px rules, one accent colour. No gradients, no decorative shadows, no ornament. Colour carries meaning (the accent marks what can be pressed, the map ramp marks counts) and nothing else.
3. **Plain words.** Sentence case, short labels, units stated ("pages containing the phrase"). Say what something is: examples are "examples", not "the searches".
4. **Nothing a reader needs is hidden.** Disclosures hold extra or reference material (more examples, technical details), never the answer.
5. **Accessible by default.** WCAG 2.2 AA is a requirement, checked by axe in the end-to-end tests ([07 §7.6](07-frontend-design.md#76-accessibility-wcag-22-aa)).

## 17.2 Colour

Every colour is a custom property on `:root`, with a dark value under `prefers-color-scheme: dark`. Components use the tokens, never a literal colour, with one exception: the page view ([07 §7.14](07-frontend-design.md#714-page-view-2026)) draws its layer on fixed paper and ink colours (`.pv-layer`: `#fbfaf6` and `#1b1b1b`) in both themes, because it stands in for a scan of paper. Keep it that way.

| Token                        | Job                                                                     | Light                           | Dark                            |
| ---------------------------- | ----------------------------------------------------------------------- | ------------------------------- | ------------------------------- |
| `--bg`                       | Page ground                                                             | `#f6f4ef`                       | `#14181d`                       |
| `--panel`                    | Cards, panels, inputs, buttons                                          | `#ffffff`                       | `#1d232b`                       |
| `--ink`                      | Body text and headings                                                  | `#1d232b`                       | `#e8e6e1`                       |
| `--muted`                    | Secondary text: blurbs, hints, captions, footer                         | `#56606b`                       | `#a9b1ba`                       |
| `--line`                     | Borders and rules                                                       | `#d6d2c8`                       | `#333c47`                       |
| `--accent`                   | Links, link buttons, the primary button, selected state                 | `#1f3a5f`                       | `#9fc3ec`                       |
| `--accent-ink`               | Text on `--accent`                                                      | `#ffffff`                       | `#0e1a28`                       |
| `--brand`                    | The US outline mark only: a sepia "newsprint ink", neither red nor blue | `#8a6d3b`                       | `#d4b483`                       |
| `--mark`                     | Highlighted search words in snippets                                    | `#ffe08a`                       | `#6b5616`                       |
| `--bar`, `--bar-active`      | Timeline bars, and the bar at the playhead                              | `#9aa7b5`, `#c4374a`            | `#5b6775`, `#f08a8f`            |
| `--danger`, `--warn`, `--ok` | Errors, warnings, success, always with words (never colour alone)       | `#8f1d2c`, `#8a5300`, `#1e6b3a` | `#ffb4b4`, `#f2c26b`, `#8fd6a4` |

**Contrast.** Each text token against `--bg` and `--panel`, light then dark:

| Token      | Light (bg / panel) | Dark (bg / panel) |
| ---------- | ------------------ | ----------------- |
| `--ink`    | 14.4 / 15.8        | 14.3 / 12.7       |
| `--muted`  | 5.8 / 6.4          | 8.2 / 7.3         |
| `--accent` | 10.4 / 11.5        | 9.8 / 8.7         |
| `--danger` | 8.0 / 8.8          | 10.6 / 9.4        |
| `--warn`   | 5.8 / 6.3          | 10.8 / 9.6        |
| `--ok`     | 5.9 / 6.5          | 10.5 / 9.3        |

All pass 4.5:1. `--line` (about 1.5:1) is for borders only, never text. A new token needs a dark value, and its text use needs 4.5:1 on both grounds.

**Links.** `--accent` is too close to `--ink` (under 3:1) to mark a link by colour alone, so links inside running text (paragraphs, the footer's credits) are underlined. Standalone links and link buttons aren't. Hover and keyboard focus underline both (WCAG 1.4.1, see the comment above `a` in `styles.css`).

**Map colours** are not UI tokens and are set in [07 §7.4](07-frontend-design.md#74-visual-encoding): the sequential pages ramp in `web/src/lib/scale.ts` (pale yellow to plum, varying mostly in lightness), the diverging relative-rate scale, the time palette for median date, and the States choropleth. They are validated for colour-vision deficiency and both themes there.

## 17.3 Type

**Faces.** The system UI stack (`system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`) for everything, with no web fonts to load. Georgia appears in two places only: the page view's OCR words (`.pv-word`), which stand in for newsprint, and the italic "i" glyph of the info buttons (`.infotip__button`, `.info-button`).

**Scale.** Six sizes for interface text. Pick from these; don't add a seventh. The page view's OCR words are not interface text: each word's size comes from its box on the scan, in `cqw` units ([07 §7.14](07-frontend-design.md#714-page-view-2026)), and may be smaller than the scale.

| Size                         | Use                                                                                                                                   |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| `clamp(1.6rem, 4vw, 2.4rem)` | The page's one `h1` (home, dataset details)                                                                                           |
| `1.25rem`                    | Panel and dialog titles; an example's name (`h1`) over its results                                                                    |
| `1.1rem`                     | Section headings, the brand                                                                                                           |
| `1rem`                       | Body text, inputs, buttons                                                                                                            |
| `0.9rem`                     | Secondary UI: card blurbs, table cells, era buttons' lists, legends                                                                   |
| `0.8rem`                     | The smallest text: captions, badges, axis labels. Nothing goes smaller, except the "i" glyph inside an info button, which is an icon. |

**Weight.** 400 for text, 600 for headings and section headers inside a page, 700 for `h1`, card titles and the brand. Hierarchy comes from size and weight, not colour: headings are `--ink`, never `--accent`.

**Measure.** Running text stops at about 70 characters (`max-width: 62ch` on the home intro; `.empty` caps the home column at 860px).

## 17.4 Space, shape and depth

**Spacing scale.** 2, 4, 6, 8, 12, 16, 24, 32 and 48px, with 2px only for the tightest controls (pill padding, a badge). `--gap` (12px) is the default gap between siblings in a grid or row.

- 4 to 8px inside a control or between a label and its value.
- 12 to 16px between related items: cards in a grid, rows in a list, a control and the thing it extends.
- 24 to 32px between groups. A new section starts with 32px and, when it is a separate way in (§17.6), a 1px `--line` rule.
- 48px above and below a reading page's column (`.empty`).

**Shape.** `--radius` (6px) on cards, panels, buttons, notices and inputs. Pills (`999px`) only for a row of choices like the era buttons. Circles (`50%`) only for round icon buttons and map dots.

**Depth.** The page is flat: panels are told apart by `--panel` against `--bg` and a 1px `--line` border, not by shadow. Only things floating over other content get a shadow: tooltips, popovers and menus use `0 4px 16px rgb(0 0 0 / 0.15)`.

**Motion.** Short and functional: opacity fades of 150 to 180ms, and the dataset progress bar's width change at 300ms. Things move on their own only to show work in progress or playback: the search progress bar (1.2s loop), the spinner (0.8s loop) and the timeline while it plays. `prefers-reduced-motion: reduce` turns transitions off.

## 17.5 Layout

**Breakpoints.** Two:

- **Phone, up to 640px.** One column; the search bar's match mode and dates move into Options; lists stack under the map ([07 §7.2](07-frontend-design.md#72-layout-and-wireframes)).
- **Wide, 1100px and up.** The search stays on one row, with the filters behind Options.

Between them is the tablet layout. Use these two values for new rules.

**Widths.** Reading pages (home, privacy, credits) centre one column of at most 860px. The results view uses the full width, with the map taking what the lists don't.

**Targets.** Every control is at least 24px in both directions (WCAG 2.2 target size). Buttons are 36px tall; a link in a list of links gets `min-height: 24px` and `line-height: 24px`.

## 17.6 Components

What each building block is for. Behaviour and accessibility details are in [07](07-frontend-design.md).

| Component                  | Class                           | Use it for                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| -------------------------- | ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Primary button             | `.button.button--primary`       | The one main action on a screen: Search. One per view.                                                                                                                                                                                                                                                                                                                                                                                                 |
| Button                     | `.button`                       | Other actions: Options, Share, Download CSV.                                                                                                                                                                                                                                                                                                                                                                                                           |
| Link button                | `.link-button`                  | A small action tied to the thing above it: "Show more examples", "Show fewer", "About". Looks like a link, is a `<button>`.                                                                                                                                                                                                                                                                                                                            |
| Segmented control          | `.segmented`                    | Two to four mutually exclusive views: Points / Heat / States, Pages / Relative rate.                                                                                                                                                                                                                                                                                                                                                                   |
| Card                       | `.example`                      | An example search on the home page: bold title, one-line `--muted` blurb, whole card is the link.                                                                                                                                                                                                                                                                                                                                                      |
| Section disclosure         | `<details>`                     | Extra material a visitor opens on purpose: "Browse examples by era" and "Browse examples by language" on the home page (`.browse-examples`), Technical details on the dataset page (`.status-technical`). The summary reads as a heading, not a link: 600 weight in `--ink`. The home page's spans the column with a chevron at the far end, because it starts a section of its own; the dataset page's keeps the browser's triangle inside its panel. |
| Choice pills               | `.browse-examples__eras`        | Picking one of up to about eight short options inside an opened section. `aria-pressed` marks the chosen one, filled with `--accent`.                                                                                                                                                                                                                                                                                                                  |
| Notice                     | `.notice`, `.notice--error`     | A message about the current result (filters in use, no matches, an error). Words first; the border colour repeats the meaning.                                                                                                                                                                                                                                                                                                                         |
| Tooltip, info tip, popover | `.tooltip`, `.infotip`          | Short explanations on demand, floating with the shadow above.                                                                                                                                                                                                                                                                                                                                                                                          |
| Table                      | `.status-table`, `.pages-table` | Lists with columns. Number columns use tabular figures (`font-variant-numeric: tabular-nums`) so digits line up.                                                                                                                                                                                                                                                                                                                                       |

## 17.7 Patterns

**Actions and sections.** An action that extends something sits right under it, with no extra space: "Show more examples" under the cards. A different way in to the same content is its own section: 32px down, a rule, and a summary that looks like a heading. Two different actions never sit as two matching links stacked together.

**One primary action.** Each view has at most one `.button--primary`. Everything else is a plain button or a link button.

**Progressive disclosure.** Show three, offer more: three example cards, five list entries, the first 25 table rows, each with a "Show more" that says what it adds. Disclosures start closed when their content is optional and open when a link needs them (on phones, the Options panel starts open when the search uses a setting it holds, except on an example, which its name describes).

**Empty, loading and error states.** Every view that loads data has all three. Empty states suggest a next step (an example to try, a filter to remove). Loading dims the previous result rather than blanking it. Errors say what failed and what still works.

**Counts and units.** Group thousands ("23,766,187 pages"), give the unit every time, and write unknown values as "—" ([07 §7.4](07-frontend-design.md#74-visual-encoding) for map legends).

**Words.** Sentence case for everything, including buttons and headings. Name things by what a reader knows them as. The project's writing rules (no em dashes, plain headings, no sales voice) are in [`.claude/skills/noslop/SKILL.md`](../../.claude/skills/noslop/SKILL.md).

## 17.8 Exceptions

#2265 and #2266 brought `web/src/styles.css` onto the scales above; measured on 2 December 2026, every font size, spacing value, radius, shadow and breakpoint is on them except these, which are deliberate:

- The dataset page's four step cards go to one row at `min-width: 900px`, a content breakpoint with a comment in the CSS.
- `.visually-hidden` uses `margin: -1px` and a 1px box, the standard screen-reader-only pattern.
- `code` on the dataset page is `0.95em`, relative to the text around it.
- Highlighted search words (`.hit mark`) round their corners by `2px`, so the highlight hugs the word.
- The page view's fixed paper and ink colours and scan-sized OCR words (§17.2, §17.3).

A new exception needs a comment in the CSS saying why, and a line here.
