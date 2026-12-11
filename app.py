"""CA Open Data Briefing Agent: a durable CrewAI agent on Diagrid.

Started from Diagrid's CrewAI quickstart (diagridio/catalyst-quickstarts, agents/crewai,
commit 2db163b, crash_test.py). The attach-on-resend and self-kill patterns come from there.

Each tool call below runs as a Dapr workflow activity through DaprWorkflowAgentRunner, so
Diagrid records its result. After a crash, finished calls are replayed from history and only
the interrupted one runs again. One summarize_dataset call per dataset is the unit of progress.
"""
import asyncio
import json
import pathlib
import re
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import date
from typing import Optional

# Tracing must be set up BEFORE crewai is imported: crewai's own telemetry sets a global
# TracerProvider on import, and the first provider set wins. No-op unless
# OTEL_EXPORTER_OTLP_ENDPOINT is set.
import runtime_env  # noqa: F401  (first: writable HOME on read-only hosts)
import tracing  # noqa: E402

TRACING_ON = tracing.setup()

import router_trace  # noqa: E402

router_trace.install()  # no-op unless OPENAI_BASE_URL is set

import litellm  # noqa: E402
import uvicorn  # noqa: E402
from crewai import Agent, Task  # noqa: E402
from crewai.tools import tool  # noqa: E402
from dapr.ext.workflow import DaprWorkflowClient  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from litellm import completion  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from diagrid.agent.crewai import DaprWorkflowAgentRunner  # noqa: E402

import data_ca  # noqa: E402
import graph  # noqa: E402

# BRIEFING_MODEL wins over OPENAI_MODEL: some hosts inject their own OPENAI_MODEL.
MODEL = os.environ.get("BRIEFING_MODEL") or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
MAX_TOKENS_SCALE = max(1, int(os.environ.get("MAX_TOKENS_SCALE", "1")))
# Behind an OpenAI-compatible router (OPENAI_BASE_URL set, e.g. on Nasiko), send every model
# through litellm's OpenAI provider: a bare "gemini-..." name would otherwise go to Google.
if os.environ.get("OPENAI_BASE_URL") and "/" not in MODEL:
    MODEL = f"openai/{MODEL}"
SUMMARY_DELAY_SECONDS = float(os.environ.get("SUMMARY_DELAY_SECONDS", "0"))
CRASH_WAIT_SECONDS = int(os.environ.get("CRASH_WAIT_SECONDS", "600"))

DEMO_QUESTION = ("How fast is electric vehicle adoption growing in California, and how is the "
                 "state building out fast charging along its highways?")

# Pinned for the demo so every run reads the same six datasets in the same order.
PINNED = [
    ("vehicle-fuel-type-count-by-zip-code", "Vehicle Fuel Type Count by Zip Code"),
    ("awarded-nevi-1-3-stations-july-14-2026", "Awarded NEVI 1-3 Stations (July 14 2026)"),
    ("afdc-ev-charging-stations-within-one-mile-of-an-afc-april-10-2026",
     "AFDC EV Charging Stations within one mile of an AFC (April 10 2026)"),
    ("vehicle-fuel-economy", "Vehicle Fuel Economy"),
    ("clean-transportation-program", "Clean Transportation Program"),
    ("evse-deployment-and-grid-evaluation-edge", "EVSE Deployment and Grid Evaluation (EDGE)"),
]
PINNED_TITLES = dict(PINNED)

# One-line limit per dataset for the brief's "Data limits" list (written in code, see write_brief).
LIMITS = {
    "vehicle-fuel-type-count-by-zip-code":
        "registrations only; no sales, charging, or causes of change.",
    "awarded-nevi-1-3-stations-july-14-2026":
        "one snapshot (July 14, 2026) of NEVI-funded awards only; no chargers outside NEVI and no change over time.",
    "afdc-ev-charging-stations-within-one-mile-of-an-afc-april-10-2026":
        "one snapshot (station data as of March 2026) of stations near designated corridors only; no stations away from corridors and no change over time.",
    "vehicle-fuel-economy":
        "vehicle models through model year 2019; says nothing about adoption.",
    "clean-transportation-program":
        "funding awarded; not chargers in operation.",
    "evse-deployment-and-grid-evaluation-edge":
        "modeled charging loads and forecast grid headroom; not measured demand.",
}

