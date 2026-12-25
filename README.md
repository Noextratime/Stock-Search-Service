# NoExtraTime

**NoExtraTime** ([https://noextratime.kr](https://noextratime.kr)) is a KR/US financial statement analysis service. The live finance app is at [https://noextratime.kr/finance](https://noextratime.kr/finance).

It is built on official disclosures (**DART OpenAPI** and **SEC EDGAR**) and powered by Python, FastAPI, PostgreSQL 17, and AI agents (Grok Bot / Grok Build).

- **Live service:** [https://noextratime.kr/finance](https://noextratime.kr/finance) — `2,040+` cached stocks (KR `1,197` · US `843`)
- **Public snapshot:** This MIT-licensed repository is the August 2026 public snapshot (`Stock-Search-Service`). The actively updated production codebase is private.
- **Build-in-public updates:** [https://x.com/No_Extra_Time](https://x.com/No_Extra_Time)
- **Roadmap:** Expanding toward an X-integrated fintech platform.

The original FinLens documentation for this snapshot follows.

---

# FinLens

A small self-hosted web service that pulls Korean (KOSPI/KOSDAQ) and US
listed-company financial statements straight from official disclosure APIs —
[DART OpenAPI](https://opendart.fss.or.kr/) (Korea's Financial Supervisory
Service) and [SEC EDGAR](https://www.sec.gov/edgar/sec-api-documentation)
(XBRL company facts) — and renders them as charts, tables, and a downloadable
Excel workbook.

Both data sources are free and official. SEC EDGAR needs no API key at all
(just a contact email in the User-Agent header, which SEC requires — see
below). DART needs a free API key from opendart.fss.or.kr.

This is a point-in-time snapshot of a small working deployment, published
as-is. See [Scope and limitations](#scope-and-limitations) before you rely on
it for anything.

## Core design principle: never fabricate a number

If a value isn't present in the source disclosure, it renders as a blank
(`—`), not an estimate, not an interpolation, not a "looks about right"
guess. This rule is applied consistently in three places that would each be
tempting to cheat in a different way:

- **Caching** — a stale or partial cache entry is served as partial, with the
  missing fields still blank; it is never backfilled with a guess to make the
  page look complete.
- **Calculation** — derived metrics (valuation ratios, the investment
  scorecard, Rule of 40) are computed only when every input they depend on is
  actually present; if an input is missing, the derived metric is blank too,
  not computed from a substitute.
- **The LLM fallback path** (see Architecture) — the one place an LLM touches
  financial figures at all, it is explicitly instructed not to invent values
  and to leave anything it isn't sure of blank, and a downstream check
  rejects results that look like they were never actually filled in.

## Architecture

```
                    ┌─────────┐
   browser  ──────▶│  Caddy  │  TLS termination, security headers,
                    └────┬────┘  reverse proxy
                         │ 127.0.0.1
                         ▼
                  ┌──────────────┐
                  │   FastAPI    │  uvicorn, systemd-sandboxed,
                  │  (webapp/)   │  512MB memory cap, read-only $HOME
                  └──────┬───────┘
                         │ enqueues a job, then polls for the result
                         ▼
                  ┌──────────────┐        ┌────────────┐
                  │  PostgreSQL  │◀─────▶│   worker   │  separate process,
                  │  (job queue  │  polls │ (worker/)  │  fetches DART/EDGAR,
                  │  + cache)    │  queue │            │  writes cache + xlsx
                  └──────────────┘        └────────────┘
```

Fetching a company's financials is too slow and memory-heavy to do inline in
a web request — an earlier version tried that, and a burst of concurrent
requests pushed the web process past its systemd `MemoryMax=512M` cap and hung
the whole service. So the request path only ever does two cheap things:
enqueue a job row in `finance_jobs`, and poll for a result. All the actual
work — calling DART/EDGAR, computing derived metrics, writing the xlsx — runs
in a separate worker process with its own (larger) memory budget, so a slow
or memory-hungry fetch can never take the web server down with it.

For the rare non-US, non-Korea-listed company that isn't in EDGAR, the worker
falls back to an LLM-assisted research skill (with explicit "don't fabricate,
leave blanks" instructions and a downstream sanity check) instead of DART/EDGAR
structured data. This fallback is opt-in per request (users must explicitly
consent, since it costs tokens and takes minutes) and is the one part of the
worker that this repository doesn't fully self-contain — see
[Scope and limitations](#scope-and-limitations).

## Features

- 5-year annual and 12-quarter statements (income statement, balance sheet)
- Cash flow breakdown: operating / investing / financing / FX effect
- Dividends, treasury stock, shares outstanding
- Valuation: PER, PBR, PSR, FCF Yield
- A 5-axis investment scorecard (0–2 points each, 10 total)
- Rule of 40 (revenue growth % + FCF margin %), suppressed for business types
  (banks, insurers, holding companies) where it isn't a meaningful signal
- Excel (.xlsx) export of the full analysis

## Setup

### Prerequisites (Ubuntu/Debian)

```bash
sudo apt install postgresql-17 caddy python3-venv python3-boto3 git
```

(`python3-boto3` is only needed for the SES mail-sending path — see the
env var table below.)

### Get the code and install Python dependencies

```bash
git clone <this-repo> /opt/webui/app
cd /opt/webui/app
python3 -m venv /opt/webui/venv
/opt/webui/venv/bin/pip install -r requirements.txt
```

### Database

PostgreSQL authenticates the app via **peer authentication** — there is no DB
password. The OS user running the process (e.g. `ubuntu`) maps directly to a
same-named Postgres role, which must own a `webui` database:

```bash
sudo -u postgres createuser ubuntu
sudo -u postgres createdb -O ubuntu webui
psql -U ubuntu -d webui -f schema/001_init.sql
```

If you'd rather use password authentication, you'll need to change the DSN in
`webapp/db.py` and `worker/finance_worker.py` (`DSN = "dbname=webui
user=ubuntu"`) accordingly.

### Environment variables

Copy `deploy/env/app.env.example` to your own env file and fill it in (see
the table below for what each variable does). Source it into the systemd
units via `EnvironmentFile=`, or export the variables directly in your shell
for local development.

| Variable | Required? | Default if unset | What it does |
|---|---|---|---|
| `APP_BASE_URL` | No | `http://localhost:8000` | Public base URL of your deployment. Used to build the Google OAuth redirect URI, the `security.txt` contact link, and password-reset email links. Set this to your real domain before deploying publicly. |
| `SEC_USER_AGENT` | **Yes, for real use** | `FinLens contact@example.com` | User-Agent sent on every SEC EDGAR request. SEC's [fair-access policy](https://www.sec.gov/os/webmaster-faq#developers) requires a genuine contact email here — the default is a placeholder and SEC may rate-limit or block requests that don't identify a real contact. |
| `DART_API_KEY` | Yes, for Korean data | none | Free API key from opendart.fss.or.kr. Without it, Korean-market lookups fail. |
| `DATA_GO_KR_KEY` | No | none | Free key from data.go.kr for the official 금융위원회 주식시세정보 (KRX price) API. If unset, current price/PER/PBR for Korean stocks falls back to scraping a Naver Finance page — see [Scope and limitations](#scope-and-limitations). Strongly recommended. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | No | none | Enables "Sign in with Google". If either is unset, Google login is fully hidden (not just disabled) — the login page shows only username/password. |
| `SES_FROM_EMAIL` | No | none | Verified AWS SES sender address, used for signup/password-reset emails and (via `worker/healthcheck.sh`) ops alerts. Without it, email sending is skipped (best-effort — the app still works, users just don't get the email). |
| `EMAIL_RECIPIENTS` | No | none | Comma-separated fallback recipient(s) for ops alerts from `healthcheck.sh` when no `--to` override is given. |
| `AWS_REGION` / `AWS_DEFAULT_REGION` | No | `ap-northeast-2` | AWS region for the SES API call. |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | No | none | Standard AWS credentials for boto3/SES. Only needed if you want outbound email. |

#### Filesystem layout

Every path the app touches is resolved through [`webapp/paths.py`](webapp/paths.py),
and every default is relative to the home directory of the account running the
service. **If your layout matches the defaults below, you don't need to set any
of these.** Set `FINLENS_HOME` alone to relocate everything at once, or an
individual variable to move just one path. The shell scripts in `worker/` read
the same variables with the same defaults.

| Variable | Default if unset | What it points at |
|---|---|---|
| `FINLENS_HOME` | home dir of the service account | Base for every default below. |
| `FINLENS_APP_DIR` | `/opt/webui/app` | Where `webapp/` is installed. The worker and audit scripts add it to `sys.path`; `rebuild_css.sh` scans its `templates/`. |
| `FINLENS_DATA_DIR` | `$FINLENS_HOME/webui_finance` | Runtime data: DART/SEC caches, the worker's `work/` and `out/`, healthcheck state and logs. Must be writable by the worker. |
| `FINLENS_ENV_FILE` | `$FINLENS_DATA_DIR/.env` | Fallback secrets file, read only when a key isn't in the process environment. `manage.py setsecret` writes here. |
| `FINLENS_BACKUP_DIR` | `$FINLENS_HOME/backups` | Where `backup_db.sh` writes dumps and `manage.py preflight` looks for a recent one — both must see the same value. |
| `FINLENS_PYTHON_BIN` | `/usr/bin/python3` | Interpreter used to run `ses_send.py` as a subprocess. |
| `FINLENS_MAIL_TOOLS_DIR` | `$FINLENS_HOME/pipelines` | Directory holding `ses_send.py` and its `.env`. |
| `FINLENS_SES_SCRIPT` | `$FINLENS_MAIL_TOOLS_DIR/ses_send.py` | The send script. This repo ships one at `mailer/ses_send.py` — point this at it. |
| `FINLENS_MAIL_ENV_FILE` | `$FINLENS_MAIL_TOOLS_DIR/.env` | File holding `SES_FROM_EMAIL` / `EMAIL_RECIPIENTS`. Optional if you set those directly in the environment. |
| `FINLENS_AWS_ENV_FILE` | `$FINLENS_AGENT_DIR/.env` | File holding AWS credentials. Only the three `AWS_*` keys are read from it; anything else in the file is never passed to the subprocess. |
| `FINLENS_AGENT_DIR` | `$FINLENS_HOME/.hermes` | Root of the external agent toolchain (see [Scope and limitations](#scope-and-limitations)). |
| `FINLENS_AGENT_BIN` / `FINLENS_AGENT_PYTHON` | `$FINLENS_AGENT_DIR/hermes-agent/venv/bin/{hermes,python}` | Agent CLI and its interpreter. |
| `FINLENS_SKILLS_DIR` | `$FINLENS_AGENT_DIR/skills/custom` | One subdirectory per skill; the worker loads `recalc.py` and the xlsx template from here. |

### systemd + Caddy

Copy the unit files from `deploy/systemd/` to `/etc/systemd/system/`, adjust
paths/users to match your install, then:

```bash
sudo systemctl enable --now webui.service finance-worker.service
```

Copy `deploy/caddy/Caddyfile.example` to your Caddy config, replace
`example.com` with your real domain, and reload Caddy.

## Scope and limitations

Read this before you deploy it anywhere that matters.

- **Built for a small private deployment.** It was run for a handful of
  users behind Caddy on a single small VM. It has not been load-tested or
  hardened for high traffic, and the connection pool, memory caps, and job
  queue are all sized for that scale, not for a public product.
- **Korean market price data has a scraping fallback with a real legal
  question mark.** Current price / PER / PBR / market cap for Korean stocks
  is fetched from an official public-data API only if you set
  `DATA_GO_KR_KEY`. If you don't, the code falls back to scraping a page on
  Naver Finance — redistributing that data is legally questionable, and
  we'd recommend setting `DATA_GO_KR_KEY` and using the
  [공공데이터포털](https://www.data.go.kr/) 금융위원회_주식시세정보 API
  instead. Note that even the official API is **T+1 (previous close)**, not
  real-time.
- **This release is finance-only.** The original deployment also had an
  operator dashboard (server resource/cron status), a maritime-news reader,
  and a RAG chat feature wired into the same app. All three were removed
  before publishing — routes, templates, the `rag_jobs` DB table, and every
  reference to them in `main.py`/`base.html` — so what's left is only the
  financial-analysis feature and the account/auth scaffolding it needs
  (login, signup, password reset, `/terms`, `/privacy`). If you're comparing
  against an older internal copy of this codebase, that's the diff.
- **The LLM research fallback in `worker/finance_worker.py` depends on an
  external agent/skill toolchain** (located via `FINLENS_AGENT_DIR`, default
  `~/.hermes`) that is not part of this repository. The DART and EDGAR paths —
  which cover the overwhelming majority of lookups — are fully
  self-contained and need nothing beyond this repo and your API keys; only
  the opt-in "deep analysis" fallback for companies absent from both needs
  that external toolchain, and it will simply fail without it.
- **Not investment advice.** All figures come from public regulatory
  disclosures (or, for the opt-in fallback path, LLM-assisted research over
  public sources), reformatted and computed mechanically. Nothing here is a
  recommendation, and you're responsible for your own decisions.
- **Code comments and commit-style documentation are in Korean.** The
  original author wrote and operated this for a Korean-speaking audience;
  this release doesn't translate the comments. The README and public-facing
  scaffolding are in English.
- **This is a snapshot, not an actively maintained upstream.** It's
  published as a working reference at a point in time — don't expect issue
  triage, PR review, or ongoing releases.
- **The original deployment ran on an AWS instance, with the service exposed
  through a website account set up for it.** That infrastructure and account
  setup is not part of this repository — reproducing this deployment on AWS
  (or any other host) requires separate setup work of your own.

## License

MIT — see [LICENSE](LICENSE).
