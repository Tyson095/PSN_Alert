# PSN Gift Card Alert Bot

A Telegram alert bot that watches Indian retailers for PlayStation gift cards
(₹1,000 / ₹2,000 / ₹3,000 / ₹4,000 / ₹5,000) and notifies you about:

- **Back in stock** (including `OUT_OF_STOCK → UNKNOWN → IN_STOCK`)
- **Price drops**
- **Discount / cashback text changes**
- **A daily availability report** at 09:00 Asia/Kolkata

It runs as a **one-shot job on GitHub Actions**: start, check each enabled
product once, send any notifications, write state, exit. No server, no
long-lived process, no database — state lives in the committed JSON file
`state/state.json`.

Detection logic is shared by both entry points in
`psn_gift_card_alert_bot/core.py`, so local runs and CI runs behave identically.

---

## Repository layout

| Path | Purpose |
| --- | --- |
| `github_runner.py` | CI entry point: one monitoring cycle, then exit |
| `.github/workflows/monitor.yml` | Schedule, secrets, state persistence |
| `psn_gift_card_alert_bot/core.py` | Config, state, extractors, alert rules, Telegram |
| `psn_gift_card_alert_bot/bot.py` | Optional local long-running process (pairing, `/status`) |
| `psn_gift_card_alert_bot/config/products.yaml` | Product list; `enabled: true/false` |
| `state/state.json` | Persisted observations and last report date (committed; contains no chat id) |
| `tests/test_core.py` | 295 tests for state, transitions, dedup, extractors (incl. GYFTR's JSON feed, Woohoo's inventory ledger, e2z's Store API fallback, Hubble's voucher-product API), bounded fetch retries, the enable-candidate signal, one-message-per-run dispatch with per-website quiet windows, report totals, message splitting, chat-id isolation, repository config pins |
| `requirements.txt` | Runtime dependencies (canonical) |
| `requirements-dev.txt` | Test dependencies (`pytest`) |

---

## Setup

### 1. Create the Telegram bot (once)

1. Open Telegram, talk to `@BotFather`, send `/newbot`, follow the prompts.
2. Copy the **bot token**.
3. Get your **chat id** (the id of your private chat with the bot):
   - easiest: open Telegram, talk to `@userinfobot`, and it replies with your
     id; or
   - local pairing: run `python -m psn_gift_card_alert_bot.bot` once and send
     `/start` — the bot replies with these instructions (the pairing lasts
     only for that local session).
4. Add both values as GitHub Actions secrets (step 2 below).

> **Never paste the token or the chat id into a chat, an issue, or a commit.**
> Both are read only from environment variables (`TELEGRAM_BOT_TOKEN`,
> `TELEGRAM_CHAT_ID`), and every log line and error message is scrubbed
> through `core.scrub()` before it is written. The chat id is **not** stored
> in `state/state.json` — that file holds only product observations and
> report scheduling.

### 2. Add the GitHub secrets (once)

1. Open the repository on GitHub → **Settings** → **Secrets and variables** →
   **Actions**.
2. Click **New repository secret** twice and create:

   | Name | Value |
   | --- | --- |
   | `TELEGRAM_BOT_TOKEN` | the token from BotFather (type it in the web form; it is not stored in the repository and never appears in logs) |
   | `TELEGRAM_CHAT_ID` | your private chat id (from `@userinfobot`, see step 1.3) |

The workflow reads them as `${{ secrets.TELEGRAM_BOT_TOKEN }}` and
`${{ secrets.TELEGRAM_CHAT_ID }}` and passes them to the process via the
environment. Neither is ever echoed, ever written to `state/state.json`, and
ever printed. If `TELEGRAM_CHAT_ID` is missing the cycle still runs, but
alerts and reports are skipped with a warning.

### 3. Enable scheduled runs

After the workflow file is on the default branch, GitHub enables the
`schedule` trigger automatically. You can also start a run manually:

