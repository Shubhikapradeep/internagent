# internagent — v0.1 (MVP)

Finds internships, checks eligibility, ranks them against **your evidence**, syncs to your Google Sheet, and drafts verified cover letters. It never applies for you and never automates LinkedIn or Internshala.

```
alert emails (Gmail, read-only) ─┐
inbox/*.txt  (URL + pasted JD) ──┼─► dedup ─► prefilter ─► P1 extract (quote-grounded) ─► gates ─► score (Python) ─► P3 why ─► SQLite ─► Google Sheet
careers APIs (Greenhouse/Lever/Ashby) ┘                                                                                    └─► agent prepare ─► P4 letter + P5 verify ─► you submit
```

## Dashboard

**[Live demo](https://shubhikapradeep.github.io/internagent/)** (read-only, made-up listings)

`agent web` opens a local page at http://localhost:8765 to review each assessed job, see why it passed or failed, and track what you shortlisted or applied to.

![Dashboard with sample data](docs/dashboard.png)

*Screenshot uses sample data.*

## Setup on your Mac (≈20 min)

```bash
git clone https://github.com/Shubhikapradeep/internagent.git && cd internagent
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]" && pytest -q          # runs the test suite
agent init                                     # creates config/settings.yaml, profile.yaml, sheet_map.yaml
mkdir -p ~/.internagent && chmod 700 ~/.internagent
echo 'export GROQ_API_KEY=gsk_...' > ~/.internagent/env && chmod 600 ~/.internagent/env   # free key, no card: console.groq.com
source ~/.internagent/env
ollama pull qwen2.5:3b                         # free local fallback (about 2 GB)
```

1. **Profile** — edit `config/profile.yaml`. Confirm every evidence tier (demonstrated / coursework / listed), and put in the real paths to your two resume PDFs. This file is the only thing the agent can claim about you.
2. **Settings** — set `data_dir`. The default LLM setup costs ₹0: see *Free LLM setup* below.
3. **Try it with no setup:** save a JD as `inbox/anything.txt`, with the URL on the first line and the JD text below. Then run `agent run --no-gmail`. Or use `agent add <url> --jd-file jd.txt`.

### Gmail (alert emails, read-only)
1. In Google Cloud Console, create a project and enable the Gmail API. Create an OAuth client of type **Desktop**, download its JSON, and save it as `~/.internagent/gmail_credentials.json`.
2. On the OAuth consent screen, choose External and add yourself as a test user.
3. Run `agent gmail-auth` (opens a browser), then set `gmail.enabled: true`.
   - In Testing mode, Google may expire the token after about 7 days. When `agent run` warns about it, just run `agent gmail-auth` again.
4. Turn on job alerts: LinkedIn saved-search alerts, Internshala preferences, Naukri Campus, Unstop, Wellfound and the AnitaB.org talent network.
5. **Validate the parsers first.** Export 5 real alerts per sender as `.eml` files and run `agent email-test file.eml`. If anything is missing, fix that parser using the `.eml` as a test case.

### Google Sheet
1. In the same Cloud project, enable the Sheets and Drive APIs. Create a **service account**, download its key to `~/.internagent/sheets_service_account.json`, and `chmod 600` it.
2. Share your existing Sheet with the service account's email address as **Editor**. It can only see sheets you share with it.
3. Set `sheets.spreadsheet_id` and `worksheet`, then run `agent sheet-inspect`. This is read-only and prints your header row.
4. Edit `config/sheet_map.yaml` so it uses your real column names:
   - Put the columns you edit by hand under `user_owned`. The agent never writes these.
5. Run `agent sheet-sync` to see a dry-run diff. When it looks right, run `agent sheet-sync --write`.
   - Before the first write each day, the agent saves a backup copy of the whole spreadsheet.
6. Set `sheets.enabled: true` so `agent run` syncs automatically.

### Schedule (twice a day)
Edit the paths in `ops/com.example.internagent.plist`, copy it to `~/Library/LaunchAgents/`, and run `launchctl load` on it. If the Mac was asleep at run time, launchd runs the missed job when it wakes. Logs go to `/tmp/internagent.log`.

## Free LLM setup (₹0)
`agent` tries these in order and uses the first that works. You never need a paid API.

| Order | Backend | Quality | Limits |
|---|---|---|---|
| 1 | **Groq** free tier, `openai/gpt-oss-120b` (needs `GROQ_API_KEY`) | best | 8K tokens/min, 200K tokens/day |
| 2 | **Ollama**, `qwen2.5:3b`, fully local | fair: it invents some fields, and the grounding checks remove them | your Mac's speed (about 30 s per job) |
| 3 | **Rules only** (no LLM) | basic | none |

- **Groq:** put `export GROQ_API_KEY=...` in `~/.internagent/env` (`chmod 600`). The key never goes in `config/`.
  - **Throttle:** the agent stays under 90% of both limits, counting tokens in the `runs` table. It waits when the per-minute budget is full, and honours `Retry-After` on HTTP 429.
  - **Out of quota:** if the daily budget is used up, the run stops cleanly and the unfinished jobs carry over to the next run. If Groq itself says the quota is gone (a long `Retry-After`) or rejects the key, the run falls back to Ollama.
  - **JD length:** job descriptions are cut to `llm.max_jd_chars` (10,000).
  - **Schema mode:** models in `groq.strict_models` get strict JSON-schema output. Other models, or a strict-mode rejection, use `strict: false` plus one validation retry.
- **Ollama:** run `ollama pull qwen2.5:3b` once. If it isn't running, or the model isn't pulled, the agent says so and moves on.
- **Rules only:** it finds skills from your `skill_aliases`, batch years and stipend by regex, and work mode, PPO and mentorship by keyword. It can't find deadlines, skills you never listed, or write the rationale. Gates and scoring are unchanged, and `agent show` marks these assessments as `rules-only`.
- **Set it explicitly:** `llm.provider: none` forces rules-only. Set `provider: ollama` to skip Groq.
- **Checks on any model's output:** requirements and red flags must quote the JD. A red flag's quote must also match its label. Batch years must be stated in the JD text.
- **Paid APIs:** `provider: anthropic` or `openai` still works. The `monthly_cap_usd` hard stop applies to those only.

### Cover letters without an API
`agent prepare <id> --export` writes `data/drafts/<id>_prompt.md`: the job summary, your evidence list (with ids and tiers), your style guide and the rules. Paste it into Claude or Grok chat.
- **Rules in the prompt:** every sentence about you must end with `[E#]` tags from your own list, nothing may be invented, and coursework can't be called production experience.
- **Your check:** the agent can't verify the reply, so check each `[E#]` tag against `profile.yaml` before you use the letter.
- **Verified path:** `agent prepare <id>` without `--export` runs the verified path, which needs a working LLM.

## Daily use
| Command | What it does |
|---|---|
| `agent run` | Fetches everything, then assesses and syncs. Prints the top 10. |
| `agent top --priority excellent` | Ranked list of jobs |
| `agent show <id>` | Gates, subscores, strengths, gaps, why to apply, next action |
| `agent needs-jd` → `agent add-jd <id> jd.txt` | Alert stubs worth a look: open the link, copy the JD, paste it in |
| `agent prepare <id>` | Cover letter in `data/drafts/`. **BLOCKED** if any claim lacks evidence |
| `agent prepare <id> --export` | Paste-ready prompt for Claude/Grok chat (no API, no LLM call) |
| `agent mark <id> applied` | Records progress (you can also just edit Status in the Sheet) |
| `agent funnel` | Counts by stage and by event, plus this month's spend (₹0 on the free setup) |
| `agent rescore` | Recomputes scores after you edit the profile or weights (no LLM cost) |

## How scoring works
- **Score:** 0–100 = Σ weight × subscore. Weights are in `config/weights.yaml`, which you can tune.
- **Skills:** each required skill counts by your evidence tier: demonstrated 1.0, coursework 0.6, listed 0.3.
- **Learning value:** the only part the LLM decides, a 0–4 rating against fixed anchors. In rules-only mode it is estimated from PPO, mentorship and role fit instead.
- **Gates:** graduation year, degree, location, deadline and job type are plain rules.
  - `unknown` (e.g. the JD states no batch) can't reach Excellent. Check that gate before applying.
  - `ineligible` → Skip.
- **Stipend and PPO:** an unpaid role is capped at 45. A stated PPO adds +5.

## Known limits (v0.1)
- **Alert-email parsers** are heuristic and tested on sample layouts, not your real emails. Validate them with `agent email-test`.
- **Careers-page feeds** (Greenhouse, Lever, Ashby) are checked live and parsed correctly. Many Indian companies use Workday or their own sites, which aren't covered.
- **Small local models** (Ollama `qwen2.5:3b`) mislabel things now and then: junk "skills" like `computer-science`, weak rationales, and degree requirements it misses (a Rubrik PM role asking for an MBA read as eligible). Check `agent show` before applying. Groq's larger model is more reliable.
- **Groq limits** are the free tier's at the time of writing, set in `config/settings.yaml`. Update them if Groq changes them. Token counts per request are estimated before the call and corrected from the real usage afterwards.
- **Not built yet (Phase 2):** answer bank, outreach drafts and follow-up reminders. The dashboard comes in Phase 3.