# What each dataset measures, and what it cannot show. Passed to the summary prompt so each
# summary covers only its own dataset's scope. Only the DMV counts can show adoption.
SCOPE = {
    "vehicle-fuel-type-count-by-zip-code": (
        "Actual light-duty vehicle registrations by fuel type in yearly DMV snapshots. This is the "
        "ONLY dataset here that can show EV adoption or its growth over time.",
        "It does not show sales, charging, or why adoption changed."),
    "awarded-nevi-1-3-stations-july-14-2026": (
        "Charging stations awarded federal NEVI funding (rounds 1-3), with each station's status, "
        "county, and highway corridor, as of July 14, 2026.",
        "It does not show EV adoption, chargers outside the NEVI program, or change over time "
        "(it is a single snapshot)."),
    "afdc-ev-charging-stations-within-one-mile-of-an-afc-april-10-2026": (
        "Existing public charging stations within one mile of a designated Alternative Fuel "
        "Corridor (U.S. DOE AFDC data as of March 2026), with Level 2 and DC fast port counts.",
        "It does not show EV adoption, chargers away from corridors, or growth over time "
        "(it is a single snapshot)."),
    "vehicle-fuel-economy": (
        "Fuel economy and specifications of vehicle MODELS sold in the U.S. (one row per model "
        "and model year, through model year 2019).",
        "It cannot show EV adoption, registrations, sales, or anything after model year 2019. "
        "A count of EV models is not a count of EVs on the road."),
    "clean-transportation-program": (
        "Projects funded by the California Energy Commission's Clean Transportation Program, "
        "with funding amounts, project types, and status.",
        "It shows public investment, not chargers in operation or EV adoption."),
    "evse-deployment-and-grid-evaluation-edge": (
        "A planning tool's data: electric grid headroom (utility Grid Needs Assessments, forecast "
        "through 2025) and MODELED hourly EV charging load by traffic zone.",
        "Its loads are modeled estimates, not measured adoption or charger counts."),
}


def log(msg: str) -> None:
    print(f">>> {msg}", flush=True)


# ── Cost metrics ─────────────────────────────────────────────────────────
# Estimated dollars per step, from token counts in the API response. Defaults are gpt-4o-mini
# list prices (USD per 1M tokens): https://developers.openai.com/api/docs/models/gpt-4o-mini
PRICE_IN_PER_M = float(os.environ.get("PRICE_IN_PER_M", "0.15"))
PRICE_OUT_PER_M = float(os.environ.get("PRICE_OUT_PER_M", "0.60"))


def est_cost(prompt_tokens: int, completion_tokens: int) -> float:
    return (prompt_tokens * PRICE_IN_PER_M + completion_tokens * PRICE_OUT_PER_M) / 1_000_000


def log_metrics(step: str, seconds: float, prompt_tokens: int, completion_tokens: int) -> None:
    log(f"METRICS step={step} seconds={seconds:.2f} prompt_tokens={prompt_tokens} "
        f"completion_tokens={completion_tokens} "
        f"est_cost_usd={est_cost(prompt_tokens, completion_tokens):.6f}")


def _agent_turn_metrics(kwargs, response, start_time, end_time) -> None:
    """litellm success callback: logs the agent's own planning turns (made inside Diagrid's
    runner, not by our tools), so the cost of redoing work includes them too."""
    meta = (kwargs.get("litellm_params") or {}).get("metadata") or {}
    if meta.get("source") == "tool":
        return  # tool calls are measured inside the tool, per step
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    log_metrics("agent-turn", (end_time - start_time).total_seconds(),
                usage.prompt_tokens or 0, usage.completion_tokens or 0)


litellm.success_callback = [*litellm.success_callback, _agent_turn_metrics]


def llm(prompt: str, usage: dict, max_tokens: int = 400) -> str:
    """One LLM call from inside a tool; adds its token counts to `usage`."""
    # Reasoning models (e.g. a router's default) spend tokens thinking before they answer:
    # MAX_TOKENS_SCALE raises every cap so the answer isn't cut to nothing.
    # A router that requires a live flow may not recognise a just-arrived request's trace for
    # a moment (seen right after a resume). The CrewAI runner turns a tool exception into an
    # error message for the agent instead of a retry, so retry that error here.
    for attempt in range(6):
        try:
            resp = completion(model=MODEL, messages=[{"role": "user", "content": prompt}],
                              max_tokens=max_tokens * MAX_TOKENS_SCALE, temperature=0.2,
                              metadata={"source": "tool"})
            break
        except Exception as e:  # noqa: BLE001
            if "live flow" not in str(e) or attempt == 5:
                raise
            log(f"LLM router: flow not live yet, retrying in 3 s (attempt {attempt + 1}/5)")
            time.sleep(3)
    if resp.usage:
        usage["prompt"] += resp.usage.prompt_tokens or 0
        usage["completion"] += resp.usage.completion_tokens or 0
    return (resp.choices[0].message.content or "").strip()


