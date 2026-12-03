# Define Your QA Team
# # Our task of BugTriageCrew is to 
# prioritize, analyze, find RCA (root cause analysis) 
# for these applications. 
# In short -> Why bug occurs? 

# Daily - MT - 30min for 30 people( target 10-20 Bugs)
# Man hours per month -> 30*30*20 -> 18000/60 ->
# Waste ->  30 hour man , 300$ -> ~ $10000, ~5-10Lac ->

# Sample bug report
bug_report = """
Bug Title: Shopping cart total shows $0.00 after applying discount code
Bug ID: BUG-4521
Reporter: manual_tester_jane
Environment: Production, Chrome 120, Windows 11
Severity (Reporter): High

Steps to Reproduce:
1. Add 3+ items to shopping cart (total > $50)
2. Apply discount code "SAVE20" (20% off)
3. Observe the cart total

Actual Result: Cart total shows $0.00 instead of discounted price
Expected Result: Cart total should show original price minus 20%

Additional Info:
- Happens only when cart has 3+ items
- Works fine with 1-2 items
- Started after last Friday's deployment (v2.4.1)
- No errors in browser console
- API response shows correct discounted amount
"""


""" QA Bug Triage Agents — Each agent is a specialist."""

from crewai import Agent,Task, Crew, Process
from crewai import LLM
from dotenv import load_dotenv
import os
load_dotenv()  
groq_llm = LLM(
    model=f"openai/{os.getenv('GROQ_MODEL')}",
    api_key=os.getenv("GROQ_API_KEY"),
    base_url=os.getenv("GROQ_BASE_URL"),
)

# Agent 1: Bug Triage Analyst
# Agent 2: Root Cause Investigator
# Agent 3: Test Recommendation Agent



# Task 1: Classify the bug
# Task 2: Investigate root cause (uses triage output as context)
# Task 3: Recommend tests (uses both previous outputs)

# How to fetch from the JIRA?
# JIRA API, JIRA MCP (yes)

def fetch_jira_ticket(bug_id):
    pass

# Agent 1: Bug Triage Analyst
bug_analyst = Agent(
    role="Bug Triage Analyst",
    goal="Classify bugs by severity and priority and decide who should fix them",
    backstory="You are a meticulous QA triage lead who has processed thousands of bug "
    "reports. You quickly assess impact, scope and urgency, and you separate true "
    "severity from what the reporter claimed.",
    llm=groq_llm,
    verbose=True,
)
# Agent 2: Root Cause Investigator
root_cause_agent = Agent(
    role="Root Cause Investigator",
    goal="Find the underlying root cause (RCA) of the bug, not just the symptom",
    backstory="You are a senior debugging specialist. You reason from symptoms, "
    "reproduction steps and environment clues to identify the most likely code-level "
    "or system-level root cause and propose a concrete fix.",
    llm=groq_llm,
    verbose=True,
)
# Agent 3: Test Recommendation Agent
test_recommender = Agent(
    role="Test Recommendation Agent",
    goal="Recommend the tests that would have caught this bug and prevent regressions",
    backstory="You are a test architect who turns every escaped defect into targeted "
    "regression tests. You specify unit, integration and end-to-end tests with clear "
    "preconditions and expected results.",
    llm=groq_llm,
    verbose=True,
)

# Task 1: Bug Triage
triage_task = Task(
    description=f"""Triage the following bug report. Classify its severity and priority
    (using P0-P4 and Critical/High/Medium/Low), justify the classification, and identify
    the likely owning team/component.

    Bug Report:
    {bug_report}
    """,
    expected_output="A triage summary with severity, priority, justification, and owning team.",
    agent=bug_analyst,
)

# Task 2: Investigate root cause (uses triage output as context)
root_cause_task = Task(
    description=f"""Using the triage analysis and the bug report below, perform a root
    cause analysis. Explain why the bug occurs, cite the likely faulty component/logic,
    and propose a concrete fix.

    Bug Report:
    {bug_report}
    """,
    expected_output="A root cause analysis with the faulty component, reasoning, and a proposed fix.",
    agent=root_cause_agent,
    context=[triage_task],
)

# Task 3: Recommend Test
test_task = Task(
    description="""Based on the triage and root cause analysis, recommend the regression
    and prevention tests (unit, integration, end-to-end) that would have caught this bug.
    For each test give a name, steps, and expected result.""",
    expected_output="A numbered list of recommended tests with steps and expected results.",
    agent=test_recommender,
    context=[triage_task, root_cause_task],
)


crew = Crew(
    agents=[bug_analyst, root_cause_agent, test_recommender],
    tasks=[triage_task, root_cause_task, test_task],
    process=Process.sequential,
    verbose=True
)

print("🔍 QA Bug Triage Crew — Starting Analysis")
print("=" * 60)

result = crew.kickoff()
print("\n" + "=" * 60)
print("📋 FINAL TRIAGE REPORT")
print("=" * 60)
print(result)