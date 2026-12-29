# CLAUDE.md: PM Dashboard

Briefing for any Claude session (Claude Code, a scheduled routine, or a chat thread) that works in this repo.
Read it before changing anything.

## What this is

A personal daily dashboard for one product manager, opened mostly on a phone (Safari and a Home Screen web app).
It is a single password-locked page on GitHub Pages: `https://amanjauhri.github.io/pmdashboard/`.

This GitHub site is the **main copy**. A separate dashboard on claude.ai still exists and is fed by the same morning
routine, but design changes go here, not there.

**The repo is public.** Anyone can read every file and every past commit. Only encrypted data may ever be committed.

## How it works

```
raw data (fetched by a routine, never committed)
        │
        ▼
build/build.py  ──uses──▶ build/template.html, build/analysts.py, build/*.json banks
        │
        ▼
index.html  =  template.html with one line replaced: `const PAYLOAD = /*__PAYLOAD__*/null`
               → `const PAYLOAD = {salt, iter, wiv, wk, iv, ct, z}`  (encrypted, gzipped JSON)
```

- **Encryption:** `build.py seal()` gzips the page data and encrypts it with AES-256-GCM using a random content key.
  The content key is wrapped with the password (PBKDF2-SHA256, 600,000 rounds); the wrap lives in
  `build/keywrap.json` and is copied into every page. The browser unwraps it with WebCrypto (`unwrap()` /
  `openPayload()` in the template).
- **Remember on this device:** after the password, the page can keep the unwrapped key on that device so later opens
  skip the password. How it is stored is being hardened in PR #10 (moves it from `localStorage` to a non-extractable
  key in IndexedDB, adds a Content-Security-Policy and no-referrer). Check whether that PR is merged before touching
  the lock code.
- **Service worker (`sw.js`):** network-first for the page (falls back to the cached copy offline or after 8 s), caches
  only this site's images. The cached page is the same encrypted file, so nothing readable is stored.
- **`index.html` is generated.** It differs from `template.html` only in the `PAYLOAD` line. Never hand-edit it.
- `robots.txt` and a `noindex` meta keep it out of search engines. `.nojekyll` makes Pages serve files as-is.

### build.py commands

| Command | Used by | What it does |
|---|---|---|
| `init --password PW` | once, by hand | Writes a new `keywrap.json`, prints a new content key. **Never run this in the repo**: it would lock out the routines and every past page. |
| `build --raw DIR --key HEX --out index.html` | daily refresh | Builds the whole page from the raw files. Reads the previous `index.html` to carry forward history (portfolio track, last weekly verdicts). |
| `prior --html index.html --key HEX --out FILE` | weekly verdicts | Pulls last week's verdicts out of the live page. |
| `rerate --html index.html --key HEX --raw DIR --out index.html` | weekly verdicts | Swaps only the stock verdicts into the live page. Refuses unless today's `Daily refresh <date>` commit exists, and self-checks that nothing else changed. |

The content key is passed on the command line by the routines only. It is never written to a file in this repo.

## Data sources (all fetched by routines, none stored in the repo)

- **Fold:** this and last month's transactions, credit cards → Daily spend, monthly budget bar, credit cards, Monday look-back.
- **Kite (Zerodha):** holdings, summary, mutual funds, and (weekly) 3 years of daily candles → Portfolio, stock verdicts.
  Kite needs a fresh sign-in regularly; when it lapses, the page shows a red banner (`kiteBanner()`).
- **claude.ai dashboard files:** `daily_brief` and `ai_news` → PM case of the day, AI today, parts of Fintech PM Lab.
- **LinkedIn reads**, concall notes, portfolio history snapshots → their sections.
- **Screener + news (weekly)** → `analysts.py` fundamentals and technicals scores.
- **Built-in banks, no fetch:** `build/fintech_concepts.json` (one concept per weekday, card 1 = Mon 2026-12-21) and
  `build/fintech_teardowns.json` (one app per Mon-Sun week, from the same Monday).

## Routines that touch this repo

| Routine | When (IST) | Commit message | Notes |
|---|---|---|---|
| PM Dashboard daily refresh | Mon-Fri 10:33 | `Daily refresh YYYY-MM-DD` | Lives in a claude.ai project (edited only from its Scheduled page). Fetches data, runs `build`, pushes `index.html` around 10:45-11:05. |
| PM Dashboard weekly stock verdicts | Mon 10:33 | `Weekly verdicts YYYY-MM-DD` | Gathers its own data, waits for that day's refresh commit (up to 12:15), then `prior` + `analysts.py draft` + debate + `rerate`. |
| PM Dashboard backup check | Mon-Fri 11:41 | none | Reports only if that day's refresh commit is missing. |