# ── Crash trigger ────────────────────────────────────────────────────────
# Dataset number at which this process should kill itself, or None. Set by the request that
# schedules a run, then read AND cleared by summarize_dataset when that dataset starts, so one
# request arms exactly one crash. The restarted process starts at None again, which is what
# stops the resumed dataset from crashing a second time.
_kill_on_dataset: Optional[int] = None


def _crash_now(n: int) -> None:
    log(f"crash: killing this process partway through dataset {n}/{len(PINNED)}, "
        "as asked by kill_on_dataset. It resumes on restart.")
    os._exit(1)  # same hard exit as /crash/kill: no cleanup, like a real crash


# ── Tools (each call becomes a durable, checkpointed activity) ──────────
@tool("find_datasets")
def find_datasets(question: str) -> str:
    """Find the data.ca.gov datasets to review for the question. Call this first, once."""
    log(f"FIND DATASETS: {len(PINNED)} pinned datasets for: {question[:100]}")
    lines = [f"{i}. {ds_id} ({title})" for i, (ds_id, title) in enumerate(PINNED, 1)]
    return ("Review these datasets in this order, calling summarize_dataset once for each id:\n"
            + "\n".join(lines))


@tool("summarize_dataset")
def summarize_dataset(dataset_id: str, question: str, run_id: str) -> str:
    """Read one data.ca.gov dataset (by id) and summarize what it says about the question.
    Call once per dataset id from find_datasets, in order. Pass the run id from the task."""
    with tracing.tracer.start_as_current_span(
            "summarize_dataset", attributes={"run_id": run_id, "dataset_id": dataset_id}):
        return _summarize_dataset(dataset_id, question, run_id)


def _summarize_dataset(dataset_id: str, question: str, run_id: str) -> str:
    global _kill_on_dataset
    ids = [d for d, _ in PINNED]
    n = ids.index(dataset_id) + 1 if dataset_id in ids else 0
    tag = f"DATASET {n}/{len(PINNED)}" if n else "DATASET ?"
    title = PINNED_TITLES.get(dataset_id, dataset_id)
    log(f"{tag} START: {title} (run {run_id})")
    t0, usage = time.monotonic(), {"prompt": 0, "completion": 0}

    armed = n and _kill_on_dataset == n
    if armed:
        _kill_on_dataset = None

    # Read-only fetch: metadata, then SQL totals or the CSV, or metadata only.
    meta = data_ca.profile_dataset(dataset_id)
    scope = SCOPE.get(dataset_id, ("See the dataset description.", "Anything beyond its own records."))
    log(f"{tag} fetched ({meta['kind']}), summarizing with {MODEL}")
    if SUMMARY_DELAY_SECONDS:
        time.sleep(SUMMARY_DELAY_SECONDS)
    if armed:
        _crash_now(n)  # partway through: data fetched, summary not written yet

    summary = llm(
        f"Today is {date.today():%B %d, %Y}. All dates in the facts are in the past and "
        "all counts are actual records, not projections.\n"
        "You are briefing a reader on this question about California:\n"
        f"{question}\n\nHere are facts from one public dataset on data.ca.gov:\n"
        f"{meta['facts']}\n\n"
        f"What this dataset measures: {scope[0]}\nWhat it cannot show: {scope[1]}\n\n"
        "In 3 to 5 sentences, say what this dataset shows that is relevant to the question. "
        "Cover only what this dataset measures. Use specific numbers and dates exactly as "
        "given in the facts; never add, subtract, or estimate numbers, and when the facts give "
        "a complete breakdown, list every category. When the facts give an overall total "
        "(for example 'all light-duty'), state that total. Keep every unit exactly as the facts "
        "label it (ports are ports, stations are stations; never call ports chargers or "
        "stations). Do not claim trends, growth, or causes "
        "the data cannot show. End with one sentence on what this dataset does not cover.",
        usage)
    # Graph write at the END of the step, MERGE only (see graph.py): if this step is
    # interrupted and re-run, the second write lands on the same nodes. No duplicates.
    graph.record_dataset(run_id, dataset_id, meta["title"], meta["publisher"], n, summary)
    log(f"{tag} COMPLETE: {title} (saved to graph)")
    log_metrics(f"dataset-{n}", time.monotonic() - t0, usage["prompt"], usage["completion"])
    return (f"[{dataset_id}] {meta['title']} ({meta['publisher']}; {meta['kind']}; "
            f"{meta['url']})\n{summary}")


