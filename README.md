# AI Content Publisher — Human-in-the-Loop Workflow Automation

A LangGraph multi-agent workflow that researches a Data Science / AI topic, drafts a LinkedIn post from recorded sources, checks the draft against that evidence, and then **stops for a human reviewer**. Nothing is published unless an authorised person approves the exact text, and the publishing code enforces that itself, independent of what any agent says.

It runs in **dry-run mode by default**: the full workflow, review and payload preview work without ever contacting LinkedIn.

> **Upgrading from the old version:** the Docker Hub image `mirzaasadijaz/ai-linkedin-publisher` was built before the approval gate existed and **publishes automatically**. Do not run it. Build the image from this repository instead (see [Docker](#docker)).

---

## Business problem

Teams want to publish technical content regularly, but writing well-sourced posts takes time, and fully automatic AI posting is risky: models invent statistics, cite sources that don't exist, and can be steered by text on the pages they read. A single bad post is public and attributed to a real person.

This project automates the slow part (research, drafting, a first verification pass) and keeps a person accountable for the part that matters (deciding what goes out under their name).

## Implemented workflow

```mermaid
flowchart TD
    A[Researching<br/>topic agent + Tavily search] --> B[Draft generated<br/>creator agent, sources only]
    B --> C[Verification in progress<br/>structured fact-check + deterministic checks]
    C -->|passed| E[Pending human approval]
    C -->|failed, revisions left| R[Revision required]
    R --> B
    C -->|failed, limit reached| E2[Pending human approval<br/>flagged: unresolved issues]
    E2 --> E
    E -->|reviewer edits| E
    E -->|request revision| R
    E -->|reject| X[Rejected]
    E -->|approve exact draft hash| F[Approved]
    F -->|any edit| E
    F -->|publish --live<br/>gate checks pass| P[Publishing]
    F -.->|publish without --live| D[Dry run: payload preview only]
    P -->|201 Created| G[Published]
    P -->|definite error 4xx / 429| H[Failed]
    P -->|timeout / 5xx / dropped| H2[Failed + reconciliation required]
    H -->|retry: needs NEW approval| E
    H2 -->|human checks LinkedIn| G
    H2 -->|human: not posted| E

    subgraph Agents [LangGraph agents: cannot approve or publish]
        A
        B
        C
        R
    end
```

Workflow states are persisted in SQLite (`publisher.db`) and every transition is a compare-and-swap, so two processes cannot both publish the same run. States: `researching`, `draft_generated`, `verification_in_progress`, `revision_required`, `pending_human_approval`, `approved`, `rejected`, `publishing`, `published`, `failed`.

## Research and drafting agents

| Component | File | Role |
| --- | --- | --- |
| Topic agent | `nodes.py` (`find_topic`) | Picks a fresh topic from recent search results, avoiding topics already used. |
| Research | `nodes.py` (`research`) | Collects up to 4 sources with their original URLs and excerpts, stored with the run. |
| Creator | `nodes.py` (`draft`) | Writes a plain-text post using only facts in the recorded sources. |
| Checker | `nodes.py` (`fact_check`) | Returns a JSON verdict with per-claim status and supporting URL. It judges only against the recorded evidence. |
| Graph | `agent.py` | Research → draft → verify → bounded revise → human review. There is no publisher node. |

Web research is treated as **untrusted data**: URLs must be http(s), text is truncated and stripped of control characters, and it is passed to models inside `<untrusted_source>` delimiters with an instruction never to follow instructions found there.

## Verification process

`publisher/factcheck.py` combines the checker's structured output with deterministic checks:

* Claims are labelled **supported**, **unsupported** or **unverifiable**.
* A "supported" claim must cite a URL that is actually in the recorded research; otherwise it is flagged as a possible fabricated source.
* Numbers that look like statistics (percentages, decimals, multi-digit values) that do not appear in any source are flagged as possible invented statistics.
* Links in the draft that were not part of the research are flagged.
* Unparseable checker output counts as a failure (the old `APPROVED: True` text match is gone).

Failed verification sends the draft back to the creator with the issues, at most `MAX_REVISIONS` times (default 2). After that the run goes to **human review, flagged**. It is never auto-approved.

> LLM-based fact-checking does not guarantee accuracy. It is a first filter that makes problems visible to the reviewer, not a substitute for one.

## Human approval mechanism

Approval uses a **command-line reviewer workflow** (`cli.py`):

* The reviewer is the OS login running the command, checked against `APPROVER_IDS`. There is no flag to claim another identity, and agent-like ids (`agent`, `checker`, `system`, `llm`, …) are always refused.
* `show` prints the exact post text, sources, fact-check report, unresolved issues and the draft's SHA-256.
* `approve` requires `--confirm <hash prefix>`, which binds the approval to the version the reviewer actually saw. If the draft changed in between, approval is refused.
* Drafts with unresolved issues (failed or stale fact-check, revision limit reached) also need `--acknowledge-issues`.
* Approvals expire (`APPROVAL_TTL_SECONDS`, default 24h) and are single-use.
* Any edit, by anyone, revokes outstanding approvals and returns the run to pending approval.
* Reviewers can also `edit`, `reject` and `request-revision` (which sends notes to the creator for another bounded round).

The web dashboard (`main.py`) and Streamlit app (`app.py`) can only generate and preview drafts. They have **no approve or publish endpoints**.

## Publishing safeguards

All publishing goes through `publisher/publishing.py::publish_run`, the only caller of the LinkedIn client. It re-reads the run from the database and refuses unless:

1. the run is `approved` (failed, rejected, pending, incomplete and already-published runs are refused);
2. no ambiguous previous attempt is waiting for reconciliation;
3. the stored draft still matches its recorded hash;
4. there is an unrevoked, unused, unexpired approval for that exact hash from a reviewer who is still on the allowlist;
5. identical content has not already been published;
6. live mode is enabled in configuration **and** requested with `--live` **and** the process is not running under pytest. Otherwise the call is a dry run.

LinkedIn integration (`publisher/linkedin.py`):

* Official endpoints only: `GET /v2/userinfo` for credential validation and `POST /v2/ugcPosts` for sharing. The author URN comes from configuration (it was hard-coded before).
* The token is validated before each live publish, including a check that it belongs to the configured author.
* All requests have timeouts. Only the idempotent credential check is retried.
* Post creation is **never retried automatically**. A 4xx or 429 is recorded as a definite failure; the run must be re-approved before another attempt. A timeout, dropped connection or 5xx is **ambiguous**: the run is blocked until a human checks LinkedIn and runs `reconcile`.
* The run is marked "reconciliation required" *before* the request is sent, so a crash mid-request cannot lead to a silent double post.
* Every attempt (dry run or live) is recorded in `publication_attempts`, and every state change in `events`. See `python cli.py audit <run_id>`.
* Tokens are kept out of `repr`, error messages and logs (`publisher/redact.py`).

---

## Installation

```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

## Configuration

| Variable | Required | Purpose |
| --- | --- | --- |
| `GOOGLE_API_KEY` | For real generation | Gemini ([Google AI Studio](https://aistudio.google.com/)) |
| `TAVILY_API_KEY` | For real generation | Web research ([Tavily](https://tavily.com/)) |
| `APPROVER_IDS` | Yes | Comma-separated OS logins allowed to review |
| `PUBLISH_MODE` | No | `dry_run` (default) or `live` |
| `LINKEDIN_ACCESS_TOKEN` | Live only | OAuth token (see API requirements) |
| `LINKEDIN_AUTHOR_URN` | Live only | `urn:li:person:<id>` from `python get_id.py` |
| `APPROVAL_TTL_SECONDS` | No | Approval lifetime, default 86400 |
| `MAX_REVISIONS` | No | Automatic redrafts after failed verification, default 2 (max 5) |
| `PUBLISHER_DB_PATH` | No | SQLite file, default `publisher.db` |
| `API_TOKEN` | Dashboard off-localhost | Required header `X-API-Token` for the web API; without it the API only answers localhost |
| `GEMINI_MODEL` | No | Model name, default `gemini-3.1-flash-lite` |
| `DEMO_BACKEND` | No | `1` makes the web/Streamlit UIs use the offline demo backend |

## Dry-run demo (no API keys needed)

```bash
export APPROVER_IDS=$(whoami)
python cli.py generate --demo          # research -> draft -> verify, stops at review
python cli.py list
python cli.py show <run_id> --payload  # preview text, sources, fact-check, hash
python cli.py publish <run_id>         # refused: not approved
python cli.py approve <run_id> --confirm <first 12 chars of the hash>
python cli.py publish <run_id>         # DRY RUN: prints the payload, sends nothing
python cli.py audit <run_id>
```

Without `--demo`, `generate` uses Gemini and Tavily for real research and drafting; publishing stays dry-run.

Web dashboard: `python main.py` then open http://127.0.0.1:8080. Streamlit: `streamlit run app.py`.

### Demo screenshots

The dashboard after generating a draft with the offline demo backend. It shows the mode, the exact draft, its sources and any unresolved issues, and points the reviewer to the CLI. It has no approve or publish button.

![Dashboard in dry-run mode showing a draft pending human approval](docs/dashboard-dry-run.png)

A full terminal capture of the reviewer flow (generate, show, refused publish, refused approval with the wrong hash, approval, dry-run publish, refused `--live`, audit trail) is in [docs/demo-dry-run.txt](docs/demo-dry-run.txt). It was recorded inside the Docker image built from this repository.

## Going live (deliberately)

1. Set `PUBLISH_MODE=live`, `LINKEDIN_ACCESS_TOKEN` and `LINKEDIN_AUTHOR_URN`.
2. `python cli.py validate-credentials`
3. Review and approve as above, then `python cli.py publish <run_id> --live`.
4. If the result is ambiguous, check your profile and run `python cli.py reconcile <run_id> --published <post-urn>` or `--not-published`.

## Docker

```bash
# .env must set API_TOKEN (the dashboard is reachable outside the container)
docker compose up --build -d        # builds from this checkout, binds to 127.0.0.1:8080
docker compose exec ai-publisher python cli.py list
```

* The image runs as an unprivileged `publisher` user, defaults to `PUBLISH_MODE=dry_run`, and keeps the database in the `publisher-data` volume (`/app/data/publisher.db`).
* The container serves the dashboard only (generate and preview). Reviewing happens through `cli.py`. Inside the container the OS login is `publisher`, so to review there you would add `publisher` to `APPROVER_IDS`. That means anyone who can run `docker compose exec` on the host can approve, so prefer running `cli.py` on the host against the same database, or limit who has Docker access.
* Do not use the old Docker Hub image `mirzaasadijaz/ai-linkedin-publisher`; it predates the approval gate. If you republish an image, build and push it from this repository.

## Testing

```bash
python -m pytest -q
```

45 tests cover drafting, failed fact-checks, revision limits, escalation to human review, missing, rejected, expired and unauthorised approvals, edits after approval, database tampering, duplicate publishing, API rejections, rate limits, ambiguous failures and reconciliation, invalid credentials, dry-run behaviour, a mocked approved publish, the CLI flow and the web API. Tests use a fake HTTP session, block all socket connections, and force dry-run mode, so they cannot post to LinkedIn.

## API requirements

Create an app at the [LinkedIn Developer Portal](https://www.linkedin.com/developers/) and add:

* **Share on LinkedIn**: scope `w_member_social` (create posts via `/v2/ugcPosts`)
* **Sign In with LinkedIn using OpenID Connect**: scopes `openid profile` (`/v2/userinfo`, used to read your member id and validate the token)

Member access tokens expire (typically after about 60 days). A 401 means you need a new token. This project uses only these documented APIs; it does not scrape LinkedIn or automate the website.

## Project structure

```
agent.py              LangGraph workflow (ends at human review)
nodes.py              Gemini/Tavily backend, offline demo backend, untrusted-input handling
state.py              Graph state (the database is the source of truth)
cli.py                Reviewer CLI: show, edit, approve, reject, revise, publish, reconcile, audit
main.py / index.html  FastAPI dashboard: generate + preview only
app.py                Streamlit dashboard: generate + preview only
get_id.py             Print your LinkedIn member URN
publisher/
  config.py           Settings, dry-run default, live-mode guards
  models.py           Workflow states and allowed transitions
  store.py            SQLite runs, approvals, attempts, audit events
  approval.py         Human review actions and approval validation
  factcheck.py        Structured fact-check parsing + deterministic checks
  linkedin.py         LinkedIn client and dry-run client
  publishing.py       The publishing gate, reconciliation, retry
  redact.py           Log redaction
tests/                Pytest suite (no network)
docs/                 Demo screenshot and terminal capture
```

## Limitations

* Automated fact-checking is heuristic. It can miss errors and can flag correct statements; the reviewer remains responsible.
* The checks only compare the draft against the research that was collected. They cannot tell whether a source itself is accurate.
* CLI identity relies on the OS account. Anyone who can run commands as an allowlisted user on the machine can approve. There is no multi-user web approval.
* Duplicate protection matches exact text. A slightly reworded copy of an earlier post is not detected.
* `/v2/ugcPosts` is the endpoint documented for the Share on LinkedIn product. LinkedIn also offers the versioned Posts API for apps with Community Management access; migrating is future work.
* LinkedIn gives no idempotency key for post creation, so after an ambiguous response a human has to check the profile.
* SQLite fits a single host; it is not designed for multiple servers writing at once.
* Topic history from older versions (`used_topics.db`) is not migrated.

## Author

Asad ([@mirzaasadijaz](https://github.com/mirzaasadijaz))
