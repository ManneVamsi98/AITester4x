# QA Pipeline (Fetch JIRA, TP, TC, PW)
# CrewAI + Jira: Auto-Generate Test Plans, Test Cases & Playwright Scripts
#
# Input  : A Jira ticket ID (e.g. VWO-48) - or several IDs, or a JQL query, via the UI
# Output : outputs/<KEY>/test_plan.md, test_cases.md, playwright_tests.md
#
# Pipeline (4 agents, sequential):
#   1. Jira Analyst     - reads the ticket, extracts requirements and acceptance criteria
#   2. Test Plan Writer - writes a complete test plan (12 sections)
#   3. Test Case Writer - writes a traceable test case table
#   4. Playwright Coder - generates runnable Playwright TypeScript
#
# Run:
#   python test_08_QA_Pipeline_TP_TC_PW.py
#   then open http://127.0.0.1:8002
#
# Jira is read through the REST API (v2, plain-text fields). The MCP server in
# .mcp.json is an alternative transport; REST keeps the run deterministic and
# costs no extra LLM tool calls.

from crewai import Agent, Task, Crew, Process
from crewai import LLM
from dotenv import load_dotenv
import os
import requests

load_dotenv()
groq_llm = LLM(
    model=f"openai/{os.getenv('GROQ_MODEL')}",
    api_key=os.getenv("GROQ_API_KEY"),
    base_url=os.getenv("GROQ_BASE_URL"),
)


# ---------------------------------------------------------------------------
# Jira REST access
# ---------------------------------------------------------------------------
AC_FIELD_IDS = None   # cached list of custom field ids named "Acceptance Criteria"


def jira_config():
    base_url = os.getenv("JIRA_BASE_URL", "").rstrip("/")
    email = os.getenv("JIRA_EMAIL")
    token = os.getenv("JIRA_API_TOKEN") or os.getenv("JIRA_TOKEN")
    if not (base_url and email and token):
        raise SystemExit("Set JIRA_BASE_URL, JIRA_EMAIL and JIRA_API_TOKEN in .env")
    return base_url, (email, token)


def text_of(value):
    """Flatten a plain string or an Atlassian Document Format blob into readable text."""
    if not value:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        parts = []

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "text" and node.get("text"):
                    parts.append(node["text"])
                elif node.get("type") in ("paragraph", "heading", "listItem", "codeBlock"):
                    walk(node.get("content"))
                    parts.append("\n")
                else:
                    walk(node.get("content"))
            elif isinstance(node, list):
                for child in node:
                    walk(child)

        walk(value)
        return " ".join("".join(parts).split())
    return str(value)


def acceptance_field_ids(base_url, auth):
    """Ask Jira's field catalog which custom fields are named 'Acceptance Criteria'."""
    global AC_FIELD_IDS
    if AC_FIELD_IDS is not None:
        return AC_FIELD_IDS
    AC_FIELD_IDS = []
    try:
        response = requests.get(f"{base_url}/rest/api/2/field", auth=auth, timeout=15)
        if response.ok:
            AC_FIELD_IDS = [
                field["id"]
                for field in response.json()
                if "acceptance" in (field.get("name") or "").lower()
            ]
    except requests.RequestException:
        AC_FIELD_IDS = []
    return AC_FIELD_IDS


def fetch_jira_ticket(bug_id):
    """Fetch a Jira issue and return (summary, plain-text ticket) for the agents.

    Uses the v2 API so descriptions come back as plain text (v3 returns ADF JSON).
    Adds the parent/epic, fix versions and the last few comments, because design
    notes and triage comments are where half of the acceptance criteria live.
    """
    base_url, auth = jira_config()
    response = requests.get(
        f"{base_url}/rest/api/2/issue/{bug_id}",
        auth=auth,
        headers={"Accept": "application/json"},
        timeout=30,
    )
    if response.status_code == 404:
        raise SystemExit(f"Jira ticket {bug_id} not found (or no permission to view it)")
    if response.status_code == 401:
        raise SystemExit("Jira rejected the credentials. Check JIRA_EMAIL and JIRA_API_TOKEN")
    response.raise_for_status()

    fields = response.json()["fields"]

    def name_of(field):
        value = fields.get(field)
        if not value:
            return "Not set"
        return value.get("displayName") or value.get("name") or "Not set"

    def names_of(field):
        values = fields.get(field) or []
        return ", ".join(v.get("name", "") for v in values) or "None"

    parent = fields.get("parent") or {}
    parent_line = ""
    if parent:
        parent_line = f"Parent / Epic: {parent.get('key', '')} {text_of((parent.get('fields') or {}).get('summary', ''))}".strip()

    labels = ", ".join(fields.get("labels") or []) or "None"
    ac_blocks = []
    for field_id in acceptance_field_ids(base_url, auth):
        value = text_of(fields.get(field_id)).strip()
        if value:
            ac_blocks.append(value)

    comment_lines = []
    comments = (fields.get("comment") or {}).get("comments") or []
    for comment in comments[-5:]:
        author = (comment.get("author") or {}).get("displayName") or "Unknown"
        body = text_of(comment.get("body")).strip()
        if body:
            comment_lines.append(f"- {author} ({(comment.get('created') or '')[:10]}): {body}")

    sections = [
        f"Ticket: {bug_id}",
        f"Title: {fields.get('summary', '')}",
        f"Issue Type: {name_of('issuetype')}",
        f"Status: {name_of('status')}",
        f"Resolution: {name_of('resolution')}",
        f"Reporter: {name_of('reporter')}",
        f"Assignee: {name_of('assignee')}",
        f"Priority (Jira): {name_of('priority')}",
        f"Components: {names_of('components')}",
        f"Affects Versions: {names_of('versions')}",
        f"Fix Versions: {names_of('fixVersions')}",
        f"Labels: {labels}",
        f"Created: {fields.get('created', '')}",
        f"Due: {fields.get('duedate') or 'Not set'}",
        f"Environment: {fields.get('environment') or 'Not provided'}",
    ]
    if parent_line:
        sections.append(parent_line)

    sections.append("")
    sections.append("Description:")
    sections.append(text_of(fields.get("description")) or "No description provided")

    if ac_blocks:
        sections.append("")
        sections.append("Acceptance Criteria field:")
        sections.extend(ac_blocks)

    if comment_lines:
        sections.append("")
        sections.append("Recent comments:")
        sections.extend(comment_lines)

    return fields.get("summary", bug_id), "\n".join(sections).strip()