_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> set[str]:
    return {m.replace(",", "").rstrip(".") for m in _NUM.findall(text)}


def _check_brief(body: str, allowed_text: str) -> str:
    """Enforce in code what the prompt asks for: keep the answer paragraph and the bullets,
    drop anything after the last bullet (the limits list is added in code), and drop any
    bullet that contains a number found in none of the summaries (a derived figure)."""
    allowed = _numbers(allowed_text)
    kept, in_bullets = [], False
    for line in body.strip().splitlines():
        is_bullet = line.lstrip().startswith(("- ", "* ", "• "))
        if is_bullet:
            in_bullets = True
        elif in_bullets and line.strip():
            break  # first non-bullet text after the list: the brief ends with the bullets
        unknown = _numbers(line) - allowed
        if is_bullet and unknown:
            log(f"WRITE BRIEF dropped a bullet with numbers not in any summary: {sorted(unknown)}")
            continue
        if unknown:
            log(f"WRITE BRIEF warning: answer paragraph has numbers not in any summary: {sorted(unknown)}")
        kept.append(line)
    return "\n".join(kept).strip()


@tool("write_brief", result_as_answer=True)
def write_brief(question: str, summaries: str) -> str:
    """Write the final brief from all dataset summaries. Call once, last, passing every
    summary returned by summarize_dataset (including its [dataset-id] header line)."""
    log("WRITE BRIEF START")
    t0, usage = time.monotonic(), {"prompt": 0, "completion": 0}
    body = llm(
        f"Today is {date.today():%B %d, %Y}. Every figure below is actual data, not a projection.\n"
        f"Write a short evidence-based brief answering this question:\n{question}\n\n"
        f"Use only these dataset summaries:\n{summaries}\n\n"
        "Format: a one-paragraph answer, then 4 to 6 bullet points with specific numbers, each "
        "ending with the dataset title in parentheses. When a summary gives a complete "
        "breakdown (for example every NEVI station status), include every category in the "
        "bullet. Keep every unit exactly as the summary states it (ports are ports, stations "
        "are stations; never call ports chargers). "
        "The opening paragraph must state only what the data shows: no claims about causes, "
        "motives, attitudes, or reasons (for example, never write that a rise 'reflects growing "
        "acceptance among consumers'), and no claims the summaries do not make. "
        "Copy every number and date exactly from the summaries; never add, subtract, total, "
        "or derive a number (no percent changes or growth rates unless a summary states one), "
        "and leave out any figure the summaries do not state. For the AFDC dataset write "
        "'<N> DC fast charging ports at <M> stations' using its numbers. "
        "Do NOT write any sentence about what the data does not cover or its limits; a "
        "per-dataset limits list is added after your text. "
        "Never combine a total from one category with a count from another. "
        "Claims about EV adoption or its growth may come ONLY from Vehicle Fuel Type Count by "
        "Zip Code; never attribute adoption to the other datasets. Keep each bullet to what "
        "its own dataset measures. "
        "Do not add a sources list.", usage, max_tokens=900)
    body = _check_brief(body, summaries + question + " ".join(PINNED_TITLES.values()))
    sources = [f"- {title}: https://data.ca.gov/dataset/{ds_id}"
               for ds_id, title in PINNED if ds_id in summaries]
    # Limits are written in code, one line per dataset and attributed to it, so the brief can
    # never claim "the data" lacks something another dataset covers (the LLM merged them).
    limits = [f"- {title}: {LIMITS[ds_id]}"
              for ds_id, title in PINNED if ds_id in summaries and ds_id in LIMITS]
    log(f"WRITE BRIEF COMPLETE ({len(sources)} sources)")
    log_metrics("write-brief", time.monotonic() - t0, usage["prompt"], usage["completion"])
    return (body + "\n\nData limits (by dataset):\n" + "\n".join(limits)
            + "\n\nSources (data.ca.gov):\n" + "\n".join(sources))


