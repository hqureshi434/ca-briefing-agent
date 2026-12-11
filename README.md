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
3. writes a brief with specific numbers and a sources list (`write_brief`).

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

**Measured** on one full run (`brief-ev-4`, Dec 11, 2026, `gpt-4o-mini`, no crash). Every LLM step
logs a `METRICS` line with wall-clock seconds and the prompt and completion token counts from the
API response. Dollar figures are **estimates**: measured tokens × OpenAI's list price for
gpt-4o-mini, $0.15 per 1M input tokens and $0.60 per 1M output tokens
([source](https://developers.openai.com/api/docs/models/gpt-4o-mini)). Agent planning turns
(made inside Diagrid's runner) are measured too, through a litellm callback.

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

The whole request took 66 seconds end to end (measured), including data fetching and workflow overhead
outside the LLM steps.

**A crash on dataset 5.** Without durability, the run starts over, so everything finished before
dataset 5 is done again: agent turns 1 and 2 plus datasets 1 to 4. **That is 29.67 seconds, 5,125
tokens, and about $0.0012 (estimate) of repeated work.** With Diagrid, that repeated work is zero:
finished steps are replayed from recorded history. In both cases the interrupted step itself
(dataset 5) runs again from its start.

**Scaled up (scenario, not measured).** An analyst runs 50 briefs a day, and 5% crash, so about
2.5 crashes a day. Assuming each crash lands on dataset 5 (the crash rate and position are
assumptions; the per-crash numbers are the measured ones above):

| Per day, without durability | Value |
| --- | ---: |
| Repeated work time | 2.5 × 29.67 s ≈ **74 seconds** |
| Repeated tokens | 2.5 × 5,125 ≈ **12,800 tokens** |
| Repeated model cost (estimate) | 2.5 × $0.0012 ≈ **$0.003** |

**Honest reading.** With a model as cheap as gpt-4o-mini, the dollars are negligible. The real cost of a
crash is time: about 30 seconds of repeated work, plus a person rerunning the job. Repeated work grows
with the number of datasets, the size of the prompts, and the model's price, while with Diagrid it stays
at zero.

## Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `OPENAI_API_KEY` | OpenAI key (environment only, never committed) | none |
| `OPENAI_MODEL` | Model for the agent, the summaries, and the brief | `gpt-4o-mini` |
| `SUMMARY_DELAY_SECONDS` | Optional pause inside each summary, to widen the crash window | `0` |
| `CRASH_WAIT_SECONDS` | How long `POST /crash/run` waits before answering 202 | `600` |
| `BRIEFING_DB` | Folder for the Relate graph | `briefing.relate` |
| `PRICE_IN_PER_M`, `PRICE_OUT_PER_M` | USD per 1M input and output tokens, for the cost estimates in `METRICS` lines | `0.15`, `0.60` |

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
- Known limit: the run ID reaches `summarize_dataset` as a tool argument passed by the LLM (the
  runner does not expose the workflow ID to tools). The tool logs the run ID it received.

## Credits

- Started from Diagrid's CrewAI quickstart:
  [diagridio/catalyst-quickstarts](https://github.com/diagridio/catalyst-quickstarts),
  `agents/crewai`, commit `2db163b` (`crash_test.py`). The attach-on-resend and self-kill patterns
  come from there. Built on the day: the briefing tools, the data.ca.gov access layer
  (`data_ca.py`), the `kill_on_dataset` trigger, the Relate graph (`graph.py`), and this README.
- [CrewAI](https://github.com/crewAIInc/crewAI) and Diagrid's `diagrid` Python SDK
  (`DaprWorkflowAgentRunner`).
- [Relate by Neo4j](https://github.com/relatedb/relate) (`relate-db`).
- Data from [data.ca.gov](https://data.ca.gov):
  - [Vehicle Fuel Type Count by Zip Code](https://data.ca.gov/dataset/vehicle-fuel-type-count-by-zip-code) (California Department of Motor Vehicles)
  - [Awarded NEVI 1-3 Stations (July 14 2026)](https://data.ca.gov/dataset/awarded-nevi-1-3-stations-july-14-2026) (California Energy Commission)
  - [AFDC EV Charging Stations within one mile of an AFC (April 10 2026)](https://data.ca.gov/dataset/afdc-ev-charging-stations-within-one-mile-of-an-afc-april-10-2026) (California Energy Commission)
  - [Vehicle Fuel Economy](https://data.ca.gov/dataset/vehicle-fuel-economy) (California Air Resources Board)
  - [Clean Transportation Program](https://data.ca.gov/dataset/clean-transportation-program) (California Energy Commission)
  - [EVSE Deployment and Grid Evaluation (EDGE)](https://data.ca.gov/dataset/evse-deployment-and-grid-evaluation-edge) (California Energy Commission)
