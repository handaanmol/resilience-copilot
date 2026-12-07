# User journey: following one question through Resilience Copilot

This walkthrough follows **two real questions** through the retrieval pipeline, step by step, with the actual output
from the repo. No machine-learning background needed. You can reproduce every number here with `uv run rc trace "<question>"`.

**The scenario.** You're on call at *Acme Pay* (a fictional payments company). An alert fires. Before you start
changing things, you want to know: **have we seen this before, and what do we do now?** The answers are buried in
12 documents: 6 incident postmortems (`INC-…`) and 6 runbooks (`RB-…`).

---

## The big picture

Work happens in two phases. **Ingest** runs once, whenever the documents change. **Query** runs every time someone asks something.

```mermaid
flowchart TB
    subgraph P1["Phase 1 - Ingest (once): rc ingest"]
        D[12 markdown docs] --> C[Split into 77 chunks<br/>one per section]
        C --> H[Add a context header<br/>doc id, title, services, section]
        H --> V1[Meaning vector<br/>384 numbers]
        H --> K1[Keyword weights<br/>BM25]
        V1 --> Q[(Qdrant<br/>vector database)]
        K1 --> Q
    end
    subgraph P2["Phase 2 - Query (every question): rc search / rc trace"]
        U[Question] --> V2[Meaning vector]
        U --> K2[Keywords]
        V2 --> S1[Dense search<br/>closest meaning]
        K2 --> S2[Sparse search<br/>shared keywords]
        S1 --> F[Fusion RRF<br/>merge the two rankings]
        S2 --> F
        F --> R[Top sections,<br/>with doc id + section]
    end
    Q -.-> S1
    Q -.-> S2
```

---

## Phase 1: Ingest (what happened before anyone asked anything)

Take one document, the postmortem `INC-2026-014` about an expired certificate. `rc ingest` does four things to it.

**1. Split it at its headings.** A postmortem already has natural sections, and a section is the piece an engineer would quote:
```
$ uv run rc chunks INC-2026-014
INC-2026-014 (postmortem): 7 chunks
  #0  ~ 75 tok  Summary
  #1  ~ 62 tok  Impact
  #2  ~103 tok  Timeline
  #3  ~ 88 tok  Root cause
  #4  ~ 73 tok  Contributing factors
  #5  ~ 45 tok  What went well
  #6  ~105 tok  Action items
```

**2. Add a context header to each chunk.** On its own, a sentence like *"restart one region at a time"* could belong
to any document. The header records where it came from:
```
Postmortem INC-2026-014: Expired internal mTLS certificate takes down auth-gateway
Services: auth-gateway, payments-api
Section: Summary

At 09:02 UTC the client certificate that auth-gateway uses for mutual TLS ...
```

**3. Turn each chunk into two representations:**
- a **meaning vector**: 384 numbers from a small AI model (`bge-small`) that runs on your laptop. Texts with similar meaning get similar numbers.
- **keyword weights** (BM25): which words appear, and how important each one is in this chunk.

**4. Store both in Qdrant**, together with the text and labels (doc id, section, services, severity).

That gives **77 chunks** from 12 documents. This only runs again when the documents change.

---

## Journey 1: a question full of exact technical terms

> **"x509 handshake failure"**

### Step 1: the question becomes keywords
```
tokens: ['failure', 'handshake', 'x509']
```
It's lowercased, filler words are removed, and each word becomes a number Qdrant can look up.

### Step 2: the question becomes a meaning vector
```
384 numbers, first 6 = [-0.08, -0.075, 0.015, -0.07, -0.093, -0.014] ...
```
The same model used at ingest runs on the question, so the question and the chunks are directly comparable.

### Step 3: dense search, by closest meaning
Similarity runs from 0 to 1, where 1 means identical meaning:
```
1. 0.697  RB-001 / Step 2: Check upstream TLS and auth errors
2. 0.627  INC-2026-014 / Timeline
3. 0.617  RB-003 / Step 1: Identify the certificate
```

### Step 4: sparse search, by shared keywords
Rare words that match score higher. `x509` is rare, so it counts a lot:
```
1. 9.497  RB-001 / Step 2: Check upstream TLS and auth errors
2. 6.398  RB-003 / When to use
3. 4.645  INC-2026-014 / Timeline
```