# ── Agent ────────────────────────────────────────────────────────────────
agent = Agent(
    role="California Open Data Analyst",
    goal="Answer a question about California with a short brief sourced from data.ca.gov",
    backstory="""You follow a fixed procedure and never skip, repeat, or reorder steps:
    1. Call find_datasets once with the question.
    2. Call summarize_dataset once for EACH dataset id it returns, in the order given,
       passing the dataset id, the question, and the run id from the task exactly as
       written. One dataset per call.
    3. Call write_brief once with the question and ALL the summaries, copied in full.""",
    tools=[find_datasets, summarize_dataset, write_brief],
    llm=MODEL,
    verbose=True,
)

runner = DaprWorkflowAgentRunner(name="ca-briefing-agent", agent=agent, max_iterations=20)

# Waits on a run by its instance ID, which lets a re-sent request attach to the run started
# before a crash instead of starting a second one (as in the starter's crash_test.py).
workflow_client = DaprWorkflowClient()


@asynccontextmanager
async def lifespan(app: FastAPI):
    runner.start()
    await asyncio.sleep(1)
    print(f"Runner started (model {MODEL}), ready to accept requests", flush=True)
    names = sorted(k for k in os.environ
                   if re.match(r"(OPENAI|LITELLM|NASIKO|DAPR|OTEL|LLM)", k, re.I))
    print(f"Env vars present (names only): {', '.join(names) or 'none'}", flush=True)
    yield
    runner.shutdown()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def read_root():
    return {"message": "Health check passed. Everything is running smoothly!"}


class RunRequest(BaseModel):
    id: Optional[str] = None
    question: str = DEMO_QUESTION
    # Optional: the process kills itself partway through this dataset number (1 to 6).
    kill_on_dataset: Optional[int] = None


def respond(instance_id, result=None, message=None, status_code: int = 200):
    return JSONResponse(status_code=status_code,
                        content={"id": instance_id, "result": result, "message": message})


# POST /crash/run  {"id": "brief-ev-1", "question": "...", "kill_on_dataset": 4}
# Starts a run under the given ID, or attaches if that ID already exists, then blocks until
# it finishes. Returns 200 with the brief, or 202 if the wait budget elapses first.
@app.post("/crash/run")
async def crash_run(req: RunRequest):
    if not req.id or not req.id.strip():
        return respond(req.id, message="id is required", status_code=400)
    code, result, message = await run_or_attach(req, CRASH_WAIT_SECONDS)
    return respond(req.id, result=result, message=message, status_code=code)


async def run_or_attach(req: RunRequest, wait_seconds: int):
    """Start a run under req.id, or attach if that ID already exists, then wait for it.
    Returns (status_code, brief, message): 200 done, 202 still running, 500 failed."""
    global _kill_on_dataset
    try:
        existing = await asyncio.to_thread(workflow_client.get_workflow_state, req.id)
        if existing is None:
            log(f"Starting run {req.id}"
                + (f" (will crash partway through dataset {req.kill_on_dataset})"
                   if req.kill_on_dataset else ""))
            task = Task(
                description=f"Run id: {req.id}\nQuestion: {req.question}",
                expected_output="A short brief answering the question, with sources.",
                agent=agent,
            )
            stream = runner.run_async(task=task, session_id=req.id, workflow_id=req.id)
            await anext(stream)
            await stream.aclose()
            # Recorded only on the branch that scheduled a run, so an attach can't arm a crash.
            _kill_on_dataset = (req.kill_on_dataset
                                if req.kill_on_dataset and 1 <= req.kill_on_dataset <= len(PINNED)
                                else None)
        else:
            log(f"Attaching to the existing run {req.id} instead of starting a second one")

        state = await asyncio.to_thread(workflow_client.wait_for_workflow_completion, req.id,
                                        timeout_in_seconds=wait_seconds)
    except TimeoutError:
        return 202, None, f"still running as {req.id}; re-send with the same id to attach"
    except Exception as e:
        log(f"Error in run {req.id}: {e}")
        return 500, None, str(e)

    status_str = str(state.runtime_status) if state else ""
    if "COMPLETED" not in status_str:
        return 500, None, f"run {req.id} ended as {status_str}"
    payload = json.loads(state.serialized_output)
    if payload.get("status") != "completed" or payload.get("error"):
        reason = payload.get("error") or payload.get("status")
        log(f"Run {req.id} failed: {reason}")
        return 500, None, f"run {req.id} failed: {reason}"
    log(f"Run {req.id} finished")
    return 200, payload.get("final_response"), None