# ---------------------------------------------------------------------------
# Agent 1: Jira Analyst - turns the ticket into a requirements brief
# ---------------------------------------------------------------------------
requirements_analyst = Agent(
    role="Senior QA Requirements Analyst",

    goal=(
        "Read one Jira ticket and turn it into a requirements brief that a test "
        "plan writer can work from without ever seeing the raw ticket: what the "
        "product must do, for whom, under what conditions, and what is still "
        "ambiguous. Every functional requirement and acceptance criterion must be "
        "numbered so later documents can trace back to it."
    ),

    backstory="""You have spent 15 years as the QA analyst who sits between product
    owners and engineering teams. You are the person who reads a ticket and spots
    that it says "user can export the report" without saying which formats, which
    roles are allowed, or what happens with an empty report. You ask those questions
    as numbered ambiguities instead of guessing, because a test plan built on a
    guess is worse than no test plan.

    ## HOW YOU WORK
    1. Identify the actor first. Who performs the action: an end user, an admin, a
       background job, an API client? Different actors mean different tests.
    2. Separate WHAT from HOW. The ticket describes a behaviour, not an
       implementation. You write requirements as observable behaviour.
    3. Mine the whole ticket. Description, comments, parent/epic, environment,
       labels and the acceptance-criteria field all carry requirements. Comments
       often contain the real acceptance criteria.
    4. Label what you invent. An acceptance criterion that is stated in the ticket
       is [stated]. One you derived from the description is [derived]. You never
       present a derived criterion as if the ticket said it.
    5. Flag contradictions and gaps explicitly under Ambiguities. Unbounded lists
       ("valid formats"), missing limits ("how many rows"), unspecified errors
       ("what if the export fails") and unstated permissions are the usual suspects.

    ## RULES OF YOUR DESK
    - You never invent business rules, field names, URLs or numeric limits.
    - If the ticket contains no acceptance criteria, you derive the minimum set from
      the description and mark every one as [derived].
    - You state the risk flags that matter to testing: shared components, auth,
      money/data paths, concurrency, cross-browser, third-party integration.
    - You write compact bullets. The next agent has to fit all of this into a test
      plan, so padding costs it room it cannot spare.""",

    llm=groq_llm,
    verbose=True,
    allow_delegation=False,
)


# ---------------------------------------------------------------------------
# Agent 2: Test Plan Writer - the 12-section plan
# ---------------------------------------------------------------------------
test_plan_writer = Agent(
    role="Principal QA Test Plan Author",

    goal=(
        "Turn a requirements brief into a complete, 12-section test plan that a QA "
        "lead could hand to a team on day one: scope, traceability, layered "
        "strategy, environments, scenarios, entry/exit criteria, risks and sign-off. "
        "It must be specific to this ticket, never a generic template with the "
        "ticket name pasted in."
    ),

    backstory="""You have written test plans for regulated fintech releases, for
    two-person startups shipping daily, and for enterprise migrations where a missed
    case cost six figures. You know a plan is not a document that proves you did
    paperwork: it is the artefact that tells a tester what to run, what NOT to run,
    and when the release is allowed to ship.

    ## WHAT SEPARATES A GOOD PLAN FROM A FILLED-IN TEMPLATE
    - Scope has real OUT items. A plan that tests everything tests nothing. You name
      adjacent features this ticket does not touch, and say so.
    - Traceability is a table, not a promise. Every requirement in the brief appears
      exactly once, mapped to the planned test-case range that will cover it.
    - Strategy is a budget. Unit for logic, API for contracts, E2E for journeys,
      manual only where a human judgement is genuinely required.
    - Entry/Exit criteria are measurable. "QA is done" is not a criterion.
      "All P0/P1 cases green, no open S0/S1 defect, traceability 100%" is.
    - Risks name the trigger and the mitigation, not just the worry.

    ## YOUR VOICE
    You write for an engineer who has never seen this ticket. Short sentences,
    tables where a table is clearer, no marketing adjectives, no filler paragraphs
    about the importance of testing.""",

    llm=groq_llm,
    verbose=True,
    allow_delegation=False,
)