**Actions → PSN Gift Card Monitor → Run workflow**

---

## Schedule (and how the 5-minute loop actually runs)

```yaml
workflow_dispatch:             # fired from outside, every 5 minutes
schedule:
  - cron: '7,37 * * * *'       # fallback: GitHub's own scheduler
  - cron: '30 3 * * *'         # 09:00 Asia/Kolkata = 03:30 UTC
```

### Why GitHub's own scheduler is not the main trigger

Measured from this repository's own run history:

| gap between scheduled runs | observed |
|---|---|
| 01:55 → 05:28 | 3.5 h |
| 05:28 → 11:41 | 6.0 h |
| 11:41 → 17:29 | 5.8 h |
| 17:29 → 22:19 | 4.8 h |
| 22:19 → next | nothing for 2+ h |

The `30 minutes` written in the YAML is not what happens — GitHub queues
scheduled workflows on busy minutes and delays them by hours, sometimes
skipping ticks entirely. By contrast a `workflow_dispatch` sent at 00:38:48
had its run created at **00:38:50**: two seconds.

That difference decides whether the bot is useful. The ₹2,000 and ₹4,000
cards sell out in 10–15 minutes; against a five-hour check the chance of
catching one is about 1 in 20, against a five-minute check it is effectively
certain.

### The external trigger

An outside scheduler POSTs to the dispatch endpoint every five minutes.

**Endpoint**

```
POST https://api.github.com/repos/Tyson095/PSN_Alert/actions/workflows/411251017/dispatches
```

**Headers**

```
Authorization: Bearer <PAT>
Accept: application/vnd.github+json
Content-Type: application/json
X-GitHub-Api-Version: 2022-11-28
```

**Body**

```json
{"ref":"refs/heads/main"}
```

**Success is `204 No Content`.** GitHub's own documentation says `200`; the
live endpoint returns `204`, which is what any health check must expect.

#### Step 1 — create a token (once)

1. GitHub → Settings → Developer settings → Personal access tokens →
   **Fine-grained tokens** → Generate new token
2. **Repository access → Only select repositories → PSN_Alert.** A
   fine-grained token must name the repository even though it is public, or
   every call returns `404`.
3. **Permissions → Repository permissions → Actions → Read and write.**
4. Pick an expiry you will remember. **When it expires the schedule stops
   silently** — the only sign is a `401` in the cron history.

That is the entire scope. It cannot read or write code, cannot see secrets,
and does nothing outside this one repository.

#### Step 2 — create the job (once)