# ── A2A (for Nasiko) ────────────────────────────────────────────────────────
# JSON-RPC 2.0 "message/send" on POST / and POST /jsonrpc, and the agent card at
# /.well-known/agent-card.json. The message text may carry the same options as /crash/run:
#   "id=nasiko-ev-1 kill_on_dataset=4"            (question defaults to the demo question)
#   "id=nasiko-ev-1 question=How many EV chargers..."
# Without id=, the A2A contextId (else messageId) is the run ID. Re-sending the same id
# attaches to the existing run, exactly like /crash/run.
A2A_WAIT_SECONDS = int(os.environ.get("A2A_WAIT_SECONDS", "240"))
_CARD = pathlib.Path(__file__).with_name("AgentCard.json")


def _parse_a2a_text(text: str, fallback_id: str) -> RunRequest:
    opts = dict(re.findall(r"\b(id|kill_on_dataset)=(\S+)", text))
    q = re.search(r"\bquestion=(.+)", text, re.S)
    # Only an explicit question= replaces the demo question: hosts may prepend their own text
    # (Nasiko adds a "Current date and time: ..." preamble to the message).
    question = q.group(1).strip() if q else DEMO_QUESTION
    kill = opts.get("kill_on_dataset")
    return RunRequest(id=opts.get("id") or fallback_id,
                      question=question or DEMO_QUESTION,
                      kill_on_dataset=int(kill) if kill and kill.isdigit() else None)


def _a2a_task(rpc_id, run_id, context_id, state, text):
    return {"jsonrpc": "2.0", "id": rpc_id, "result": {
        "kind": "task", "id": run_id, "contextId": context_id,
        "status": {"state": state, "message": {
            "kind": "message", "role": "agent", "messageId": f"{run_id}-{state}",
            "parts": [{"kind": "text", "text": text}]}},
        "artifacts": ([{"artifactId": f"{run_id}-brief", "name": "brief",
                        "parts": [{"kind": "text", "text": text}]}] if state == "completed" else []),
    }}


@app.get("/.well-known/agent-card.json")
@app.get("/.well-known/agent.json")
async def agent_card():
    return JSONResponse(json.loads(_CARD.read_text()))


@app.post("/")
@app.post("/jsonrpc")
async def a2a(request: Request):
    body = await request.json()
    rpc_id, method = body.get("id"), body.get("method")
    router_trace.set_traceparent(request.headers.get("traceparent"))
    if method != "message/send":
        return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "error": {
            "code": -32601, "message": f"method not supported: {method}; use message/send"}})
    msg = (body.get("params") or {}).get("message") or {}
    text = " ".join(p.get("text", "") for p in msg.get("parts", []) if isinstance(p, dict)).strip()
    context_id = msg.get("contextId") or msg.get("messageId") or f"a2a-{int(time.time())}"
    req = _parse_a2a_text(text, fallback_id=context_id)
    log(f"A2A message/send: run {req.id} (traceparent "
        f"{'present' if request.headers.get('traceparent') else 'absent'})" + (f", kill_on_dataset {req.kill_on_dataset}"
                                             if req.kill_on_dataset else ""))
    code, result, message = await run_or_attach(req, A2A_WAIT_SECONDS)
    state = {200: "completed", 202: "working"}.get(code, "failed")
    return JSONResponse(_a2a_task(rpc_id, req.id, context_id, state, result or message or ""))


# GET /graph/{run_id}: the datasets this run reviewed, read from the Relate graph with
# Cypher. After a crash and restart, this shows what progress was kept.
@app.get("/graph/{run_id}")
async def graph_for_run(run_id: str):
    rows = await asyncio.to_thread(graph.reviewed, run_id)
    return {"run_id": run_id, "datasets_reviewed": len(rows), "datasets": rows,
            "cypher": graph.REVIEWED.strip()}


# Manual kill switch, a backup for the live demo. Demo scaffolding: unauthenticated, never
# ship this in a real service.
@app.post("/crash/kill")
async def crash_kill():
    log("/crash/kill: killing this process to simulate a worker crash")
    os._exit(1)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("APP_PORT", "8001")))
