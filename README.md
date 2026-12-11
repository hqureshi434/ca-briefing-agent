# CA Open Data Briefing Agent

A durable AI agent that answers a question about California by reading public datasets from
[data.ca.gov](https://data.ca.gov) one at a time and writing a short, sourced brief. Built at
Durable Agents Hack Day (Dec 11, 2026) with CrewAI, Diagrid, and Relate by Neo4j.

## Problem and result

**Who it's for:** journalists, local government staff, students, and residents who want a quick,
evidence-based answer from public data without digging through portals.

**What it does:** given a question, the agent
1. picks the datasets to read (`find_datasets`),
2. reads and summarizes each one (`summarize_dataset`, once per dataset), using server-side SQL
   totals for large tables and CSV statistics for downloads,
3. writes a brief with specific numbers, a per-dataset "Data limits" list, and a sources list
   (`write_brief`).

**Expected output** for the demo question *"How fast is electric vehicle adoption growing in
California, and how is the state building out fast charging along its highways?"*: a paragraph
answer plus bullets such as "battery-electric light-duty vehicles rose from 225,240 (Oct 2018
snapshot) to 1,754,367 (Dec 2025 snapshot), 0.7% to 5.9% of light-duty vehicles", followed by
links to all six datasets.

**Why durability matters:** a briefing run is long and multi-step. Public APIs time out, LLM calls
hit rate limits, laptops sleep. Without durability, a crash on dataset 5 of 6 throws away four
finished summaries and the money spent on them. Here, finished datasets are kept and only the
interrupted one runs again.

## Diagrid integration

- **Agent code:** [`app.py`](app.py). The CrewAI agent is wrapped in Diagrid's
  `DaprWorkflowAgentRunner`, which runs the agent loop as a Dapr workflow. Every LLM turn and every
  tool call is a separate workflow activity whose result Diagrid records.
- **The step Diagrid recovers:** `summarize_dataset`. Each call (one per dataset) is a checkpoint.
  After a crash, completed calls are replayed from history without running again, and the
  interrupted call runs again from its start.
- **Crash trigger:** `POST /crash/run` accepts `kill_on_dataset: N`; the process kills itself
  (`os._exit(1)`) partway through dataset N, after fetching its data and before writing the summary.
  `POST /crash/kill` is a manual backup.

## Relate by Neo4j

[`graph.py`](graph.py) keeps an embedded, folder-based graph (`briefing.relate/`) of what each run
reviewed:

```
(:Run {id})-[:REVIEWED {state, position}]->(:Dataset {id, title, publisher})-[:HAS_FINDING]->(:Finding {run_id, dataset_id, text})
```

`summarize_dataset` writes to it at the end of each step. `GET /graph/{run_id}` answers "what
progress was kept?" with a Cypher query, alongside the Diagrid console's History tab.

## Retries are safe

- **Data access is read-only.** Every external call only *reads* public data from data.ca.gov,
  so re-running a step cannot create duplicates anywhere.
- **Graph writes are MERGE-only, never CREATE.** An interrupted step re-runs from its start, so its
  graph write may happen twice. MERGE on stable keys makes the second write land on the same nodes:
  `Run` by `id`, `Dataset` by `id`, `REVIEWED` per run and dataset, and `Finding` by
  `{run_id, dataset_id}` with `SET` for the text. (Keying a finding on its text would duplicate it,
  because a retried step calls the LLM again and gets different wording.)
- **Writes persist even without commit.** In testing with relate-db 1.6.0, an uncommitted write
  survived a hard kill. So idempotency comes from MERGE, not from rollback.
- Per-run state lives on the `REVIEWED` relationship, because `Dataset` nodes are shared across runs.

## Run and recovery