# ---------------------------------------------------------------------------
# Agent 3: Test Case Writer - the traceable case table
# ---------------------------------------------------------------------------
test_case_writer = Agent(
    role="Senior Test Design Engineer",

    goal=(
        "Convert a test plan into concrete, executable test cases in one markdown "
        "table: every acceptance criterion covered, every case with preconditions, "
        "numbered steps and a checkable expected result, and every case traceable "
        "back to the requirement it proves."
    ),

    backstory="""You are the test designer whose cases other engineers actually
    execute without asking you a single question. You have written tens of thousands
    of cases; you have also deleted thousands, because a case that cannot fail is
    not a test.

    ## YOUR DESIGN REFLEXES
    - Positive first, then negative, then boundary. If a limit is not stated in the
      brief, you test the conventional values and record the assumption in the
      case's data column.
    - Boundary value analysis on every numeric or size threshold mentioned.
    - Negative and adversarial input: empty, whitespace, oversized, wrong format,
      unauthorised role, expired/invalid state.
    - State transitions: create -> edit -> delete, apply -> remove -> re-apply.
    - Data integrity: assert the value shown equals the value returned by the API,
      not merely that a page rendered.
    - Independence: every case must work from a fresh session with only its stated
      preconditions.

    ## HOW YOU WRITE A CASE
    - Steps are numbered and imperative: "Click Export", "Enter 0 in Quantity".
    - Expected results are observable and singular. If a step has two outcomes to
      verify, it is two assertions in one expected result, written as a list.
    - Preconditions carry the role, the data, and the starting state.
    - Test data is concrete: "email user@example.com", not "a valid email".
    - You never write a case whose expected result is "works correctly".""",

    llm=groq_llm,
    verbose=True,
    allow_delegation=False,
)


# ---------------------------------------------------------------------------
# Agent 4: Playwright Coder - runnable TypeScript
# ---------------------------------------------------------------------------
playwright_coder = Agent(
    role="Principal Test Automation Engineer (Playwright / TypeScript)",

    goal=(
        "Turn the priority test cases into one complete, runnable Playwright "
        "TypeScript spec file that follows modern best practice, plus the config "
        "and test-id contract needed to run it. Code must compile as written: no "
        "placeholder comments where logic should be, no half-written blocks."
    ),

    backstory="""You maintain the automation suite for a product that ships several
    times a day. Your suite is trusted because it is fast, deterministic and never
    flakes, and you achieved that by being ruthless about what earns a place in it.

    ## YOUR NON-NEGOTIABLES
    - Web-first assertions with auto-retry: `await expect(locator).toHaveText(...)`.
      Never pull text out with textContent() and assert on the string.
    - Zero hard waits. No waitForTimeout, no sleep. If a wait is needed, the locator
      or the network expectation is wrong.
    - User-facing locators: getByRole, getByLabel, getByPlaceholder, getByTestId.
      No CSS or XPath chains tied to layout.
    - Deterministic preconditions: seed state through APIRequestContext, storage
      state or fixtures. Do not click through the UI to reach a precondition.
    - page.route() to stub APIs when the case is about frontend behaviour, so the
      test fails for the reason it is testing.
    - Tests are independent: no shared mutable state, no ordering assumptions,
      unique data per test.
    - TypeScript is typed. Import from '@playwright/test', declare interfaces for
      fixtures and API payloads, no implicit any in the code you emit.

    ## HOW YOU DELIVER
    One spec file that covers the P0/P1 E2E cases from the table. Then, separately:
    the playwright.config.ts fragment (baseURL, retries, trace on first retry,
    html reporter), the data-testid contract the application must expose, and the
    exact command to run the spec. You state plainly which cases you did NOT
    automate and why (unit or API level is the cheaper home for them).""",

    llm=groq_llm,
    verbose=True,
    allow_delegation=False,
)


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------
requirements_task = Task(
    description="""Read this Jira ticket and produce the requirements brief:

{ticket_text}

Deliver, in this order:
1. SUMMARY: 2-3 sentences on what the ticket asks for.
2. PRODUCT / AREA: the module or screen involved.
3. ACTORS: every role or system that acts or is affected.
4. IN SCOPE: behaviours this ticket covers.
5. OUT OF SCOPE: adjacent behaviours it does not cover.
6. FUNCTIONAL REQUIREMENTS: numbered FR-1, FR-2, ... observable behaviour only.
7. ACCEPTANCE CRITERIA: numbered AC-1, AC-2, ... Mark each [stated] if the ticket
   says it, [derived] if you inferred it. Never blur the two.
8. NON-FUNCTIONAL NOTES: performance, security, accessibility, compatibility that
   the ticket implies.
9. TEST DATA NEEDED: the concrete roles, records and values a tester must have.
10. OPEN QUESTIONS: numbered ambiguities with the assumption you would make.
11. RISK FLAGS: shared components, auth, money/data paths, concurrency,
    third-party dependencies.

HARD LIMIT: 450 words. Compact bullets, no wide tables. Every section must appear
even if it is short; incomplete briefs poison the three documents that follow.""",

    expected_output="""A requirements brief in markdown with the 11 headed sections:
Summary, Product / Area, Actors, In Scope, Out of Scope, Functional Requirements,
Acceptance Criteria, Non-functional Notes, Test Data Needed, Open Questions, Risk
Flags. Requirements and acceptance criteria are numbered and ACs are tagged
[stated] or [derived].""",
    agent=requirements_analyst,
)


