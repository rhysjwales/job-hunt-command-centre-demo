# Job-Hunt Command Centre (demo)

I built this to manage my own job search. It collects vacancies, removes duplicates, scores how well each role fits a candidate and keeps track of applications, interviews and follow-ups. This public demo uses a fictional candidate, Alex Morgan, and fictional employers.

![Best matching jobs, all with fictional sample data](docs/jobs.png)

The same ideas I use in identity and access management (IAM) apply here: give each integration only the access it needs, keep credentials outside the code, record what happened and stop automation when a person needs to take over.

## Features

- **Job collection:** reads public job boards from Greenhouse, Lever, Ashby and SmartRecruiters, plus Adzuna and Reed when API keys are provided.
- **Deduplication:** compares new vacancies with earlier jobs, shortlisted roles and previous applications using URLs, job identifiers and similar employer and job names.
- **Explained scoring:** each job shows the reasons for its score, matching skills and any warnings.
- **CV drafts:** optional Gemini integration selects relevant experience from a saved list of facts. Local checks flag unsupported claims.
- **Application tracking:** records applications, interviews, actions and follow-ups.
- **Email updates:** reads connected mailboxes without changing messages and suggests updates for the user to confirm.
- **Reports:** exports application lists and weekly reports, with optional Google Sheets synchronisation.

![Job details showing why a fictional vacancy received its score](docs/job-detail.png)

## Architecture

\`\`\`mermaid
flowchart LR
    A[Job boards and employer career sites] --> C[Collectors]
    M[Read-only Gmail or IMAP] --> E[Email parser]
    C --> P[Pipeline: resolve, deduplicate, check, score]
    E --> D[(SQLite)]
    P --> D
    Y[YAML profile and scoring rules] --> P
    D --> Q[Application queue]
    Q --> G[Optional Gemini CV drafts]
    G --> Q
    Q --> D
    S[APScheduler] --> P
    D --> W[FastAPI and Jinja templates]
    D --> X[CSV, HTML and PDF exports]
\`\`\`

| Path | Contents |
| --- | --- |
| \`app/collectors/\` | Job board collectors and email parsing |
| \`app/engine/\` | Deduplication, scoring, AI requests, contact detection and the application queue |
| \`app/exports/\` | CV drafts, reports and CSV exports |
| \`app/integrations/\` | Google authentication, Gmail and Google Sheets |
| \`app/main.py\`, \`app/templates/\` | Web dashboard |
| \`app/scheduler.py\` | Optional weekday schedule |
| \`config/\` | Fictional profile, scoring weights and employer watchlist |
| \`scripts/seed_demo.py\`, \`data/seed/\` | Fictional demo data |

## Scoring and AI

Every job is first scored by local rules in \`config/scoring.yaml\`. The score starts at 40 and changes with the type of role, location, salary, source and keywords found in the advert. Warning signs reduce the score. The app saves the reasons so the user can see why a job was ranked where it was.

Gemini is optional and is not used for routine scoring unless \`GEMINI_AUTO_SCORE=true\`. The user can request an AI score for an individual job. If that request fails, the app falls back to the local score.

CV drafting uses Gemini to choose from the candidate's recorded facts. The result is checked against those facts. If Gemini is unavailable or the draft fails its checks, the job is marked as needing a CV rather than being given an unsuitable one. The dashboard, scoring and tracking work without an AI key.

Gemini responses are cached in SQLite, and calls are limited by a daily budget and a per-minute rate limit.

## Automation

The demo scheduler is off by default. When enabled, APScheduler runs the workflow on weekdays at 08:15 and 13:15 UK time:

1. Collect vacancies from enabled sources.
2. Resolve links, remove duplicates and check whether adverts are still available.
3. Score new or changed jobs.
4. Prepare the application queue for review.
5. Read any connected tracker or mailbox.

Each stage commits its own database transaction, so a failure in a later stage doesn't undo earlier work.

## Safety rules

- **This demo never submits an application.** Submission is disabled in code even if the environment flags are changed.
- In the private version, automatic submission is off by default and requires both \`AUTO_APPLY_ENABLED=true\` and \`AUTO_APPLY_REVIEWED=true\`. The owner has to approve enabling those settings before the app can submit anything automatically. An application is marked as applied only after a confirmation page or confirmation email is received.
- Automation pauses if a screening question has no saved answer, or if the candidate or employer has made contact about that role. The candidate handles those conversations.
- Email updates and suggested changes to scoring weights wait for the user to confirm them.
- The app drafts replies and follow-ups but doesn't send emails, reply to employers or create job-board accounts.
- Job collectors use read-only HTTP GET requests. Gmail uses read-only access, and IMAP reads messages without marking them as read.
- Google Sheets is read-only by default. Writing back requires a setting to be enabled and each change to be confirmed.
- API keys and mailbox credentials come from environment variables or separate local files. The web server listens on localhost by default.

## Run locally

Requires Python 3.12 or later. Chrome or Chromium is optional and is used to create PDFs.

\`\`\`bash
git clone https://github.com/rhysjwales/job-hunt-command-centre-demo.git
cd job-hunt-command-centre-demo
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
python scripts/seed_demo.py
python -m app.cli serve --host 127.0.0.1 --port 8080
\`\`\`

Open [http://127.0.0.1:8080](http://127.0.0.1:8080). Running the seed script again leaves existing demo data as it is. To start over, stop the server, delete \`data/jobhunt.db\` and any \`data/jobhunt.db-*\` files, then run the seed script again.

Run the tests with:

\`\`\`bash
python -m pytest
\`\`\`

The tests use a separate temporary database.

### Docker

\`\`\`bash
docker compose up -d --build
\`\`\`

This loads the sample data and starts the dashboard on \`127.0.0.1:8080\`. The app is designed for one user and has no login screen, so don't expose it to the public internet.

### Optional integrations

Leave integrations disconnected to use the demo offline. To try one, add your own credentials to \`.env\`. For live job collection, replace the disabled fictional boards in \`config/watchlist.yaml\` with the boards you want and enable them. Never commit \`.env\`, OAuth files or your database.

## What this project shows

Building and running a Python web app, combining data from several APIs, designing workflows with clear approval steps, limiting the permissions given to integrations, and using AI without letting it invent information.

## Sample data

All included candidates, employers, vacancies, applications and emails are fictional. This repository was created separately from the private application and contains none of its data or history.

Built by [Rhys Jones](https://rhysj.wales). Contact: [hello@rhysj.wales](mailto:hello@rhysj.wales).