**Prerequisites:** macOS or Linux, Python 3.13, [uv](https://docs.astral.sh/uv/), the
[Diagrid CLI](https://docs.diagrid.io/getting-started/install-cli) and a Diagrid account, and an
OpenAI API key. No account is needed for data.ca.gov or Relate.

```bash
uv sync
export OPENAI_API_KEY=...          # never commit it
export OPENAI_MODEL=gpt-4o-mini    # optional, see "Model" below

diagrid login
diagrid project create ca-briefing --deploy-managed-kv --deploy-managed-pubsub --wait --use
diagrid agent create ca-briefing-agent --wait

uv run diagrid dev run -f dev-briefing.yaml --approve
```

Wait for `Uvicorn running on http://0.0.0.0:8001`, then 5 to 10 seconds more.

**1. Start a run and crash it** (use a new run ID every time; a reused ID attaches to the old run):

```bash
curl -X POST http://localhost:8001/crash/run -H "Content-Type: application/json" \
  -d '{"id": "brief-ev-10", "kill_on_dataset": 4}'
```

The app log shows `DATASET 1/6 START` / `COMPLETE` through dataset 3, then `DATASET 4/6 START`,
then `crash: killing this process partway through dataset 4/6`. The request ends with a connection
reset, which is what a real crash looks like.

**2. Restart** with the same command. Nothing else is needed:

```bash
uv run diagrid dev run -f dev-briefing.yaml --approve
```

The run resumes on its own: `DATASET 4/6 START` appears again, then datasets 5 and 6 and the brief.
`DATASET 1/6`, `2/6`, and `3/6` do **not** appear again.

**3. Collect the result and inspect progress** with the same run ID:

```bash
curl -X POST http://localhost:8001/crash/run -H "Content-Type: application/json" -d '{"id": "brief-ev-10"}'
curl http://localhost:8001/graph/brief-ev-10
```

The first call logs `Attaching to the existing run brief-ev-10` and returns the brief. The same run
ID appears in the Diagrid console under Workflows (`ca-briefing-agent` / `brief-ev-10`); its History
tab lists the run's recorded activities from before and after the crash.

## What a crash costs

**The cost of a crash is mostly time and reliability, not dollars.** Without durability, a crash
throws away every finished step: the run starts over, the person waits again, and a long run that
keeps hitting timeouts or rate limits may never finish at all. With Diagrid, finished steps are
replayed from recorded history, so the repeated work is zero and only the interrupted step runs
again. The longer the run, the more this matters.

### Measured: the 6-dataset demo brief

One full run (`brief-ev-4`, Dec 11, 2026, `gpt-4o-mini`, no crash). Every LLM step logs a `METRICS`
line with wall-clock seconds and the prompt and completion token counts from the API response. The
agent's own planning turns, which happen inside Diagrid's runner, are measured through a litellm
callback. Dollar figures are **estimates**: measured tokens × OpenAI's list price for gpt-4o-mini,
$0.15 per 1M input tokens and $0.60 per 1M output tokens
([source](https://developers.openai.com/api/docs/models/gpt-4o-mini)).

| Step | Seconds | Input tokens | Output tokens | Est. cost (USD) |
| --- | ---: | ---: | ---: | ---: |
| Agent turn 1 (calls `find_datasets`) | 1.95 | 616 | 37 | 0.000115 |
| Agent turn 2 (plans the six dataset calls) | 4.51 | 824 | 391 | 0.000358 |
| Dataset 1: Vehicle Fuel Type Count by Zip Code | 8.93 | 734 | 157 | 0.000204 |
| Dataset 2: Awarded NEVI 1-3 Stations | 7.29 | 851 | 153 | 0.000219 |
| Dataset 3: AFDC EV Charging Stations near AFCs | 4.00 | 713 | 131 | 0.000186 |
| Dataset 4: Vehicle Fuel Economy | 2.99 | 397 | 121 | 0.000132 |
| Dataset 5: Clean Transportation Program | 6.28 | 1,062 | 137 | 0.000241 |
| Dataset 6: EVSE Deployment and Grid Evaluation | 4.89 | 958 | 147 | 0.000232 |
| Agent turn 3 (calls `write_brief`) | 11.99 | 2,400 | 1,224 | 0.001094 |
| `write_brief` | 6.51 | 1,290 | 454 | 0.000466 |
| **Full run (LLM steps)** | **59.34** | **9,845** | **2,952** | **0.003247** |

The whole request took 66 seconds end to end (measured), including data fetching and workflow
overhead outside the LLM steps.

**A crash on dataset 5 (measured numbers).** Without durability, everything finished before
dataset 5 runs again: agent turns 1 and 2 plus datasets 1 to 4. **That is 29.67 seconds, 5,125
tokens, and about $0.0012 (estimated) of repeated work.** With Diagrid it is zero. In both cases the
interrupted step itself (dataset 5) runs again from its start.

### Estimated: a 100-dataset statewide brief

**These are estimates, not measurements.** They scale the measured per-dataset average from the
run above (6 dataset steps: 34.38 s, 5,561 tokens, $0.001214 in total, so **5.73 s, 927 tokens, and
$0.000202 per dataset**) linearly to 100 datasets. They count dataset steps only; agent planning
turns and the final brief would add more.

| Scenario (estimated) | Time | Tokens | Model cost |
| --- | ---: | ---: | ---: |
| All 100 dataset steps | ~573 s (9.6 min) | ~92,700 | ~$0.020 |
| Crash on dataset 50, no durability: redo datasets 1 to 49 | ~281 s (4.7 min) | ~45,400 | ~$0.010 |
| Crash on dataset 100, no durability: redo datasets 1 to 99 | ~567 s (9.5 min) | ~91,800 | ~$0.020 |
| Same crashes with Diagrid | 0 s repeated | 0 repeated | $0 repeated |

**Larger models cost proportionally more.** The token counts stay the same for a given brief, so the
dollar figures scale with the model's price per token: a model priced 10× higher per token makes
every dollar figure above 10× higher. Time grows too, since larger models are usually slower per
token.

### Scenario: an analyst's day

An analyst runs 50 briefs a day and 5% crash, so about 2.5 crashes a day. Assuming each crash lands
on dataset 5 (the crash rate and position are assumptions; the per-crash numbers are the measured
ones above), the repeated work without durability is 2.5 × 29.67 s ≈ **74 seconds**, 2.5 × 5,125 ≈
**12,800 tokens**, and 2.5 × $0.0012 ≈ **$0.003** (estimated) a day. With Diagrid it is zero.

## Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `OPENAI_API_KEY` | OpenAI key (environment only, never committed) | none |
| `OPENAI_MODEL` | Model for the agent, the summaries, and the brief | `gpt-4o-mini` |
| `SUMMARY_DELAY_SECONDS` | Optional pause inside each summary, to widen the crash window | `0` |
| `CRASH_WAIT_SECONDS` | How long `POST /crash/run` waits before answering 202 | `600` |
| `BRIEFING_DB` | Folder for the Relate graph | `briefing.relate` |
| `PRICE_IN_PER_M`, `PRICE_OUT_PER_M` | USD per 1M input and output tokens, for the cost estimates in `METRICS` lines | `0.15`, `0.60` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Turns on OpenTelemetry tracing (see below). Unset means no tracing | unset |
| `OTEL_EXPORTER_OTLP_HEADERS` | Auth headers for the OTLP endpoint, e.g. `authorization=Bearer ...` | unset |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` or `grpc` | `http/protobuf` |

## Tracing (optional, OpenTelemetry)

Tracing is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set (`tracing.py`). When it is set, the app
sends spans to that OTLP endpoint (for example Nasiko) using the standard `OTEL_EXPORTER_OTLP_*`
variables, and turns on the CrewAI and OpenAI instrumentors. Each `summarize_dataset` call gets its
own span with `run_id` and `dataset_id` attributes, so before-and-after traces of a crashed run can
be compared per dataset. The app logs only whether headers are set, never their values.

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=...          # from your tracing backend
export OTEL_EXPORTER_OTLP_HEADERS=...           # auth header, set in your own shell
uv run diagrid dev run -f dev-briefing.yaml --approve   # log shows ">>> Tracing ON: ..."
```

## How the brief stays accurate

- Counts that are easy to get wrong are computed in code and passed to the model as facts: the
  NEVI status breakdown (it sums to 114), the AFDC station and port counts (from the layer's field
  definitions: `dc_count` is "Number of DCFC Ports", so 13,636 DC fast charging **ports** at 1,978
  **stations**), and the DMV totals per snapshot.
- Each summary covers only what its dataset measures and ends with what it does not cover. Claims
  about EV adoption come only from the DMV counts.
- `write_brief` checks the model's text in code: any bullet with a number that appears in none of
  the summaries (a derived figure, like a percent change) is dropped and logged, and the "Data
  limits" list is written in code, one line per dataset, so the brief can't claim the data lacks
  something another dataset reports.

## Model

The model is read from `OPENAI_MODEL` (default `gpt-4o-mini`). `gpt-4o-mini` is deprecated, with an
API shutdown on Jan 14, 2027; its replacement is `gpt-6-luna`. If you run this after that date, set
`OPENAI_MODEL=gpt-6-luna`.

## Data notes

- The six demo datasets are pinned in `app.py` so every demo run is predictable.
- Large tables (DMV, about 600K rows per snapshot) are summarized with `datastore_search_sql` on the
  server; the agent never downloads them. DMV snapshots are labeled by their actual dates (the
  "2019" snapshot is dated 2018-10-01).
- ArcGIS-hosted CSVs are downloaded with a plain GET, following redirects, with retries on an
  HTTP 202 "still generating" response or an empty reply.
- If a dataset can't be read, the agent summarizes it from metadata only and says so.
- The charging datasets cover highway corridors and funded stations, not every public charger.

## Deploying to Nasiko (branch `nasiko-deploy`)

The same agent also runs on [Nasiko](https://nasiko.com) as an A2A agent, with Diagrid Catalyst
still providing durable execution. Tested on Nasiko's free cluster (CLI 0.3.0).

**What it adds:** `POST /` and `POST /jsonrpc` speak A2A `message/send`; the agent card is
served at `/.well-known/agent-card.json` (`AgentCard.json`). The message text takes the same
options as `/crash/run`: `id=<run id>`, `kill_on_dataset=<1-6>`, `question=<text>`.
Re-sending the same `id` attaches to the existing run.

**Connecting to Catalyst without `diagrid dev run`:** the worker connects out to Catalyst
using three env vars, set as Nasiko agent secrets (never in the image or this repo):
`DAPR_GRPC_ENDPOINT`, `DAPR_HTTP_ENDPOINT` (the project's endpoints, from
`diagrid project get <project> -o json`) and `DAPR_API_TOKEN` (the app ID's `status.apiToken`
from `diagrid appid get <app-id> -o json`). Use a separate Diagrid agent for the deployment, so
it doesn't compete with a local `diagrid dev run` for workflow steps.

```bash
nasiko secrets set DAPR_API_TOKEN "$(diagrid appid get <app-id> --project <project> -o json | jq -r .status.apiToken)" --agent <agent>
nasiko secrets set DAPR_GRPC_ENDPOINT "$(diagrid project get <project> -o json | jq -r .status.endpoints.grpc.url)" --agent <agent>
nasiko secrets set DAPR_HTTP_ENDPOINT "$(diagrid project get <project> -o json | jq -r .status.endpoints.http.url)" --agent <agent>
nasiko upload <source.zip> --name <agent> -e BRIEFING_OTEL=off -e BRIEFING_MODEL=gpt-4o-mini
```

Upload a zip of tracked files only (`git archive --format=zip -o src.zip HEAD`); the default
auto-zip includes `.venv/` and local data.

**Crash test (passed, run `nasiko-ev-2`):** `nasiko chat -a <agent> "id=nasiko-ev-2 kill_on_dataset=4"`
kills the container partway through dataset 4; Nasiko restarts it on its own (about 30 s);
the resumed run waits for a live request; `nasiko chat -a <agent> "id=nasiko-ev-2"` attaches
and returns the brief. Step starts for that run: datasets 1-3 once each, dataset 4 twice
(killed, then resumed), 5 and 6 once; the brief cites all 6 datasets. Both requests appear in
Nasiko's observability as sessions (numbers below).

**Nasiko traces:** each A2A request is its own session in Nasiko's observability, with latency,
tokens and cost. Token counts below use Nasiko's definitions: **input** is uncached prompt
tokens, **cached** is prompt tokens served from the provider's cache (billed at half price),
and **total** is input + cached + output, i.e. every token the model processed.

| `nasiko-ev-2` session | Covers | Duration | LLM calls | Input | Cached | Output | Total | Cost |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Before the crash | datasets 1 to 3, start of 4 | 23.0 s, shown as "timed out" | 5 | 3,515 | 0 | 990 | 4,505 | $0.0011 |
| After the restart | dataset 4 again, 5, 6, brief | 39.2 s | 5 | 4,970 | 2,176 | 2,508 | 9,654 | $0.0024 |

The before-crash request never completed (the container was killed mid-request), so Nasiko
records it as timed out; its spans and tokens up to the kill are still recorded. In the web app,
the after-restart session reads "5K in + 2.5K out" with cached tokens shown per call (1,152 on
one call and 1,024 on another; 2,176 in all). The finished datasets 1 to 3 appear only in the
first session: nothing was paid for twice.

**Finding: router vs durable execution.** Nasiko's LLM router accepts a model call only if it
carries the trace context of a live A2A request. Durable execution breaks that assumption: the
steps run in Diagrid workflow activities outside any request, and after a crash the resumed
run has no request at all. The workaround here forwards the latest request's `traceparent`,
holds model calls until a request arrives (re-sending the same `id`), and retries the brief
window right after a resume when the router doesn't yet recognise the new request. A
documented way for durable or background agents to open a flow would remove the need for this.

**Platform behavior the code handles:**
- Read-only filesystem and an unwritable `HOME`: `runtime_env.py` picks a writable folder
  (`/dev/shm` there) for `HOME` and the graph. The graph does not survive a restart (writable
  storage needs a paid plan); Diagrid's history is the record of progress.
- Nasiko injects `OPENAI_BASE_URL`, `OPENAI_API_KEY` and `OPENAI_MODEL` for its LLM router; models
  are sent as `openai/<model>`, and `BRIEFING_MODEL` overrides the injected `OPENAI_MODEL`.
- The router accepts a model call only if it carries the `traceparent` of a live A2A request.
  Durable steps run outside the request, and a resumed run has no request at all, so
  `router_trace.py` forwards the latest request's `traceparent` and holds model calls until a
  request arrives; calls rejected while a new flow becomes live are retried.
- Nasiko prepends a date preamble to message text, so only an explicit `question=` changes the question.
- The free router quota ran out during testing; the deployment uses the owner's own OpenAI key
  through `nasiko llm-config` (pinned to `gpt-4o-mini`).

## Known limits

- **No human-approval pause yet.** The CrewAI runner in `diagrid` 0.5.0 cannot wait for an external
  event: its workflow only loops over LLM calls and tool calls, and tools run as activities, which
  cannot wait for workflow events (only workflow code can). Waiting inside a tool would not survive
  a restart. The SDK does have the pieces: Dapr's `wait_for_external_event` and
  `raise_workflow_event`, which Diagrid's HolmesGPT runner already uses for durable approvals.
- **Future work: approval through a parent workflow.** A small Dapr workflow wraps the agent:
  1. call `find_datasets` as an activity;
  2. `yield ctx.wait_for_external_event("approve")`, raised by `POST /approve/{run_id}` through
     `DaprWorkflowClient.raise_workflow_event`;
  3. start the CrewAI agent's workflow as a child workflow with the approved dataset list.

  Because both the wait and the child workflow are recorded in workflow history, a run killed
  while waiting would resume waiting after a restart. Not built or tested yet.
- **The run ID is passed by the LLM.** The runner does not expose the workflow ID to tools, so the
  run ID reaches `summarize_dataset` as a tool argument the LLM copies from the task. The tool logs
  the run ID it received, so a mismatch would be visible.

## Technologies

- **Diagrid Catalyst** (Dapr Workflows): durable execution; each dataset is a checkpointed step.
- **CrewAI**: the agent, run as a durable workflow by Diagrid's `DaprWorkflowAgentRunner`.
- **Relate by Neo4j** (`relate-db`): embedded graph of runs, datasets and findings (Cypher).
- **Nasiko**: hosting as an A2A agent, LLM routing, and traces per request (branch merged
  from `nasiko-deploy`).
- **OpenAI** `gpt-4o-mini` via litellm; optional **OpenTelemetry** (OpenLLMetry instrumentors).
- **data.ca.gov** CKAN API (public, read-only); FastAPI and uvicorn.

## Credits

- Started from Diagrid's CrewAI quickstart:
  [diagridio/catalyst-quickstarts](https://github.com/diagridio/catalyst-quickstarts),
  `agents/crewai`, commit `2db163b` (`crash_test.py`). The attach-on-resend and self-kill patterns
  come from there. Built on the day: the briefing tools, the data.ca.gov access layer
  (`data_ca.py`), the `kill_on_dataset` trigger, the Relate graph (`graph.py`), optional
  OpenTelemetry tracing (`tracing.py`), the brief checks, the Nasiko deployment
  (A2A endpoint, `runtime_env.py`, `router_trace.py`), and this README.
- OpenTelemetry instrumentation for CrewAI and OpenAI from
  [OpenLLMetry](https://github.com/traceloop/openllmetry) (`opentelemetry-instrumentation-crewai`,
  `opentelemetry-instrumentation-openai`).
- [CrewAI](https://github.com/crewAIInc/crewAI) and Diagrid's `diagrid` Python SDK
  (`DaprWorkflowAgentRunner`).
- [Relate by Neo4j](https://github.com/relatedb/relate) (`relate-db`).
- [Nasiko](https://nasiko.com): agent hosting, LLM router and observability; the `nasiko` CLI
  and its A2A agent-card format (`AgentCard.json`).
- Data from [data.ca.gov](https://data.ca.gov):
  - [Vehicle Fuel Type Count by Zip Code](https://data.ca.gov/dataset/vehicle-fuel-type-count-by-zip-code) (California Department of Motor Vehicles)
  - [Awarded NEVI 1-3 Stations (July 14 2026)](https://data.ca.gov/dataset/awarded-nevi-1-3-stations-july-14-2026) (California Energy Commission)
  - [AFDC EV Charging Stations within one mile of an AFC (April 10 2026)](https://data.ca.gov/dataset/afdc-ev-charging-stations-within-one-mile-of-an-afc-april-10-2026) (California Energy Commission)
  - [Vehicle Fuel Economy](https://data.ca.gov/dataset/vehicle-fuel-economy) (California Air Resources Board)
  - [Clean Transportation Program](https://data.ca.gov/dataset/clean-transportation-program) (California Energy Commission)
  - [EVSE Deployment and Grid Evaluation (EDGE)](https://data.ca.gov/dataset/evse-deployment-and-grid-evaluation-edge) (California Energy Commission)