**Keep those commit messages exactly as written.** `rerate` and the "Past 3 days" strip (`recent_pages()`) find days
by them.

## Page sections (top to bottom)

- **Kite banner:** red strip above everything when Kite is signed out or the refresh is late.
- **Header:** date and greeting, then glance tiles (budget, portfolio, today's case, this week's teardown).
- **Needs your attention:** card bills due or overdue, cards that stopped syncing.
- **Past 3 days strip:** tap a day to open that day's `index.html` from git history, decrypted with the same key.
  Nothing extra is stored.
- **Section nav**, then the sections:
- `#week` **Last week, in one look:** Mondays only. Spend vs the week before, portfolio market move, weekly movers.
- `#money` **Daily spend:** yesterday and month, monthly budget bar (resets on the 1st; excludes rent, card bills,
  investments, untagged), top categories, credit cards.
- `#markets` **Portfolio:** four headline numbers, then two folded menus: "Your stocks" (profit plan, every stock with
  call, tendency score and gain, latest results) and "Funds, industries and how you're doing" (vs Nifty 50, value over
  time, allocation, industries, mutual funds).
- `#case` **PM case of the day**, with past cases.
- `#ai` **AI today:** top 3 stories by rank.
- `#lab` **Fintech PM Lab:** daily fintech concept, weekly teardown, interview question, term.
- `#li` **LinkedIn reads:** plain-language summaries.
- `#brain` **Memory gym:** Memory palace, Number memory, Mental maths.
- **Footer:** "Refreshed <date, time>" and "Forget this device".

**Deep links must keep working:** `#spends`, `#stocks` / `#portfolio`, `#pm-case`, `#memory-gym` (an iPhone widget
uses them), plus any section id.

`initGym()` (workout, calorie tracker, Supabase sync) is still in the template but is never called. Don't revive it
unless asked.

## How to make a change safely

1. **Edit `build/template.html`** (layout, styles, client JS) or `build/build.py` / `build/analysts.py` (data).
   The routines rebuild from the template every weekday, so a template change becomes permanent.
2. **To make a template change live at once**, refill `index.html` with the new template plus the *current* payload:
   copy the existing `const PAYLOAD = {...};` line from `index.html` into the new template's placeholder. No key needed.
   Check first that old template + current payload reproduces today's `index.html` byte for byte.
3. **Data changes (build.py)** show up at the next daily refresh, since rebuilding the payload needs the key.
4. **Test with a throwaway key** in a temp copy (`init` there, `build` with made-up raw files, render with jsdom or a
   headless browser). Cover: normal data, Kite signed out, a Monday, the deep links, wrong password.
   Delete test output; never commit a test `keywrap.json` or test `index.html`.
5. **Open a PR**, one change per PR, with a plain Before / After description. Don't merge without the owner's yes.
6. **Before merging**, if `main`'s `index.html` moved (a refresh landed), rebuild `index.html` on the branch from
   main's latest payload + the new template. Otherwise the merge rolls the data back a day.
7. After merging, confirm the "pages build and deployment" run for the commit succeeded.

## Rules

- **Never weaken or remove the password lock.** No plaintext fallback, no debug mode that skips it, no lowering of the
  PBKDF2 rounds, no logging of the key or decrypted data.
- **Never commit plaintext personal data or secrets:** no raw Fold/Kite files, ratings, holdings, amounts, spending,
  budgets, passwords, content keys, API keys or tokens. `.gitignore` covers `raw/` and `*.raw.json`; keep raw data in
  `/tmp`. Remember that git history is public forever.
- **Never run `build.py init` in the repo or change `keywrap.json`** unless the owner asks for a key rotation (which
  also needs the routines' key updated).
- **Never hand-edit `index.html`.**
- **Mobile-first.** Design for a phone screen; keep scrolling short (fold long blocks).
- **The GitHub site is the main copy.** Don't move features to the claude.ai dashboard.
- **Don't change routines from here.** Describe any needed routine change in the PR; the owner applies it.
- **Kite is read-only.** Never place, change or cancel orders, GTTs or alerts.
- **Plain English on the page.** Short sentences, no jargon without a one-line explanation; no buy/sell instructions.
- **Only talk to this site, GitHub and the CDNs already used.** Don't add third-party scripts or trackers.
