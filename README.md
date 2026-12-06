# bellhaven-sync

Keeps facility ownership in the CRM in line with the Bellhaven Senior Living website.

The pipeline reads the website and the CRM, works out what is wrong, and stores
proposals. A reviewer approves or rejects each one in a small local app. Only an
approved proposal is written to the CRM.

**The machine proposes. A rule guards. A person decides. A record proves.**

## Run it

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12.

```bash
cp .env.example .env          # then put your CRM token in .env
uv sync
uv run python -m sync.pipeline   # read website + CRM, store proposals (writes nothing to the CRM)
uv run python -m sync.app        # review at http://127.0.0.1:5050
uv run pytest                    # 48 tests
```

## How it works

| Step | File | What it does |
|---|---|---|
| 1. Scrape | `sync/scrape.py` | Follows every internal link from the home page and reads each community page. A page with a missing field stops the run. |
| 2. Guard | `sync/scrape.py` | Stops the run if the site returns under 80% of the locations seen on the last good run. |
| 3. Match | `sync/match.py` | Links each location to CRM accounts and builds proposals with their evidence. Pure function, no I/O. |
| 4. Remember | `sync/store.py` | Stores proposals under a fingerprint of what they would do. Holds decisions and the ledger. |
| 5. Review | `sync/app.py` | Shows each proposal with website and CRM fields side by side. The reviewer ticks the lines to apply, then approves or rejects. |
| 6. Write | `sync/apply.py` | Re-reads the live account, re-checks the proposal and the billing rule, writes, reads back, records. |

### Matching

A facility is identified by its building. Names and owners change; the address
does not. Accounts are matched on the cleaned street plus zip, or street plus
city and state so a mistyped zip still matches. If no account is at the address,
the same name in the same town is accepted (this covers a PO box on file). A
name alone never matches: "Amberly Manor" in Colorado is not Bellhaven's Amberly
Manor in Hudson, Ohio.

Phone, contacts and exact name are collected as supporting evidence and shown to
the reviewer. They do not decide a match.

Outcomes:

- **Confident match**: nothing proposed.
- **Match, needs a fix**: any scraped field that differs is proposed: parent, name, city, state, zip, care type, street, phone. Street and phone are compared after clean-up; a name must equal the website's exactly.
- **No CRM account**: propose a new account under Bellhaven. Lookalikes that were rejected are shown.
- **Several accounts at one address**: one is kept (already under Bellhaven, then billing history, then phone, name, contacts); the others are closed out.
- **Under Bellhaven but not on the website**: if another owner has an account at the same address, the facility was sold and the old account is closed out against it. Otherwise status `Needs Review` with a note; the parent is not changed, because the new owner is not known.

### The billing rule (CHOW)

`sync/sop.py` holds it as one function. An account with revenue history **and**
outstanding AR is never re-parented and never closed. It is left as it is, the
facility gets (or already has) an account under the correct parent, and
`chow_current_account` on the old account points to it.

The rule runs twice: when the proposal is built, and again on the live account
right before the write. If AR appeared or was paid in between, the write is
blocked and the next run proposes the right path.

### Every difference is shown; the reviewer picks

The lines of a field update are independent, so each has a tick box. Only ticked
lines are written. A line left unticked is stored as declined: account, field,
the value it had and the value proposed. The matcher leaves that line out for as
long as those facts are the same. A new website value is a new fact and comes back.

Some lines start unticked, with the reason shown:

- a PO box in the CRM street (it is a billing address)
- any edit to an account with revenue history and outstanding AR that is not moving parent

Changes that only make sense together (a duplicate, a change of ownership, a new
account) are approved or rejected as a whole.

When a phone is replaced, the old number is added to the account's note.

### Safe re-runs

- A proposal's fingerprint is a hash of its action, target and changes. The same facts give the same fingerprint every day, so a decided proposal is found, not re-created.
- Accounts already closed out (`duplicate_of_account` or `chow_current_account` set) are skipped by the matcher, and an account already in `Needs Review` is not flagged again.
- A pending proposal that the facts no longer support is withdrawn.
- New facts give a new fingerprint, so they do come back for review.

### The ledger

One append-only chain holds these entries:

- **Decision**: who decided, on which proposal, what was proposed, which lines they ticked, which they left as they are, and their note. It is written before anything is sent to the CRM.
- **Write**: what was sent to the CRM and the account before and after, with the name of the reviewer whose approval caused it.

Each entry stores a hash of the previous entry, so the order and the content of
decisions and writes can be checked together. `uv run python -m sync.store`
checks the chain and reports the first entry that was altered.

The Ledger page shows each decision together with the writes it caused. They stay
separate entries in the record, because a decision can lead to no write (a
rejection) or to two (a new account, then the pointer to it).

The reviewer's name is entered in the app (or set as `REVIEWER` in `.env`). No
decision is recorded without a name. This local build has no login, so the name
is declared, not proven. A deployment would take it from single sign-on.

## For a reviewer's own agent (MCP)

`sync/mcp_server.py` is a small MCP server. A reviewer can connect the agent they
already use, such as Claude Code, and ask it about the work: what is waiting, what
a proposal would change and why, what has been decided, whether the ledger is intact.

```bash
uv run python -m sync.mcp_server     # stdio; mcp.example.json shows the client entry
```

| Tool | What it returns |
|---|---|
| `list_proposals` | Proposals that wait for a decision, with counts by type |
| `get_proposal` | One proposal: the changes, the reasons, website and CRM facts, the billing rule |
| `list_decisions` | What was decided, by whom, and their note |
| `ledger_status` | Whether the chain is intact, and how many decisions and writes it holds |

It is read-only in three ways: there is no tool that approves, rejects or edits;
the database is opened read-only, so SQLite refuses a write; and the module never
calls the CRM. A person decides each proposal in the review app.

## Schedule

`schedule/crontab` runs the pipeline daily at 06:00. The pipeline and the review
app share one SQLite file, so they run on the same host. A failed run exits with
code 1 and cron mails the reason. For a hosted setup, the store would move to
Postgres and the same command would run from a scheduler such as GitHub Actions.

## Choices worth knowing

- **Website name wins.** Any name that is not exactly the website name is proposed, and marked "spelling only" when that is all it is, so the reviewer can treat those quickly.
- **Street spelling is left alone.** "Rd" and "Road" are the same address; rewriting them is churn.
- **A PO box is shown but not applied by default.** It is a billing address. The match rests on name, town, phone and contact.
- **The website is the source for public facts**, phone included.
- **Ties are broken by account id** when nothing else separates accounts at one address, so the choice is repeatable. The evidence says so.
- **Contacts are not changed.** They are used as evidence only. When an account with contacts is closed, the reviewer is told that they stay on it.
- **The review app is for one machine.** It has no login and binds to 127.0.0.1 only. It answers only under its own local address, takes a form post only from its own pages, and keeps the CRM's access token out of the page source.
- **No LLM calls in the pipeline.** Every rule is plain code that can be read, tested and changed. The MCP server makes none either; it only answers an agent that a reviewer chose to connect.
