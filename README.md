# Calendar Scheduling Agentic System

## Local browser demo

The browser shows the synthetic calendar for November 9–15, 2026. Choose a
server-configured local model or the UB BullsAI cloud gateway. The existing
Python scheduler checks feasibility and previews a new booking and, when
needed, one permitted relocation. Approving the preview commits both changes
to the working copy.

![Desktop preview showing the original Tuesday schedule and the proposed booking and relocation](docs/ui/calendar-review.png)

[Initial week](docs/ui/calendar-week.png) · [Mobile day view and review](docs/ui/calendar-mobile.png) ·
[Saved calendar](docs/ui/calendar-saved.png)

### Launch

From the checkout root in PowerShell, use Python 3.11 or newer. The commands
seed a fresh disposable calendar.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-web.txt
$demoData = Join-Path runs ("web-demo-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $demoData | Out-Null
Copy-Item data/calendar.json, data/policy.json -Destination $demoData
.\.venv\Scripts\python.exe -m calendar_web --data-dir $demoData
```

Open [the local calendar](http://127.0.0.1:8000). On macOS or Linux, use
`.venv/bin/python` and copy the same two fixture files into a fresh directory.
Omit `--data-dir` to use the checkout's `data/` folder. With either option,
the app reads the working copy when it exists. Use a fresh demo directory to
replay the relocation. If port 8000 is occupied, supply `--port` and open
the same loopback address with that port.

**Local model** is selected by default. Start your existing model runtime and
set these variables in the server's shell before launch when needed.

| Variable | Default and behavior |
| --- | --- |
| `LOCAL_MODEL_BASE_URL` | `http://127.0.0.1:11434/v1`. For a runtime on port 1234, set `$env:LOCAL_MODEL_BASE_URL = "http://127.0.0.1:1234/v1"`. HTTP endpoints must use loopback. |
| `LOCAL_MODEL_ID` | Discovers the model via `GET /models` when the endpoint lists exactly one ID. Set `$env:LOCAL_MODEL_ID = "<model-id>"` when several are available or to select a specific ID for completion. |
| `LOCAL_MODEL_TIMEOUT` | 45 seconds per completion transport operation. The model-list probe uses up to 3 seconds. |

The local adapter sends a JSON Chat Completions request without an API key.
The runtime must provide `POST /chat/completions` under the configured base
URL. The health indicator uses `GET /models`. Use **Retry** to recheck an
unavailable endpoint after starting the runtime or making a model available.

For **BullsAI · Cloud**, connect to the UB network or VPN, select the option in
the booking form, and enter your course-issued BullsAI API key. Leave the model
ID blank to use `openai/gpt-oss-120b`, or enter a model ID enabled for your key.
The server sends the scheduling request and relevant calendar context to the
fixed BullsAI HTTPS gateway. The key is used in memory for the submitted run
and cleared from the form after the server accepts it. Enter it again for your
next cloud request. Both model choices use the same preview and approval flow.

The BullsAI CLI and Docker setup are documented below.

### Try the relocation

1. Select **Try sample request** to submit a fixed, high-priority advisor
   meeting for Tuesday, November 10, 2026, from 10 to 11 AM EST.
2. Compare **Before** and **Proposed**. The preview adds the advisor meeting
   at 10 AM, moves Research meeting from 10–11 AM to 11 AM–noon and keeps
   Lecture at noon.
3. Select **Approve & save**. After the confirmed save, the calendar redraws
   from `calendar_working.json`. Reload to see the saved changes and
   check `runs/web/` for the local run trace.

Selecting **Cancel** leaves the calendar as it was. A pending review expires
after ten minutes and is cleared on server restart. The server handles one
active scheduling request at a time. If the calendar or policy changes
during review, the existing approval gate rejects the stale proposal.

### Verification and screenshots

Run `python -m pytest -q` after installing `requirements-web.txt`. Coverage
includes preview without writes, cancel, duplicate approval, expiry, restart,
stale snapshot, cross-site rejection, working-copy persistence and local
gateway response and error handling. BullsAI routing, invalid credentials,
and the approval flow are covered with mocked transport. The verification run
passed 229 tests.
Two existing filesystem-link tests were skipped due to Windows permissions.
The normal launcher also served the fixture and reported an unavailable
local model without creating a working copy.

The screenshots come from the test-only Playwright harness using a fake
model and disposable fixture data. It verified the desktop and 390 px
layouts, the pending preview, the confirmed save, the working-copy file
contents, and a page reload. Live inference remains unverified for both model
choices.

To reproduce the captures with an existing Chromium-based browser, install
`playwright` into the web virtual environment and run:

```powershell
.\.venv\Scripts\python.exe -m tests.capture_web_ui --browser-executable 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
```

## Introduction

A bounded calendar scheduling agent built from scratch in Python without an agent orchestration framework. The team implemented the state machine, scheduling tools, policy checks, approval gate, direct LLM gateway client and audit trail.

**Team:** Junior Tadiffo and Solomon Lian · CSE 410/510

The agent uses UB BullsAI (`openai/gpt-oss-120b`) to interpret a request and rank
multiple feasible proposals. Python tools enforce constraints; a bounded FSM
requires human approval before writing to a synthetic calendar copy. The demo
books an advisor meeting by relocating one eligible existing event. Results and
logs are saved on the host, even after the Docker container exits.

All scheduling times use fixed EST (UTC-05:00), year-round. Saved calendars use
the same offset: 2 PM appears as `14:00:00-05:00`. Internal comparisons remain
timezone-aware.

## Setup and dependencies

Install Docker Desktop and start its **Linux container engine**. Verify:

```powershell
docker --version
docker info
```

For a fresh checkout:

```powershell
git clone https://github.com/junior-ta/calendar-scheduling-agentic-system.git
cd calendar-scheduling-agentic-system
Copy-Item .env.example .env
```

On Linux or macOS use `cp .env.example .env`. Connect to the UB network or VPN
for live BullsAI calls. Start the saved booking with `docker compose run --rm --build agent --demo`.

Edit the private `.env` file with the course-issued BullsAI key:

```dotenv
GATEWAY_API_KEY=your-bullsai-key
LLM_MODEL=openai/gpt-oss-120b
LLM_BASE_URL=https://gateway.bullsai.buffalo.edu/v1
```

Docker installs Python 3.11 and the dependencies in `requirements.txt`:
`python-dotenv`, `tzdata`, and `pytest`. No host Python installation is required
for the Docker commands. `.env`, Git history, caches, virtual environments and
generated results are excluded from the image. Credentials enter at runtime.

To build the image explicitly:

```powershell
docker build -t calendar-agent .
```

## How to run the agent

From the repository root, the **one-command start** builds and opens an interactive session:

```powershell
docker compose run --rm --build agent
```

Enter your scheduling request at the prompt. Review each proposal, then type
`yes`, `no`, or `cancel`. After its result, the agent asks for another request
without exiting the container. Type `exit` or `quit` to close the session.
Each request gets a fresh bounded FSM, approval and log, while later requests
see earlier approved calendar changes. Approval EOF or timeout closes the
session safely. There is no scripted fallback; the original calendar is preserved.


To run one request and then exit, pass it explicitly:

```powershell
docker compose run --rm agent --request "Your scheduling request"
```

To display the most recent log:

```powershell
docker compose run --rm agent --show-log
```

Compose mounts `data/`, `runs/`, and `evaluation/results/` from the host.
Approved changes remain in `data/calendar_working.json`. Each run saves a
timestamped JSONL trace and JSON summary under `runs/`. Removing the container
with `--rm` does not remove these mounted host files. Do not share `.env` or
print a resolved Compose configuration containing its values.

Test on UB's campus network before the presentation. A successful run ends in
`DONE` after approval; its trace includes the model call, tool results, human
decision and committed write. The supplied demo uses a fixed synthetic date
for repeatability. Reset the working copy before another presentation run.

For the existing native-Python runner, after installing `requirements.txt` in
`.venv`, these commands still work from `demo/`:

```powershell
..\.venv\Scripts\python.exe run_demo.py --reset-demo
..\.venv\Scripts\python.exe run_demo.py
```



## How to run the tests

Show **10 deterministic test cases** and save a JUnit report on the host:

```powershell
docker compose run --rm -T --entrypoint python agent -m pytest -v demo/test_cases.py --junitxml=evaluation/results/demo-tests.xml
```

Run the complete development suite:

```powershell
docker compose run --rm -T --entrypoint python agent -m pytest -q --junitxml=evaluation/results/full-tests.xml
```

Reports remain under `evaluation/results/`. Run the submission regression gate,
including the read-only refusal and injection scenarios, with:

```powershell
docker compose run --rm -T --entrypoint python agent -m pytest -q tests demo/test_cases.py evaluation/agent_metrics.py
```

## Evaluation

```powershell
docker compose run --rm -T --entrypoint python agent -m evaluation.agent_metrics
docker compose run --rm -T --entrypoint python agent -m evaluation.agent_metrics --ablation
docker compose run --rm -T --entrypoint python agent -m evaluation.agent_metrics --live --output evaluation/results/live.json
```

The last command uses BullsAI for natural-language cases and labels the
remaining fault fixtures as scripted. The ablation is scripted and uses
disposable copies. See [evaluation instructions and evidence](evaluation/README.md).

## Repository layout and limitations

`agent/` contains the controller, workflow, tools and guardrails. Calendar
memory lives in `data/calendar_working.json`; `runs/` is the handout's logs
directory. `evaluation/` contains the scenario suite, runner and checked-in
results; `tests/` and `demo/` contain regressions and the demonstration.
`docs/` contains the architecture, workflow and final report.

The agent handles one synthetic calendar, one new meeting and at most one
relocation. It refuses deletion, email and other unsupported tasks. Missing
details produce a request for clarification. Bounded search can miss feasible
slots. Review the proposed date and time, especially for relative dates.
Connection failures stop the run with a diagnostic. Lab 1 informed the model
boundary and Lab 4 informed the evaluation structure. See the final report for
the team and AI contribution disclosures.



## How to run the demo and its tests

For the saved single-request class demo:

```powershell
docker compose run --rm agent --demo
```

Before repeating the same demo, reset only the generated calendar copy:

```powershell
docker compose run --rm agent --reset-demo
docker compose run --rm agent --demo
```

For the native 10-case test display, from `demo/`:

```powershell
..\.venv\Scripts\python.exe -m pytest -v test_cases.py
```