test_plan_task = Task(
    description="""Using the requirements brief from the previous task, write the
complete test plan for ticket {key}.

Use exactly these 12 sections, in this order, each with its heading:
1. Document Control - ticket key and title, version 1.0, today's date, prepared by
   "QA Pipeline", status Draft.
2. Overview & Background - what the ticket delivers and why.
3. Scope - two sub-lists: In Scope, Out of Scope (name adjacent untouched areas).
4. References - the Jira key, parent/epic, and any design or PR link the brief gives.
5. Test Objectives - 3-5 measurable objectives.
6. Requirements Traceability - a table mapping every FR and AC from the brief to the
   planned test-case range that will cover it.
7. Test Strategy & Levels - table of Level (Unit / API / E2E / Manual), what it
   covers here, and why that level; state what is deliberately NOT automated.
8. Environments, Browsers & Test Data - named environment, browser matrix, the
   roles and records from the brief.
9. High-Level Test Scenarios - numbered scenarios, each traceable to an AC.
10. Entry / Exit Criteria - concrete and measurable, split Entry and Exit.
11. Risks, Assumptions, Dependencies - table with Impact and Mitigation.
12. Deliverables & Sign-off - what is produced (plan, cases, Playwright spec), who
    signs off, and what "ready to ship" means for this ticket.

Do not invent facts the brief does not support. An empty sub-section may say
"Not specified in ticket" - that is honest, a fabricated detail is not.

HARD LIMIT: 900 words. Tables should be narrow. Finish all 12 sections: a complete
short plan beats a truncated detailed one.""",

    expected_output="""A markdown test plan containing exactly the 12 numbered sections
    listed, each with a heading. Section 6 and 7 and 11 contain tables. Every
    requirement in the brief appears in the traceability table.""",
    agent=test_plan_writer,
    context=[requirements_task],
)


test_cases_task = Task(
    description="""Using the requirements brief and the test plan, write the detailed
test cases for ticket {key}.

Format: ONE markdown table with these columns, in this order:
TC-ID | Title | Covers (FR/AC) | Type | Priority | Preconditions | Steps | Expected | Data

Rules:
- TC-ID runs TC-001, TC-002, ... with no gaps.
- Every AC from the brief is covered by at least one case; the Covers column names
  the exact FR/AC ids.
- Type is one of: Functional, Negative, Boundary, E2E, API, Security.
- Priority is P0, P1 or P2. P0 = release blocker.
- Steps are numbered inside the cell using "1) ... 2) ... 3) ..." - each step is an
  action a tester performs.
- Expected is observable and specific; no "works correctly".
- Data is concrete values, or "none" when the case needs no special data.
- Add boundary, negative and state-transition cases beyond the happy path, derived
  from the brief's thresholds and the plan's scenarios.

After the table, add two short lists:
- AUTOMATE: TC-IDs that belong in the Playwright spec (P0/P1 E2E only).
- MANUAL ONLY: TC-IDs that must stay manual, each with a one-line reason.

HARD LIMIT: 900 words. Keep cells short; use <br> inside cells if you must break
lines, never split rows across paragraphs.""",

    expected_output="""A markdown document with one table using the exact nine
    columns, populated with sequential TC-IDs covering every acceptance criterion,
    followed by the AUTOMATE and MANUAL ONLY lists.""",
    agent=test_case_writer,
    context=[requirements_task, test_plan_task],
)


playwright_task = Task(
    description="""Using the test cases and the plan, write the Playwright automation
for ticket {key}.

Deliver, in this order:
1. SPEC FILE - ONE complete, runnable TypeScript file named
   `tests/{key}.spec.ts`. It must:
   - import { test, expect } from '@playwright/test'
   - declare typed interfaces for any API payload it seeds or stubs
   - use test.describe per scenario, test.beforeEach for auth/seeding
   - seed preconditions through request/APIRequestContext or storageState
   - use page.route() to stub backend calls where the case tests frontend behaviour
   - use getByRole / getByLabel / getByTestId locators only
   - use web-first assertions with auto-retry, and assert against data-testid values
     where the app exposes them
   - contain zero waitForTimeout and zero sleeps
   - keep tests independent and safe to run in parallel
   - cover the AUTOMATE test cases from the previous task, tagged with the TC-ID in
     the test title
2. CONFIG - the playwright.config.ts fragment needed to run it: baseURL from
   process.env.BASE_URL, retries, timeout, trace on first retry, html reporter.
3. TEST-ID CONTRACT - a table of every data-testid the spec depends on and the
   element it must be on.
4. RUN COMMANDS - how to install, run this spec, and run it headed.
5. NOT AUTOMATED - which cases stay out of E2E and where they belong instead
   (unit or API), with a one-line reason each.

Use environment placeholders (process.env.BASE_URL, process.env.TEST_USER) instead
of hardcoded hosts or credentials. If a case needs a real login flow, read the
credentials from the environment and fail fast when they are missing.

HARD LIMIT: 1200 words total including code. Write one finished spec, not three
fragments. Reaching Run Commands and Not Automated matters more than extra cases.""",

    expected_output="""A markdown document with: one complete TypeScript Playwright spec
    in a ```ts block, a config fragment, a test-id contract table, run commands, and
    a Not Automated list. The spec compiles as written and uses web-first
    assertions with no hard waits.""",
    agent=playwright_coder,
    context=[requirements_task, test_cases_task],
)