### Step 5: fusion, merging the two rankings
The scores can't be added directly (0.697 and 9.497 are different units), so **Reciprocal Rank Fusion** works on
*positions*. A chunk earns about `1 / (1 + rank)` points from each list it appears in:
```
1. 1.000  RB-001 / Step 2            dense #1  sparse #1   -> 1/2 + 1/2
2. 0.583  INC-2026-014 / Timeline    dense #2  sparse #3   -> 1/3 + 1/4
3. 0.533  RB-003 / When to use       dense #4  sparse #2   -> 1/5 + 1/3
```

### Step 6: look inside the winner
The chunk that was stored:
```
Runbook RB-001: payments-api high error rate or latency
Services: payments-api
Section: Step 2: Check upstream TLS and auth errors

Search payments-api and auth-gateway logs for `x509`, `certificate has expired` and `handshake failure`.
If found, go to RB-003 (certificate rotation). (Lesson from INC-2026-014.)
```
It shares all three keywords with the question (`x509`, `handshake`, `failure`), and its meaning vector is the closest of all 77.

### What the on-call engineer gets
1. **What to do now:** RB-001 Step 2, which says to check the TLS logs and then go to RB-003.
2. **Have we seen it before?** Yes: INC-2026-014, an expired certificate that took down auth-gateway for 47 minutes.
3. **How to fix it:** RB-003, the certificate rotation runbook.

**Takeaway:** when a question uses exact technical terms, **both methods agree** and the answer is easy to trust.

---

## Journey 2: the same kind of problem, described in everyday words

> **"payments slow after the provider started struggling"**

This is how a tired human actually types at 3 a.m. The word "retry" never appears, but the right answer is the
retry-storm incident `INC-2026-021`.

### Steps 1–2: keywords and meaning
```
tokens: ['after', 'payments', 'provider', 'slow', 'started', 'struggling']
```
Notice `after` and `started`. They're filler words, but they weren't on the filler list, so they count as keywords.

### Step 3: dense search, by meaning ✅
```
1. 0.720  INC-2026-021 / Impact      <- the retry-storm incident
2. 0.711  RB-001 / Step 4: Check recent changes
3. 0.699  INC-2026-021 / Summary
```
The model understood that *"the provider started struggling"* means the same as *"the card processor slowed down"*,
even though they share almost no words.

### Step 4: sparse search, by keywords ❌
```
1. 9.748  RB-004 / Step 3: Slow consumer     <- a Kafka section, wrong system
2. 6.336  RB-001 / Step 4: Check recent changes
3. 4.645  RB-005 / Background                <- circuit-breaker runbook, relevant
```
Keyword search took **"slow"** literally and matched a Kafka "slow consumer" section. It only matches words, so it
can't tell that this means something different.

### Step 5: fusion
```
1. 0.667  RB-001 / Step 4            dense #2  sparse #2   -> 1/3 + 1/3
2. 0.500  INC-2026-021 / Impact      dense #1  sparse #-   -> 1/2
3. 0.500  RB-004 / Slow consumer     dense #-  sparse #1   -> 1/2
```
Fusion rewards **agreement between the two lists**. RB-001 Step 4 was only #2 in each list but appeared in both,
so it won. The correct incident, #1 in dense, drops to #2 and ties with the wrong Kafka chunk.

### Step 6: why did RB-001 Step 4 win the keyword vote?
```
Keywords shared with the question: after, payments, started
```
Two of the three are filler words. That's a real weakness, found by looking at the evidence rather than guessing.

### What the on-call engineer gets
The right incident is in the top 3, but not first, and one of the top 3 is noise.

**Takeaway:** **hybrid search is better on average, not on every question.** The fix isn't a hunch. You measure it with a set of
test questions (milestone 5), try a change, and measure again. Candidates:
- add filler words like `after` and `started` to the stop-word list;
- give dense search more weight than sparse;
- let an AI agent **rewrite the question** before searching ("provider" -> "card-processor"). That's the retriever agent in milestone 3.

---

## The two journeys side by side

| | Journey 1: "x509 handshake failure" | Journey 2: "payments slow after the provider started struggling" |
|---|---|---|
| Kind of question | exact technical terms | everyday description |
| Dense (meaning) | ✅ right | ✅ right |
| Sparse (keywords) | ✅ right | ❌ fooled by "slow" |
| Hybrid (fusion) | ✅ confident (1.000) | ⚠️ right answer at #2, noise at #3 |
| Lesson | agreement means confidence | measure; don't assume hybrid always wins |

