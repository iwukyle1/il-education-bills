# Illinois Education Bill Tracker

State and federal bills that affect Illinois educators, PSRPs and school support staff, higher-ed faculty and staff, retirees, and students and families. That covers pensions and union rights, school funding, Medicaid, SNAP and school meals, vouchers, special education, AI and more.

For each bill the site shows:

- a short summary, topic tags, and which sectors it covers: Pre-K–12, community colleges, universities & higher ed, Illinois public employees (any combination)
- a progress bar: Introduced → Passed House → Passed Senate → Sent to governor/president → Signed into law (or Vetoed / Died)
- the introduced date, latest action and sponsors
- every recorded committee and floor vote, with how each member voted (your own legislators are highlighted)
- the IFT and AFT positions, with the reason and a source link
- for active Illinois bills, a "File a witness slip" guide with a link to the bill on ilga.gov and ready-to-copy answers

It also has:

- **My legislators.** Enter a home address, use your phone's location, or pick a school district. The site shows your state representative, state senator, U.S. representative and both U.S. senators, with tap-to-call phone numbers, email, office addresses and contact forms. It also shows how each one voted on tracked bills and how often they voted with the IFT/AFT position.
- **New laws & updates.** Bills that became law (with the Public Act or Public Law number), recent status changes, and an RSS/Atom feed (`feed.xml`). Each night, every bill that became law also gets a GitHub issue, so anyone who "Watches" the repository gets an email.

## Where the data comes from

| What | Source | Updated |
|---|---|---|
| Illinois bills: summaries, status, sponsors, actions, votes, Public Act numbers | Open States API (from ilga.gov) | nightly |
| Federal bills: CRS summaries, status, sponsors, cosponsors, actions, Public Law numbers | Congress.gov API | nightly |
| Federal roll calls (every member) | House Clerk and Senate roll-call XML | nightly |
| IFT positions on Illinois bills | IFT witness slips, read nightly by the legislator map | live |
| Illinois roll calls for current members (floor and committee), legislator rosters and contacts, district maps, school districts | the [legislator map](https://github.com/iwukyle1/il-school-legislators) | live |
| AFT positions on federal bills | `data/aft_positions.json` in the legislator map | live |
| Hand-written summaries and positions | `data/curated.json` in this repository | when edited |

The site reads the legislator map's published data directly, so the two sites always agree. Nothing is copied.

Addresses typed into "My legislators" go only to the U.S. Census Bureau geocoder. If that fails, they go to OpenStreetMap's geocoder. Only the district numbers are saved, in the visitor's own browser.

## One-time setup

1. **Create a repository** named `il-education-bills` (any name works) and upload everything in this folder, keeping the folders: `index.html`, `feed.xml`, `README.md`, `data/`, `scripts/`, `.github/workflows/`.
2. **Add two secrets:** Settings → Secrets and variables → Actions → New repository secret.
   - `OPENSTATES_API_KEY`: the same key the legislator map uses.
   - `CONGRESS_API_KEY`: a free key from https://api.congress.gov/sign-up/ (arrives by email in a minute).
3. **Turn on GitHub Pages:** Settings → Pages → Source: *Deploy from a branch* → `main`, folder `/ (root)`.
4. **Run it once:** Actions tab → *Update bills* → Run workflow. The first run takes the longest (up to a couple of hours) because it reads every relevant bill in the current General Assembly and Congress. After that it runs every night at about 3:17 a.m. Chicago time.

The site works before step 4 with the 110 starter bills already in `data/bills.json`, including the 104th GA bills that IFT filed witness slips on.

## Editing positions and summaries

Open `data/curated.json` on GitHub and click the pencil. Each bill is one block:

```json
{
  "id": "IL-104-HB4688",
  "summary": "Plain-language summary (optional; replaces the official one)",
  "ift": {"position": "Supports", "basis": "official", "why": "One-line reason", "source": "https://link", "source_label": "Where the link goes"},
  "aft": {"position": "Opposes", "basis": "official", "why": "...", "source": "...", "source_label": "..."}
}
```

- `id` is `IL-<General Assembly>-<HB|SB><number>` (e.g. `IL-105-SB12`) or `US-<Congress>-<HR|S|HRES|SRES|HJRES|SJRES><number>` (e.g. `US-120-HR25`).
- `position`: `Supports`, `Opposes` or `Monitoring`.
- `basis`: `official` (the union said so about this bill), `aligned` (it matches a stated union priority; shown as "policy"), or `affiliate` (a local or affiliate took the position).
- A bill listed here is always tracked, even if the keyword search would miss it.
- IFT witness slips appear on their own; you don't need to enter them. A reason added to the legislator map's `data/state_reasons.json` appears here too.
- Changes show after the next nightly run, or run the workflow by hand.

## When sessions change

The 104th General Assembly ends when the 105th is sworn in on January 13, 2027. The 119th Congress ends January 3, 2027. The nightly job switches to the new sessions on its own. Bills from a finished session that didn't become law are marked "Died when the session ended". They stay on the site and can be found with the Status filter.

## Limits worth knowing

- Congress does not publish member-by-member committee votes. Federal committee votes show the tally only, when the action text includes it.
- Open States' free tier allows a limited number of requests a day, shared with the legislator map. The job pauses and retries when it hits the limit. If runs start failing, raise `OS_SLEEP` or lower `OS_MAX_PAGES` in the workflow.
- Illinois short titles (e.g. "SCH CD-MINIMUM EMPLOYEE SALARY") come from ilga.gov. Add a `title` in `curated.json` to replace one.
- This is an independent project, not an official IFT or AFT publication. The footer says so.

## Files

- `index.html`: the whole site
- `data/bills.json`: the bill index (written nightly)
- `data/detail/<id>.json`: actions, sponsors and votes for each bill (written nightly)
- `data/curated.json`: hand-kept positions, summaries and extra bills (edit this)
- `data/changes.json`, `feed.xml`: status-change log and feed (written nightly)
- `scripts/update.py`: the nightly job (Python standard library only)
- `.github/workflows/update.yml`: the schedule, plus the "became law" notices