[cron-job.org](https://www.cron-job.org) is free, accepts arbitrary custom
headers and POST bodies, and allows up to 60 executions/hour — this needs 12.

| Field | Value |
|---|---|
| URL | `https://api.github.com/repos/Tyson095/PSN_Alert/actions/workflows/411251017/dispatches` |
| Method | `POST` |
| Schedule | `*/5 * * * *` |
| Body | `{"ref":"refs/heads/main"}` |
| Header `Authorization` | `Bearer <PAT>` |
| Header `Accept` | `application/vnd.github+json` |
| Header `Content-Type` | `application/json` |

Press **Test run** — it must return `204`. Then open the **Actions** tab and
confirm a run started.

#### Step 3 — confirm it is really on time

cron-job.org keeps two days of execution history with response codes:

| Code | Meaning |
|---|---|
| `204` every 5 minutes | healthy |
| `401` | token expired, or wrong scope |
| `404` | token cannot see the repo (repository not selected) |
| `403` | token lacks Actions: write |

The second check is the run list itself: **Actions → PSN Gift Card Monitor**
should show a dispatch roughly every five minutes.

### What a cycle costs

- **Retailers:** one request per distinct URL — 12 requests across 6 hosts
  per cycle, with a 2-second pause between real requests. Entries that share
  a page (Rooter's five variants, StanShop's four, Woohoo's five, GYFTR's
  four, Hubble's five) are fetched once, not once each.
- **GitHub:** the repository is public, so Actions minutes are unlimited. A
  cycle takes about 30 seconds, comfortably inside a 5-minute window.
- Nothing here bypasses CAPTCHA, authentication or anti-bot protection.

### Fallback

The `schedule` triggers stay. If the external job dies, monitoring degrades to
GitHub's slow cadence instead of stopping outright. Duplicate alerts are
impossible either way: a restock is only recorded when the previous known
status was `OUT_OF_STOCK`.

Because `report_due` is evaluated on **every** cycle, the daily report also
lands within five minutes of 09:00 IST instead of whenever GitHub's scheduler
gets around to it.

---

## Running locally (optional)

Local runs are only needed to pair the bot or to debug a selector. Normal
monitoring happens on GitHub Actions.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Put the token and (optionally) the chat id in a local `.env` (this file is
gitignored and must never be committed):

```
TELEGRAM_BOT_TOKEN=123456:ABC-your-token
TELEGRAM_CHAT_ID=123456789
```

`TELEGRAM_CHAT_ID` is optional locally: without it, `/start` pairs the bot
for the current session only and the bot replies with instructions for
persisting it. Neither value is ever written to `state/state.json` or logs.

Then:

```powershell
# One cycle, no notifications, no state write (safe to test anywhere)
python github_runner.py --dry-run

# One real cycle (sends alerts, writes state/state.json)
python github_runner.py

# Force the daily report right now
python github_runner.py --report

# Optional: long-running local bot with /start, /status, /report, /help
python -m psn_gift_card_alert_bot.bot
```

**Do not run `bot.py` and the scheduled workflow at the same time.** Two
Telegram pollers conflict (HTTP 409) and the two processes would race on the
state file.

Exit codes for `github_runner.py`: `0` cycle done (individual product
failures are warnings), `1` fatal config/state error, `2` every enabled
product failed (likely blocking or a page change).

---

## Configuration

Edit `psn_gift_card_alert_bot/config/products.yaml`:

| Field | Meaning |
| --- | --- |
| `id` | Stable unique id (state key — do not change it later) |
| `retailer` / `denomination` | Labels used in alerts and reports |
| `url` | Exact product/variant URL (for `gyftr_api`, the brand's JSON feed; for `woohoo_api`, the product page) |
| `link` | Optional human-facing page used in alerts when `url` is a data feed |
| `extractor` | `rooter_rsc`, `html_text`, `jsonld_offers`, `gyftr_api`, `woohoo_api` or `wc_store_api` |
| `fallback` | Optional `{url, extractor}` source read **only** when the primary page fails (e2z reads the public Store API this way) |
| `availability_selector` | CSS selector for the stock text of *that* variant |
| `price_selector` | CSS selector for the price |
| `discount_selector` / `cashback_selector` | Optional offer text selectors |
| `in_stock_patterns` / `out_of_stock_patterns` | Phrases matched against the selected text |
| `in_stock_classes` / `out_of_stock_classes` | CSS classes read off the matched element instead of its text |
| `enabled` | `true` only after the URL and selectors are verified |

### Choosing an extractor

| Extractor | Use when | Example |
| --- | --- | --- |
| `rooter_rsc` | The store ships a structured payload inside its HTML | Rooter |
| `html_text` | Stock and price are in the server-rendered markup | generic fallback |
| `jsonld_offers` | The store publishes schema.org JSON-LD offers | StanShop, e2z Store (page primary) |
| `gyftr_api` | The store serves stock from its own public JSON feed | GYFTR |
| `woohoo_api` | The page lists what's offered and the store's own public ledger says what's sold out | Woohoo |
| `wc_store_api` | The public Store API answers (catalogue list *or* single-product object); *present* with matching slug+price is a reading, *absent* is `UNKNOWN` (never a stockout) | e2z Store (fallback source) |

`in_stock_classes` / `out_of_stock_classes` exist because some stores put the
real signal in the element's class (`class="stock in-stock"`) while the visible
text varies per product ("Delivery By: 09/11/2026 - 17/11/2026"). Text
patterns alone would read that as `UNKNOWN` and silently miss a restock. When
classes are configured they take priority; the text patterns remain as a
fallback.

Safety rules that are enforced by the code, not by convention:

- An observation that cannot be read is recorded as `UNKNOWN` and **never**
  counts as out of stock, and never triggers an alert by itself.
- The first successful observation is a **baseline**: it records state and
  raises nothing, so the first run cannot burst false alerts.
- `RESTOCK` fires only when the previous *known* state was `OUT_OF_STOCK`.
  A baseline discovery (`UNKNOWN → IN_STOCK`) is not reported as a restock.
- Duplicate alerts are suppressed while the state keeps the same.
- A **price drop only alerts while the item is in stock.** An out-of-stock
  seller still advertises a price (Rooter's always-OOS seller quotes ~1.5%
  under the live one), so a stock-out must not be reported as a deal; the
  price is still tracked and rides along in the next restock message.
- **One message per run, then per-website quiet windows.** Every website
  that alerts in a cycle contributes one labelled section to a **single**
  Telegram message: several denominations of one retailer collapse into one
  header and one compact line per denomination, and several retailers
  flipping together still produce one notification, not two. Each website
  in that message is then muted for `ALERT_QUIET_MINUTES` (default 15;
  `0` disables), independently — a muted website's alerts are held back
  while the others still notify. State keeps tracking silently through the
  window, so the next in-stock event *after* it expires notifies again — a
  site whose stock flaps every few minutes cannot message every cycle. The
  windows only open after the message was actually delivered; a failed
  Telegram send opens none, so the next cycle starts unmuted instead of
  swallowing the notification.

---

## Retailer coverage (verified 2026-11)

| Retailer | Status | Notes |
| --- | --- | --- |
| **Rooter** (`shop.rooter.gg`) | ✅ **Enabled, verified** | Server-rendered Next.js page; `productData.baseVariations` carries all five variants with per-variant `outOfStock`, `sellPrice`, `proSellPrice` and cashback. `robots.txt` allows crawling. 5 entries enabled. |
| **e2z Store** (`e2zstore.com`) | ✅ **Enabled, verified** | WooCommerce. `robots.txt` says `Allow: /`. Availability comes from the page's schema.org JSON-LD (`InStock`/`OutOfStock`, walked through the WordPress SEO `@graph`), verified against live pages on 2026-11-09. **2026-11-11 update:** five of the six product pages answer HTTP 403 with `cf-mitigated: challenge` (Cloudflare managed challenge) from every network tried — a per-URL rule, not an IP block (the Rs.7000 page still answers 200). **No bypass is attempted.** Instead each entry carries a `fallback`, read **only when the primary page fetch or parse fails**: the store's public Store API **single-product route** (`/wp-json/wc/store/v1/products/<slug>`), which robots permits, answers plain GETs with unchallenged 200 JSON, and — unlike the `?slug=` catalogue query that lists only in-stock products — returns products the store hides, carrying explicit stock fields. Verified 2026-11-13: all six wallet products answered `is_in_stock: false` with exact prices; an in-stock listed control agreed with the catalogue; a hidden out-of-stock control agreed with its page's `schema.org/OutOfStock`; the readable Rs.7000 page agreed with the route; a nonexistent slug answers 404 (recorded as a failed observation, status preserved). The extractor keeps the safety line for either payload shape: *present with matching slug and price* is a reading, *absent* is `UNKNOWN` — **absence is never `OUT_OF_STOCK`**. 6 entries enabled (Rs.1000–Rs.7000); hidden-but-real stock is witnessed as `OUT_OF_STOCK` (a state update, not an alert), which restores restock alerting for entries last seen in stock, and the primary JSON-LD read resumes unchanged if the pages stop being challenged. |
| **StanShop** (`www.stanshop.co`) | ✅ **Enabled, verified** | Next.js App Router, no WooCommerce markup. Publishes per-denomination schema.org JSON-LD offers with a fixed availability vocabulary. `robots.txt` says `Allow: /`. 4 entries enabled (Rs.1000–Rs.4000); StanShop publishes no Rs.5000 card, so no entry exists for it. Note `store.getstan.app` returns HTTP 402 `DEPLOYMENT_DISABLED` and is dead. |
| **Amazon India** | ❌ Disabled | Product/search pages return HTTP **503** to non-browser clients (bot protection). Needs the official **Creators API** (PA-API 5 is deprecated) plus Associates credentials. Do not attempt to bypass the blocking. |
| **Games The Shop** | ❌ Disabled | Product data is fetched client-side from `/api/`, which `robots.txt` explicitly `Disallow`s. Re-verified 2026-11-12: the sitemap now lists 20 `/product/<uuid>` URLs, but all of them return the same data-less ~45 KB shell and the App Router RSC flight carries router metadata only — the server-rendered source still does not exist. Respect robots; needs an official feed/API. |
| **Paytm** | ❌ Disabled | Search returns a generic marketing page; no server-rendered listings. |
| **GYFTR** (`www.gyftr.com`) | ✅ **Enabled, verified** | The PlayStation brand page is live (brand id 753, published), but its HTML is an empty Next.js shell: denominations, prices and a per-product `stock_left` count come from the site's own unauthenticated JSON feed (`api.gyftr.com/gyftrapi/api/v1/brand/detail/sony-playstation`), which answers a plain GET with the `Origin`/`Referer` its own JavaScript sends. Neither host's `robots.txt` restricts it; no cookie, credential or challenge is involved. The feed listed zero products when first checked (2026-11-11) and listed four again on **2026-11-22**: Rs.1000 (`stock_left` 0 → `OUT_OF_STOCK`), Rs.2000 (7), Rs.3000 (5), Rs.5000 (3) — each read back from the live feed before enabling, so **4 entries are enabled** and their first run seeds baselines silently. GYFTR publishes no Rs.4000 PlayStation card: that entry stays **disabled** as an enable-candidate — it shares the enabled entries' feed URL (no extra request) and the runner annotates the run the moment it reads a real status there. |
| **Woohoo** (`www.woohoo.in`) | ✅ **Enabled, verified** | The product page is server-rendered and embeds `window.__INITIAL_STATE` with the offered slabs (`price.denominations` = Rs.1000–5000 for `sku B2CEGVGBPS001`, `upc.id` 7864) — but no stock field at all; the default slab display and the quantity limit are configuration, not stock. Stock comes from the site's own unauthenticated ledger `GET /proxy/locale/en-in/product/inventories?searchCriteria…entityId=<upc>`, whose direction is proven by the shipped bundle: returned rows land in `outOfStockDenominations` and cart items listed there are blocked ("Item is out of stock"), the selector switches away from a listed slab, and normally-purchasable control brands return an empty list. `robots.txt` disallows only `/en-in/`; no cookie, login or checkout is involved. Checked live 2026-11-12: **all five PlayStation slabs currently read OUT_OF_STOCK** (ledger rows dated 2026-11-05…09). 5 entries enabled (Rs.1000–Rs.5000) after a dry-run confirmed real statuses; their first observation seeded baselines, so the first stock transition will alert. |
| **Hubble** (`api.myhubble.money`) | ✅ **Enabled, verified** | Hubble (Gullak Technologies Pvt Ltd) sells digital PSN codes in a JavaScript storefront; the brand record comes from the same unauthenticated JSON API every visitor's browser calls (`/v1/store/products/voucher-product/<id>`) — a plain GET with no cookie, login, token or challenge returns the sellability `status`, the orderable amount range (min Rs.1000, max Rs.5000, step 1, presets Rs.1000/2000) and `rewardDetails` percentages. `www` robots.txt publishes `Allow: /`; the API host publishes no rules. **No stock counter exists**: the shipped app contains no sold-out vocabulary anywhere in its 262 bundles and its structured data hardcodes `schema.org/InStock` — Hubble fulfils digital codes on demand. So the reading rules are: `ACTIVE` + denomination inside the range → `IN_STOCK` at face value; any other explicit brand status → `OUT_OF_STOCK` (a real RESTOCK cycle across a status flip); a promo percentage → the `DISCOUNT` alert; a denomination outside the range → `UNKNOWN`, never a fake stockout. Rs.3000/4000/5000 are custom amounts inside the range rather than quick-pick presets. 5 entries enabled after live verification on 2026-12-14; first run baselines silently. |

**29 entries are enabled across 6 retailers** (Rooter 5, e2z 6, StanShop 4,
Woohoo 5, GYFTR 4, Hubble 5), all PlayStation only. 45 entries are configured
in total; the other 16 stay disabled (GYFTR's unlisted Rs.4000 card,
Games The Shop 5, Amazon 5, Paytm 5) until each data path can be read
reliably from the runner. No third-party provider has been signed up for or
paid for.

### Why Cloudflare bypass tools are not used

`cloudscraper` and similar libraries exist specifically to defeat Cloudflare's
anti-bot challenge. That is anti-bot evasion, which this project does not do —
and in the one case where it was relevant (e2z) a bypass is never needed:
the challenged pages have a permitted second source (the store's own public
catalogue endpoint, allowed by `robots.txt`), and when neither source can be
read the fetch fails and the last-known status is preserved. The tooling is
also stale (`cloudscraper` last released 2023-04) and only targets legacy
challenge pages, not modern managed challenges.

Where a retailer is actually blocked, the blocker is rarely a Cloudflare JS
challenge anyway: Amazon returns **503**, and Games The Shop's `/api/` is a
**robots policy**. A bypass library would solve neither legitimately.

### What still needs attention

These are the entries that must stay disabled until someone verifies a real
URL and selectors (open the page, DevTools → right-click → *Copy selector*,
test against the live page):

1. **Amazon India** — blocked (503). Only an official Creators API adapter
   can enable this.
2. **Games The Shop** — needs an official data source; its `/api/` path is
   disallowed by robots.txt. Re-checked 2026-11-12: the sitemap now lists
   20 product UUIDs (helpful on its own), but every product page is the
   same data-less ~45 KB shell — no price, no stock text, no JSON-LD — and
   the product RSC flight is 227 bytes of router metadata. The server-
   rendered source still does not exist.
3. **Paytm** — needs a server-rendered or official listing URL.
4. **GYFTR's Rs.4000 card** — the four denominations GYFTR actually lists
   (Rs.1000/2000/3000/5000) are enabled as of 2026-11-22, but the brand
   publishes no Rs.4000 PlayStation card, so that entry stays disabled
   (an always-`UNKNOWN` entry would be a broken signal, not a stock one).
   It keeps its feed URL as an enable-candidate: the runner annotates each
   run with
   `gyftr-psn-4000: disabled entry now reads IN_STOCK -- verify ...`
   the moment the feed lists a Rs.4000 product — run
   `python github_runner.py --dry-run`, confirm a real status (not
   `UNKNOWN`), and set `enabled: true` then.
5. For any page that lists several denominations at once, the selector must
   be scoped to the exact denomination — otherwise "out of stock" for one
   variant can be read as stock for another.

No working product URLs or selectors were invented. The 29 enabled entries
(Rooter, e2z Store, StanShop, Woohoo, GYFTR, Hubble) were each checked against
the live page before `enabled: true` was set. GYFTR's four enabled entries
were read back from its live feed entry by entry on 2026-11-22 — three
in stock, the Rs.1000 card sold out, all as real statuses rather than
`UNKNOWN` — before the flag was flipped; its Rs.4000 entry stays disabled
because GYFTR publishes no such card. e2z's fallback (the Store API
single-product route) was checked live on 2026-11-13 — unchallenged 200
JSON for all six wallet products with explicit stock fields, agreeing with
the pages' JSON-LD and the catalogue on every control — and is only read
when the primary page fails. Woohoo's page and ledger were both checked live on
2026-11-12 and agree with the shop's own cart logic; it was enabled only
after the dry-run confirmed all five entries read a real status.

---

## Terms, robots and rate limits

- One request per enabled product per cycle, with a configurable
  `REQUEST_DELAY_SECONDS` (default 2s) between requests — about 48 cycles/day.
  While e2z's pages are challenged, a failed page read is followed by one
  request to its configured fallback (the public Store API); the primary URL
  is never asked twice in a cycle. Transient faults (timeouts, connection
  resets, HTTP 5xx) get at most one extra attempt with a small backoff;
  HTTP 403/429 and other 4xx answers are final and are never retried. The
  per-cycle probe of disabled entries that still have a URL now costs no
  extra request: its only candidate (GYFTR's Rs.4000 entry) shares the feed
  URL the four enabled GYFTR entries already fetched this cycle. Woohoo costs
  **two** requests
  per cycle — the product page and the inventory ledger — both shared by
  all five of its entries.
- No CAPTCHA solving, no authentication bypass, no anti-bot evasion. If a
  retailer blocks the bot or returns 429/403, the correct response is to slow
  down or disable that entry, not to work around it.
- Unknown/blocked results are recorded as `UNKNOWN` and reported as such.

---

## Tests

```powershell
pip install -r requirements-dev.txt
python -m pytest
```

Covers state persistence, stock transitions (including
`OUT → UNKNOWN → IN`), price drops, duplicate suppression, the seven extractors
(`rooter_rsc`, `html_text`, `jsonld_offers`, `gyftr_api`, `woohoo_api`,
`wc_store_api`, `hubble_api`),
class-based availability, the e2z Store API fallback (read only after the
primary page fails; both payload shapes; absent → `UNKNOWN` never
`OUT_OF_STOCK`; a cached primary
failure is replayed instead of re-asking the endpoint), bounded fetch
retries (403/429 never retried; 5xx/connection faults get exactly one
extra attempt), safety rules (unknown never counts as
in/out of stock), the enable-candidate re-check (disabled entries with a URL
warn the run once they read a real status), the alert dispatch (one
message per run across all retailers, each with its own section, mute
persisted across runs,
mute across cycles, expiry,
per-website isolation, failed-send retry, dry-run behaviour,
`ALERT_QUIET_MINUTES` parsing), Woohoo's ledger failure modes
(missing stock field, partial reply, fetch failure, unoffered slab,
per-cycle request sharing), the repository config pins (45 configured / 29
enabled, exact enabled set, GYFTR's unlisted Rs.4000 staying disabled, its
enabled entries sharing one feed URL), report scheduling, money parsing and
token scrubbing.

---

## Troubleshooting

- **No alerts** — confirm both secrets (`TELEGRAM_BOT_TOKEN`,
  `TELEGRAM_CHAT_ID`) exist, and that `TELEGRAM_CHAT_ID` matches your private
  chat id (see setup step 1.3).
- **`UNKNOWN` status** — the page did not contain a recognized phrase or the
  selector changed. This is safer than a false positive; inspect the selector.
- **Exit code 2** — every enabled product failed: the retailer is likely
  blocking the runner or the page changed.
- **State push warnings** — the run still completed; the next run recomputes
  state from the repository.
- **Missed/delayed runs** — expected GitHub behaviour for scheduled
  workflows; see the schedule section above.

## Before going live with more retailers

Test each new entry manually against the live page, confirm at least one
known in-stock and one known out-of-stock state, then set `enabled: true`.
This is an alert tool only — it never logs in, adds to cart, or purchases.