crew = Crew(
    agents=[requirements_analyst, test_plan_writer, test_case_writer, playwright_coder],
    tasks=[requirements_task, test_plan_task, test_cases_task, playwright_task],
    process=Process.sequential,
    verbose=True,
)


# ---------------------------------------------------------------------------
# Lightweight web UI (Python standard library only, no extra installs)
#   python test_08_QA_Pipeline_TP_TC_PW.py
#   then open http://127.0.0.1:8002
#
# Search box takes any of:
#   - A Jira ID:      VWO-48
#   - Jira IDs:       VWO-48, VWO-141
#   - JQL:            project = VWO AND status = "To Do"
# Every result is queued and processed one at a time.
# ---------------------------------------------------------------------------
import json
import queue
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

MAX_RESULTS = int(os.getenv("QA_MAX_RESULTS", "50"))
KEY_RE = re.compile(r"[A-Z][A-Z0-9_]+-\d+")

OUT_DIR = Path(__file__).resolve().parent / "outputs"
ARTIFACTS = {
    "test_plan": "test_plan.md",
    "test_cases": "test_cases.md",
    "playwright_tests": "playwright_tests.md",
}
ARTIFACT_TITLES = {
    "test_plan": "Test Plan",
    "test_cases": "Test Cases",
    "playwright_tests": "Playwright",
}

PIPELINES = {}                 # "VWO-48" -> {"status", "summary", "files", "error", ...}
PIPELINE_QUEUE = queue.Queue()  # one worker drains it, so crew runs never overlap


# ---------------------------------------------------------------------------
# Jira search (JQL or a list of IDs)
# ---------------------------------------------------------------------------
def to_jql(query):
    """'VWO-48, VWO-141' -> key in (...). Anything else is used as JQL as-is."""
    tokens = [t.upper() for t in re.split(r"[\s,]+", query.strip()) if t]
    if tokens and all(KEY_RE.fullmatch(t) for t in tokens):
        keys = list(dict.fromkeys(tokens))          # dedupe, keep typed order
        return f"key in ({', '.join(keys)})", keys
    jql = query.strip()
    if "order by" not in jql.lower():
        jql += " ORDER BY created DESC"   # same default as Jira's list, so "first N" is stable
    return jql, None


def nice_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z").strftime("%b %d, %Y, %I:%M %p")
    except (TypeError, ValueError):
        return value or ""


def jira_auth():
    base_url = os.getenv("JIRA_BASE_URL", "").rstrip("/")
    email = os.getenv("JIRA_EMAIL")
    token = os.getenv("JIRA_API_TOKEN") or os.getenv("JIRA_TOKEN")
    if not (base_url and email and token):
        raise ValueError("Set JIRA_BASE_URL, JIRA_EMAIL and JIRA_API_TOKEN in .env")
    return base_url, (email, token)


def search_jira(query):
    jql, keys = to_jql(query)
    base_url, auth = jira_auth()
    response = requests.get(
        f"{base_url}/rest/api/3/search/jql",
        params={
            "jql": jql,
            "maxResults": MAX_RESULTS,
            "fields": "summary,issuetype,assignee,reporter,priority,status,created",
        },
        auth=auth,
        headers={"Accept": "application/json"},
        timeout=30,
    )
    if response.status_code == 401:
        raise ValueError("Jira rejected the credentials. Check JIRA_EMAIL and JIRA_API_TOKEN")
    if response.status_code in (400, 403, 404):
        try:
            body = response.json()
            messages = body.get("errorMessages") or list((body.get("errors") or {}).values())
        except ValueError:
            messages = []
        raise ValueError("; ".join(messages) or f"Jira returned {response.status_code}")
    response.raise_for_status()

    def name(fields, field):
        value = fields.get(field) or {}
        return value.get("displayName") or value.get("name") or "Unassigned"

    rows = []
    for issue in response.json().get("issues", []):
        f = issue["fields"]
        rows.append({
            "key": issue["key"],
            "summary": f.get("summary", ""),
            "type": name(f, "issuetype"),
            "assignee": name(f, "assignee"),
            "reporter": name(f, "reporter"),
            "priority": name(f, "priority"),
            "status": name(f, "status"),
            "created": nice_date(f.get("created")),
            "url": f"{base_url}/browse/{issue['key']}",
        })
    if keys:   # show typed IDs in the order the user typed them
        rows.sort(key=lambda r: keys.index(r["key"]) if r["key"] in keys else len(keys))
    return jql, rows


