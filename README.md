# JobFinder

A job search system that runs on your own computer. It finds postings, ranks them for you, fills in applications, and
tracks what comes back. Built for U.S. new-grad and internship searches in software, security, infrastructure and AI.

Everything stays on your machine: a SQLite database, a dashboard on `127.0.0.1:8765`, and (if you want one) a local
language model in LM Studio. There is no cloud service and no account.

## What it does

- **Finds jobs.** Reads about 1,100 company boards (Greenhouse, Ashby, Lever, Workday, Oracle and others) through the
  public feeds behind their careers pages, plus GitHub new-grad lists, Hacker News and, if you turn it on, JobSpy.
- **Ranks them.** Scores by freshness, kind of employer, title, level and place. Roles you cannot take (senior, PhD-only,
  an active clearance, the wrong graduation window) are knocked out, with the reason shown.
- **Checks they are open.** Asks the employer's own site before you spend time on a posting.
- **Fills in applications.** Opens the form in Chrome, uploads the right resume, answers from your own answers file, and
  reads every answer back before Submit.
- **Writes cover letters** from paragraphs you wrote, picked to match the posting.
- **Reads your mail, read-only,** to track confirmations, rejections, interviews and online assessments (Yahoo, by IMAP).
- **Shows your gaps:** which skills the postings you want ask for that you cannot claim yet.

## Set up

Needs Python 3.11 or newer. The job list works anywhere; the application bot is written for Windows (it keeps passwords
in Windows Credential Manager and makes PDFs with Word).

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
python -m jobfinder init
python -m jobfinder poll --seed
python -m jobfinder serve
```

`init` makes your own copies of the example files. All of them are git-ignored:

| File | What goes in it |
|---|---|
| `settings.local.yaml` | Graduation date, home area, school, resume file names |
| `answers.local.yaml` | Your answers to application questions. Blank means "ask me" |
| `factbase.yaml` | The skills you can truthfully claim, each with your evidence |
| `essays/bank.yaml` | Essays you wrote, reused or shortened to fit |
| `cover_letters/presets.yaml` | Your cover letter paragraphs |
| `resumes/` | `Resume.docx` and `Resume.pdf`, with optional `_Security` and `_AI` versions |
| `mail.local.yaml` | Copy `mail.local.yaml.example` yourself, only if you want mail tracking |

`--seed` marks everything already open as old, so tomorrow's list shows only what is new.

## Commands

| Command | Does |
|---|---|
| `python -m jobfinder serve` | The dashboard |
| `python -m jobfinder poll` | Scan every source, score, and write `daily_brief.md` |
| `python -m jobfinder gaps --print` | What postings ask for that you cannot claim |
| `python -m jobfinder cover check` / `essays check` | Check your letters and essays |
| `python -m jobfinder apply batch --walk --limit 5` | Fill in 5 applications and stop before Submit |
| `python -m jobfinder apply batch --limit 5` | Fill in and **submit** 5 applications |
| `python scripts/discover.py "Company"` | Find which hiring system a company uses |
| `powershell -File scripts\schedule.ps1` | Scan every six hours (Windows) |

## Before you let it apply

You are certifying every answer the bot sends.

- It will not start until the facts every form asks for are set, and it tells you which are missing.
- Run `--walk` first and read the answers in the dashboard. Nothing is submitted.
- A setting left blank is asked, not guessed. But a required question that no setting covers can go to the local model,
  which is told to pick the answer that claims nothing. Read what it decided.
- Degree questions assume you are working toward a bachelor's. Check them if you are a graduate student.
- It does not solve CAPTCHAs or get around bot protection. It moves on.
- Some sites and employers do not allow automated applications. Check their terms; that is your call to make.

Postings are written by strangers, and some hold instructions aimed at AI. `jobfinder/untrusted.py` takes those out
before a model sees the text.

## Make it yours

- **Companies:** `sources.yaml` is hand-kept. `sources_discovered.yaml` is filled by `python -m jobfinder boards run`.
- **Ranking:** `role_focus` in `sources.yaml` sets what is boosted, and which kinds of role the bot skips.
- **Local model:** start LM Studio with a model loaded. Without one, anything needing a model is left for you.

## Tests

```powershell
python -m pytest tests -q
```

These cover collecting, scoring, the answer rules and the dashboard's data. The code that drives a browser is not covered.