---

## Try it yourself

See [SETUP.md](SETUP.md#7-connect-an-mcp-client) for MCP Inspector and Claude Code.

```bash
uv run rc trace "x509 handshake failure"
uv run rc trace "payments slow after the provider started struggling"
uv run rc trace "consumer stuck on one partition"
uv run rc compare "database failover took too long"
```

`rc trace` prints every step above for any question. `rc compare` shows only the three rankings side by side.

---

## Glossary

| Term | Plain meaning |
|---|---|
| **Chunk** | One section of one document: the unit that gets stored and returned |
| **Context header** | The doc id, title, services and section added to a chunk so it makes sense on its own |
| **Embedding / meaning vector** | A list of numbers (384 here) that captures what a text *means*; similar meaning means similar numbers |
| **Dense search** | Find chunks whose meaning vector is closest to the question's |
| **Cosine similarity** | The closeness score for meaning vectors: 1.0 = same meaning, ~0 = unrelated |
| **Sparse search / BM25** | Classic keyword search: shared words count, and rare words count more |
| **Stop words** | Filler words ("the", "is", "what") ignored by keyword search |
| **RRF (Reciprocal Rank Fusion)** | Merges several rankings by position: about `1/(1+rank)` points from each list, then summed |
| **Qdrant** | The vector database that stores chunks, their two vectors and their labels |
| **Collection** | Qdrant's name for a table, here `resilience_kb` |
| **Payload** | The labels stored with each chunk (doc id, section, services, severity), also usable as filters |

---

## Layer 2: the same question, asked by an AI through MCP

So far a human typed `rc search`. Now an **AI client** asks the same question by calling a **tool** on the local
MCP server. The search underneath is identical; what changes is the *interface*: typed inputs, structured outputs,
and errors the AI can understand.

```mermaid
sequenceDiagram
    participant AI as MCP client (Claude Code / agent)
    participant S as rc-mcp server
    participant Q as Qdrant + corpus
    AI->>S: tools/list
    S-->>AI: 3 tools with input schemas + descriptions
    AI->>S: call search_knowledge_base(query, k=3)
    S->>Q: hybrid search (same as rc search)
    Q-->>S: top sections
    S-->>AI: structured result (doc_id, section, text, score)
    AI->>S: call get_document("INC-2026-021")
    S-->>AI: full postmortem, sections, related: RB-001, RB-005
```

### Step 1: the AI discovers the tools
On connect, the client asks for the tool list. It gets names, descriptions and **input schemas**. For example, the
schema says `query` must be 3–500 characters and `doc_type` must be one of `any`, `runbook` or `postmortem`. The AI decides
which tool to call from the **name and description alone**, which is why the tool is called `search_knowledge_base`
and not `search_runbooks`: it searches postmortems too.

### Step 2: the AI calls `search_knowledge_base`
```json
{"query": "payments slow after the provider started struggling", "k": 3}
```
The result is the same ranking you saw in Journey 2, now as structured data the AI can read field by field:
```
RB-001 / Step 4: Check recent changes   0.6667
INC-2026-021 / Impact                   0.5
RB-004 / Step 3: Slow consumer          0.5
```

### Step 3: the AI follows up with `get_document`
It sees `INC-2026-021` in the hits and asks for the whole thing:
```json
{"doc_id": "INC-2026-021"}
```
It gets the full retry-storm postmortem as 7 sections, plus `related: ["RB-001", "RB-005"]`. That second
link is the circuit-breaker runbook, which the first search ranked poorly. **Following links recovers what the
search missed.** This is one reason an agent (milestone 3) can do better than a single search.

### Step 4: when something goes wrong
The AI typed an id that doesn't exist:
```json
{"doc_id": "INC-2026-022"}
```
Instead of a crash, it gets an error **it can act on**:
```json
{"error_code": "NOT_FOUND", "message": "No document INC-2026-022.",
 "hint": "Closest ids: INC-2026-042, INC-2026-027, INC-2026-021. Use search_knowledge_base to find ids."}
```
Other errors work the same way: an unknown service name returns the list of valid ones, and a missing index says "run `rc ingest`".
Invalid input (a 1-character query, an id like `retry storm`) is rejected by the schema before any code runs.

### Step 5: what MCP Inspector revealed: one document crowds out the rest
Calling `search_knowledge_base` with just `"retry storm"` in MCP Inspector returned **5 sections, all from INC-2026-021**:
Action items, Contributing factors, Root cause, *What went well*, Timeline. The circuit-breaker runbook RB-005 didn't
make the list.

Why: every chunk carries its document's **context header**, and this document's title contains "Retry storm". So
*every* section of it matches, even "What went well", which says nothing about retries. The header that makes chunks
understandable also makes all of a document's chunks look relevant together.

For an on-call engineer, five slices of one postmortem is a worse answer than *one incident + one runbook*. Fixes to
**measure** in milestone 5: cap results per document (Qdrant can group results by `doc_id`), rank low-value sections
lower, or rely on the agent following `related` links (milestone 3).

**Takeaway:** for an AI, **the interface is the product**. Clear names, constrained inputs and errors with hints
decide whether the agent recovers or goes in circles.

---

## Layer 3: the same question, answered by a team of agents

```bash
uv run rc ask "payments slow after the provider started struggling" --trace
```

Now nobody reads search results by hand. Six small agents, each with one job, answer like a senior on-call engineer.
This is a **real run** (claude-haiku-5-5 and claude-sonnet-5-5, Dec 2026). Long query strings are shortened here:

```
router        triage: User reports payments are slow now during a provider outage...
orchestrator  3 angles: ['Payment API elevated latency and timeouts caused by upstream payment provider degradation...',
                         'Resilience mechanisms for degraded payment provider: circuit breaker, retry/backoff...',
                         'Mitigation and recovery runbook for provider degradation: failover to secondary provider...']
retriever[1]  -> search_knowledge_base({"query": "payments-api elevated p99 latency timeouts upstream payment provider"...})
retriever[1]  -> search_knowledge_base({"query": "payment provider 5xx timeout errors card-processor latency spike"...})
retriever[2]  -> search_knowledge_base({"query": "payment provider degraded circuit breaker retry backoff timeout"...})
retriever[2]  -> search_knowledge_base({"query": "connection pool exhaustion thread pool queue backlog payment provider"...})
retriever[3]  -> search_knowledge_base({"query": "payments slow provider degradation failover to secondary provider"...})
retriever[3]  -> search_knowledge_base({"query": "provider slowdown latency postmortem payments", "doc_type": "postmortem"})
retriever[1]  -> get_document INC-2026-021, RB-001, RB-005
retriever[2]  -> get_document RB-005, INC-2026-021, RB-001
retriever[3]  -> get_document RB-005, INC-2026-021
retriever[1]  submitted 6 passages from ['INC-2026-021', 'RB-001', 'RB-005']
retriever[3]  submitted 6 passages from ['INC-2026-021', 'RB-001', 'RB-005']
retriever[2]  submitted 5 passages from ['INC-2026-021', 'INC-2026-033', 'RB-001', 'RB-005']
pipeline      documents for analysis: ['RB-005', 'INC-2026-021', 'RB-001', 'INC-2026-033', 'RB-002']
analyst       2 incidents, 10 steps, confidence high
writer        draft cites ['INC-2026-021', 'INC-2026-033', 'RB-001', 'RB-002', 'RB-005']
reviewer      approved
```

**The answer (shortened):**
> **Have we seen this before?** Yes, [INC-2026-021]: card-processor p99 went from 300 ms to 4 s, then it returned 429s; stacked retries
> (3×3×3 = 27 calls per action) turned it into a 68-minute outage. Partial match only, [INC-2026-033] (ledger-db failover),
> relevant only if the slowness is the DB pool rather than the processor.
>
> **What to do now:** 1. Open the dependency dashboard; continue if card-processor p99 > 1 s or 429s [RB-001] … 4. If retries
> exceed 10% of requests, set `payments.retries.enabled=false` [RB-001][RB-005] … 7. If the breaker is flapping, set
> `payments.breaker.open_seconds=120` [RB-005] … 8. SEV1 only: `payments.processor.primary=backup` [RB-005] …
>
> **Check first:** processor p99 / 429s; breaker open or flapping; retries over budget; deploys in the last 60 minutes …
>
> **Gaps:** the documents don't say who approves the failover, how to contact the provider, or how to check for duplicate charges.

Compare with Journey 2 (search only): the right incident is now **first**, the Kafka "slow consumer" noise is **gone**, and the
circuit-breaker runbook RB-005 is the backbone of the fix. Where the runbooks are silent, the answer says so (*"no command
or flag is documented for this"*) instead of inventing one.

**What it cost** (`--trace`, real numbers):

| Agent | Model | Calls | Cost | Time |
|---|---|---|---|---|
| Router | Haiku | 1 | $0.0001 | 1.1 s |
| Orchestrator | Sonnet | 1 | $0.004 | 3.2 s |
| 3 retrievers (parallel) | Haiku | 10 | $0.007 | ~9 s |
| Analyst | Sonnet | 1 | $0.029 | 11.7 s |
| Writer | Sonnet | 1 | $0.017 | 7.0 s |
| Reviewer | Sonnet | 1 | $0.012 | 5.0 s |
| **Total** | | **16** | **~$0.07** | **36 s** |

**What the trace exposes (fixed and measured in milestone 4):**
- **Duplicate work:** the three angles overlapped, so all three retrievers fetched the same three documents (7 `get_document` calls for 3 documents).
- **Growing context:** a retriever's input grew from ~1.8k to ~7.4k tokens over its turns, because full documents are re-sent each turn.
  That's the job for prompt caching and context management.
- **Sonnet is ~90% of the cost**, and the analyst is the slowest step. Haiku retrievers cost almost nothing.

What each line means, and which earlier problem it fixes:

| Step | Agent (model) | What happens | Fixes |
|---|---|---|---|
| 1 | **Router** (Haiku, cheap) | Classifies the question: *triage*, *history*, *lookup* or *out of scope*. A poem request stops here: 1 call, no tools. | wasted cost on irrelevant questions |
| 2 | **Orchestrator** (Sonnet) | Splits the question into independent angles, **in system words**: "provider struggling" becomes "card-processor retry storm". | Journey 2: keyword search matched "slow" to Kafka |
| 3 | **Retrievers** (Haiku, in parallel) | Each runs its own loop of MCP tool calls: search, read, search again by `doc_type`, open documents. Errors come back with hints they can follow. | single-shot search quality |
| 4 | **Pipeline** (code) | Collects the documents the retrievers agreed on, and **follows `related` links** of postmortems: RB-001 arrives this way. | Layer 2: one postmortem crowding out the runbooks |
| 5 | **Analyst** (Sonnet) | Turns documents into typed findings: similar incidents, runbook steps (with doc + section), first checks, gaps, confidence. | free-text hand-offs that drift |
| 6 | **Writer** (Sonnet) | Writes the 3-part answer: *Have we seen this before?* / *What to do now* / *Check first*, citing `[INC-…]` and `[RB-…]`. | — |
| 7 | **Reviewer** (code, then Sonnet) | A code check rejects any cited id that wasn't retrieved. Then Sonnet checks every claim and command against the material. Rejections go back to the writer with specific fixes (max 2 rounds). | confident-sounding invented answers |

**Takeaway:** each agent is simple; the reliability comes from the **structure**. That means cheap models on cheap jobs, typed
hand-offs, tools with good errors, links followed by code, and a reviewer that can't be talked out of a missing citation.

---

## Layer 4: when things go wrong

The same question, with failures injected on purpose (`tests/test_chaos.py`). What the on-call engineer sees:

| What breaks | What they get |
|---|---|
| The MCP server dies mid-question | *"The knowledge base is unavailable right now (ConnectionError: broken pipe), so I won't guess."* No invented runbook steps. |
| Nothing relevant exists | *"I couldn't find anything relevant in the runbooks or postmortems."* No citations to documents that weren't read. |
| One of three research agents crashes | The answer, built from the other two, ends with *"⚠️ Partial answer: retriever for 'circuit breaker runbook' failed"*. |
| Claude is too slow | *"Question timed out after 180s. Finished stages are saved; resume with: uv run rc ask --resume 20261206-…"*. Resuming reruns only the stages that hadn't finished. |
| A model returns broken output twice | One clear line naming the agent and the run to resume. |

Every run, good or bad, leaves an audit log (`.data/runs/<run_id>/trace.json`): which documents were read, every call's tokens and
cost, the reviewer's verdict and the final answer. `uv run rc runs` lists them.

**Takeaway:** a reliable assistant isn't one that never fails. It fails **visibly, safely and resumably**, and never fills a gap with a guess.

---

## What's next

- LLM-judged answer evals (correct incident? correct steps? faithful commands?) on the golden set, scored before and after prompt changes.
- A demo GIF of `rc ask --trace`.