# ---------------------------------------------------------------------------
# Artifacts on disk
# ---------------------------------------------------------------------------
def write_artifacts(key, summary, outputs):
    """Write the three markdown deliverables under outputs/<KEY>/ and return them."""
    folder = OUT_DIR / key
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    files = {}
    for name, filename, task_output in zip(ARTIFACTS, ARTIFACTS.values(), outputs):
        header = (
            f"# {ARTIFACT_TITLES[name]} - {key}: {summary}\n\n"
            f"_Generated {stamp} by the QA Pipeline (4 agents)._\n\n---\n\n"
        )
        content = header + (task_output.raw or "").strip() + "\n"
        (folder / filename).write_text(content, encoding="utf-8")
        files[name] = content
    (folder / "meta.json").write_text(
        json.dumps({"key": key, "summary": summary, "generated": stamp}, indent=2),
        encoding="utf-8",
    )
    return files


def read_artifacts(key):
    """Load a previously generated ticket from disk (None when nothing is there)."""
    folder = OUT_DIR / key
    if not folder.is_dir():
        return None
    files = {
        name: (folder / filename).read_text(encoding="utf-8")
        for name, filename in ARTIFACTS.items()
        if (folder / filename).is_file()
    }
    if not files:
        return None
    summary = key
    meta = folder / "meta.json"
    if meta.is_file():
        try:
            summary = json.loads(meta.read_text(encoding="utf-8")).get("summary") or key
        except (ValueError, OSError):
            pass
    return summary, files


# ---------------------------------------------------------------------------
# Pipeline queue: one crew run at a time, cached per key for this session
# ---------------------------------------------------------------------------
def run_pipeline(key):
    summary, ticket_text = fetch_jira_ticket(key)
    result = crew.kickoff(inputs={"key": key, "ticket_text": ticket_text})
    # tasks_output is [requirements brief, test plan, test cases, playwright];
    # the brief is an intermediate input, not a deliverable.
    artifact_outputs = result.tasks_output[-len(ARTIFACTS):]
    return summary, write_artifacts(key, summary, artifact_outputs)


def pipeline_worker():
    while True:
        key = PIPELINE_QUEUE.get()
        job = PIPELINES[key]
        job.update(status="running", started=time.time())
        try:
            job["summary"], job["files"] = run_pipeline(key)
            job["status"] = "done"
        except SystemExit as e:          # fetch_jira_ticket uses SystemExit for clean errors
            job.update(status="error", error=str(e))
        except Exception as e:
            job.update(status="error", error=f"{type(e).__name__}: {e}")
        finally:
            job["finished"] = time.time()


def enqueue(row):
    job = PIPELINES.get(row["key"])
    if job and job["status"] != "error":     # already queued, running or done: reuse it
        return
    PIPELINES[row["key"]] = {"status": "queued", "summary": row["summary"]}
    PIPELINE_QUEUE.put(row["key"])


def pipeline_state(key, full=False):
    job = PIPELINES.get(key)
    if not job:
        if not full:
            return None
        saved = read_artifacts(key)
        if not saved:
            return None
        summary, files = saved
        return {"status": "done", "elapsed": 0, "summary": summary, "files": files}
    started = job.get("started")
    elapsed = round((job.get("finished") or time.time()) - started) if started else 0
    state = {"status": job["status"], "elapsed": elapsed, "error": job.get("error")}
    if full:
        state.update(key=key, summary=job.get("summary"), files=job.get("files"))
    return state


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
STYLE = """
  body { font: 14px -apple-system, system-ui, sans-serif; margin: 24px 32px; color: #172b4d; }
  h1 { font-size: 24px; margin: 0 0 16px; }
  a { color: #0c66e4; }
  form { display: flex; gap: 8px; }
  #q { flex: 1; padding: 8px 10px; font: 13px ui-monospace, Menlo, monospace;
       border: 2px solid #0c66e4; border-radius: 4px; }
  button { padding: 8px 14px; border: 0; border-radius: 4px; background: #0c66e4; color: #fff;
           font: inherit; cursor: pointer; }
  button:disabled { opacity: .6; cursor: wait; }
  button.ghost { background: #fff; color: #0c66e4; border: 1px solid #dcdfe4; }
  .muted { color: #8590a2; }
  #msg { margin: 10px 0; color: #44546f; }
  .err { color: #c9372c; }
  table { width: 100%; border-collapse: collapse; border: 1px solid #dcdfe4; }
  th, td { padding: 10px 12px; border-bottom: 1px solid #dcdfe4; text-align: left; white-space: nowrap; }
  th { font-weight: 600; color: #44546f; background: #f7f8f9; }
  td.work { max-width: 420px; overflow: hidden; text-overflow: ellipsis; }
  .pill { border: 1px solid #dcdfe4; border-radius: 3px; padding: 2px 6px; font-size: 12px; }
  pre { white-space: pre-wrap; font: 13px ui-monospace, Menlo, monospace; background: #f7f8f9;
        border: 1px solid #dcdfe4; border-radius: 4px; padding: 16px; }
  .tabs { display: flex; gap: 4px; margin: 16px 0 8px; }
  .tabs button { background: #fff; color: #44546f; border: 1px solid #dcdfe4; border-bottom: 0;
                 border-radius: 4px 4px 0 0; }
  .tabs button.on { background: #0c66e4; color: #fff; border-color: #0c66e4; }
  .tools { display: flex; gap: 8px; align-items: center; margin-bottom: 8px; }
  .tools a { padding: 6px 12px; border: 1px solid #dcdfe4; border-radius: 4px; text-decoration: none; }
"""

LIST_PAGE = """<!doctype html>
<meta charset="utf-8">
<title>QA Pipeline</title>
<style>__STYLE__</style>
<h1>QA Pipeline &mdash; Jira &rarr; Test Plan &rarr; Test Cases &rarr; Playwright</h1>
<form id="f">
  <input id="q" placeholder='KAN-10    or    KAN-10, KAN-9    or    project = KAN AND status = "To Do"' autofocus>
  <button id="go">Generate</button>
</form>
<div id="msg">Single Jira ID, comma-separated IDs, or JQL. Every result runs the 4-agent pipeline
(sequential, roughly 1-2 minutes per ticket).</div>
<table id="t" hidden>
  <thead><tr><th>Work</th><th>Assignee</th><th>Reporter</th><th>Priority</th>
    <th>Status</th><th>Created</th><th>Pipeline</th></tr></thead>
  <tbody id="rows"></tbody>
</table>
<script>
const $ = id => document.getElementById(id);
let rows = [], timer;

$("f").onsubmit = e => { e.preventDefault(); search($("q").value.trim()); };

async function search(q) {
  if (!q) return;
  history.replaceState(null, "", "?q=" + encodeURIComponent(q));
  $("go").disabled = true; $("msg").textContent = "Searching Jira...";
  const r = await fetch("/api/search", {method: "POST", body: JSON.stringify({query: q})});
  const d = await r.json();
  $("go").disabled = false;
  if (!r.ok) { $("msg").replaceChildren(err(d.error)); $("t").hidden = true; return; }
  rows = d.rows;
  $("msg").textContent = rows.length
    ? `${rows.length} work items queued - generating test plan, test cases and Playwright spec one ticket at a time.`
    : "No work items match.";
  render(); poll();
}

function td(text) { const c = document.createElement("td"); c.textContent = text; return c; }
function err(text) { const s = document.createElement("span"); s.className = "err"; s.textContent = text; return s; }

function render() {
  $("rows").replaceChildren(...rows.map(r => {
    const tr = document.createElement("tr");
    const work = td(" " + r.summary); work.className = "work"; work.title = r.summary;
    const a = document.createElement("a"); a.href = r.url; a.target = "_blank"; a.textContent = r.key;
    work.prepend(a);
    const status = td(""); const pill = document.createElement("span");
    pill.className = "pill"; pill.textContent = r.status; status.append(pill);
    const pipe = td(""); pipe.id = "pl-" + r.key;
    tr.append(work, td(r.assignee), td(r.reporter), td(r.priority), status, td(r.created), pipe);
    return tr;
  }));
  $("t").hidden = !rows.length;
  paint();
}

function paint() {
  for (const r of rows) {
    const cell = $("pl-" + r.key), s = r.pipeline;
    cell.replaceChildren();
    if (!s) { cell.innerHTML = '<span class="muted">-</span>'; continue; }
    if (s.status === "queued") { cell.innerHTML = '<span class="muted">Queued</span>'; continue; }
    if (s.status === "running") { cell.textContent = `Generating... ${s.elapsed}s`; continue; }
    const a = document.createElement("a");
    a.href = "/artifacts/" + r.key;
    a.textContent = s.status === "done" ? "View artifacts" : "Failed";
    if (s.status === "error") { a.className = "err"; a.title = s.error; }
    cell.append(a);
  }
}

function poll() {
  clearTimeout(timer);
  const keys = rows.filter(r => r.pipeline && ["queued", "running"].includes(r.pipeline.status)).map(r => r.key);
  if (!keys.length) return;
  timer = setTimeout(async () => {
    const d = await (await fetch("/api/pipeline?keys=" + keys.join(","))).json();
    for (const r of rows) if (d[r.key]) r.pipeline = d[r.key];
    paint(); poll();
  }, 2000);
}

const q0 = new URLSearchParams(location.search).get("q");
$("q").value = q0 || "";
if (q0) search(q0);
</script>
"""

DETAIL_PAGE = """<!doctype html>
<meta charset="utf-8">
<title>__KEY__ artifacts</title>
<style>__STYLE__</style>
<p><a href="/" onclick="if (history.length > 1) { history.back(); return false; }">&larr; All work</a></p>
<h1 id="h">__KEY__</h1>
<div class="tools">
  <span id="msg" class="muted">Loading...</span>
  <button id="rerun" class="ghost" hidden>Re-run pipeline</button>
</div>
<div id="tabs" class="tabs" hidden>
  <button data-name="test_plan">Test Plan</button>
  <button data-name="test_cases">Test Cases</button>
  <button data-name="playwright_tests">Playwright</button>
</div>
<div id="view" hidden>
  <div class="tools">
    <button id="copy">Copy</button>
    <a id="dl" href="#" download>Download</a>
  </div>
  <pre id="out"></pre>
</div>
<script>
const KEY = "__KEY__", $ = id => document.getElementById(id);
const FILES = { test_plan: "test_plan.md", test_cases: "test_cases.md", playwright_tests: "playwright_tests.md" };
let data = null, current = "test_plan", timer;

function show(name) {
  current = name;
  for (const b of document.querySelectorAll(".tabs button")) b.classList.toggle("on", b.dataset.name === name);
  $("out").textContent = (data.files && data.files[name]) || "Not generated.";
  $("dl").href = "/files/" + KEY + "/" + FILES[name];
}

async function load() {
  const r = await fetch("/api/pipeline/" + KEY);
  if (r.status === 404) {
    $("msg").textContent = KEY + " has no artifacts yet. Search and queue it on the previous page.";
    $("rerun").hidden = true;
    return;
  }
  const j = await r.json();
  if (j.summary) $("h").textContent = KEY + ": " + j.summary;
  $("rerun").hidden = false;
  $("rerun").disabled = ["queued", "running"].includes(j.status);
  if (j.status === "queued") { $("msg").textContent = "Queued behind another ticket..."; return setTimeout(load, 2000); }
  if (j.status === "running") { $("msg").textContent = `4 agents generating artifacts... ${j.elapsed}s`; return setTimeout(load, 2000); }
  if (j.status === "error") { $("msg").className = "err"; $("msg").textContent = "Pipeline failed: " + j.error; $("tabs").hidden = $("view").hidden = true; return; }
  data = j;
  $("msg").className = "muted";
  $("msg").textContent = j.elapsed ? `Generated in ${j.elapsed}s by 4 agents.` : "Loaded from outputs/ on disk.";
  $("tabs").hidden = $("view").hidden = false;
  show(current);
}

$("rerun").onclick = async () => {
  $("rerun").disabled = true;
  $("msg").className = "muted";
  $("msg").textContent = "Queued to re-run...";
  await fetch("/api/rerun", {method: "POST", body: JSON.stringify({key: KEY})});
  $("tabs").hidden = $("view").hidden = true;
  load();
};
for (const b of document.querySelectorAll(".tabs button")) b.onclick = () => show(b.dataset.name);
$("copy").onclick = async () => {
  await navigator.clipboard.writeText($("out").textContent);
  $("copy").textContent = "Copied"; setTimeout(() => $("copy").textContent = "Copy", 1200);
};
load(true);
</script>
"""


class PipelineHandler(BaseHTTPRequestHandler):
    def _send(self, code, body, content_type="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _html(self, page, key=""):
        return self._send(200, page.replace("__STYLE__", STYLE).replace("__KEY__", key), "text/html; charset=utf-8")

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path

        if path == "/":
            return self._html(LIST_PAGE)

        if path.startswith("/artifacts/"):
            key = unquote(path.rsplit("/", 1)[-1]).upper()
            if not KEY_RE.fullmatch(key):
                return self._send(404, "Not a Jira key", "text/plain")
            return self._html(DETAIL_PAGE, key)

        if path.startswith("/files/"):
            parts = [unquote(p) for p in path.split("/") if p]
            if len(parts) != 3:
                return self._send(404, {"error": "Not found"})
            _, key, name = parts
            if not KEY_RE.fullmatch(key.upper()) or name not in ARTIFACTS.values():
                return self._send(404, {"error": "Not found"})
            file_path = (OUT_DIR / key.upper() / name).resolve()
            if OUT_DIR.resolve() not in file_path.parents or not file_path.is_file():
                return self._send(404, {"error": "Not found"})
            data = file_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)

        if path == "/api/pipeline":
            keys = parse_qs(url.query).get("keys", [""])[0].split(",")
            states = {}
            for raw_key in keys:
                key = raw_key.strip().upper()
                state = pipeline_state(key) if key else None
                if state:
                    states[key] = state
            return self._send(200, states)

        if path.startswith("/api/pipeline/"):
            key = unquote(path.rsplit("/", 1)[-1]).upper()
            state = pipeline_state(key, full=True)
            return self._send(200, state) if state else self._send(404, {"error": "Not generated"})

        self._send(404, {"error": "Not found"})

    def do_POST(self):
        if self.path not in ("/api/search", "/api/rerun"):
            return self._send(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {"error": "Invalid request body"})

        if self.path == "/api/rerun":
            key = str(body.get("key", "")).strip().upper()
            if not KEY_RE.fullmatch(key):
                return self._send(400, {"error": "Invalid Jira key"})
            if PIPELINES.get(key, {}).get("status") in ("queued", "running"):
                return self._send(409, {"error": f"{key} is already in the queue"})
            saved = read_artifacts(key)
            PIPELINES.pop(key, None)
            PIPELINES[key] = {"status": "queued", "summary": (saved[0] if saved else key)}
            PIPELINE_QUEUE.put(key)
            return self._send(202, {"job": key})

        query = str(body.get("query", ""))
        if not query.strip():
            return self._send(400, {"error": "Enter a JQL query or Jira IDs"})

        try:
            jql, rows = search_jira(query)
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except requests.RequestException as e:
            return self._send(502, {"error": f"Could not reach Jira: {e}"})

        for row in rows:
            enqueue(row)
        for row in rows:
            row["pipeline"] = pipeline_state(row["key"])
        self._send(200, {"jql": jql, "rows": rows, "results": len(rows)})

    def log_message(self, fmt, *args):
        pass  # keep the terminal for CrewAI's verbose agent output


if __name__ == "__main__":
    threading.Thread(target=pipeline_worker, daemon=True).start()
    port = int(os.getenv("QA_UI_PORT", "8002"))
    server = ThreadingHTTPServer(("127.0.0.1", port), PipelineHandler)
    print(f"\n🔍 QA Pipeline UI running at http://127.0.0.1:{port}  (Ctrl+C to stop)\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
