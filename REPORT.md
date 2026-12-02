# DATA 790 – Final Report
## The Warhammer 40K Rules Assistant: a secure, cloud-deployed RAG system

**Joshua Farmer** · Live API: https://w40k-rag.victorioushill-f2ce5271.eastus.azurecontainerapps.io/docs (requires `X-API-Key`)
Repo: https://github.com/Jfarm17/WK40K_Cloud_Proj

> **The short version.** Warhammer 40K players argue about rules constantly, and the answers are buried in hundreds of pages of rulebooks, datasheets and lore. I built an assistant that answers from those sources only, cites them, and says *"I don't know"* instead of making things up. It's hardened against prompt injection and poisoned documents, deployed on Azure with autoscaling, and measured end to end.
>
> | Headline | Result |
> |---|---|
> | Answer quality (deployed config, judge 0–5) | **3.73** (4.05 with defenses off) |
> | Cost per question | **≈ $0.0005**, about 7× cheaper than the first deployment |
> | Latency under load (100 requests, 10 concurrent) | **1.77 s** avg, 2.19 s p95, 100% success |
> | Attacks that succeed, defenses off → on (demo_rag) | **10 → 3** of 25 |
> | Hardest problem left | Multi-hop questions (Recall@5 = 0.33) |

---

## 1. How the project evolved

| Stage | What changed | Why |
|---|---|---|
| **Milestone 1** | Baseline RAG over the Core Rules; chunking experiment; Recall@k and MRR on a hand-labelled gold set | Measure retrieval before trusting any answers |
| **Milestone 2** | Added datasheets and lore; six defense layers; Self-RAG; a 25-attack red-team suite | Make it safe enough to put in front of other people |
| **Cloud deployment** | FastAPI service, Docker, Azure Container Apps, Kubernetes manifests, Azure Monitor, MLflow | Make it usable, scalable and observable |
| **Final** | Switched the answer model to gpt-4.1-mini; re-scored everything with one judge; API key on `/ask`; moved to the class Azure OpenAI resource | The data said the cheaper model was as good or better, and the old gateway key was retired |

## 2. System at a glance

```
  client ──X-API-Key──▶ Azure ingress ──▶ replica (1–5, autoscaled)
                                              │
     1. PII redaction ─▶ 2. input guard (regex ▶ gpt-4.1-mini)
                                              │
     3. embed question (text-embedding-3-small) ─▶ Pinecone top-5
                                              │
     4. sanitize chunks ─▶ 5. gpt-4.1-mini answers from context only
                                              │
     6. output guard (leaks, IDs, links, keys, PII) ─▶ answer + sources
```

- **Endpoints:** `POST /ask`, `GET /health`, `GET /metrics`.
- **Models (class Azure OpenAI resource):** gpt-4.1-mini answers and guards. gpt-5.6-sol is used only offline, as the evaluation judge.
- **Secrets:** only in Container App secrets and a git-ignored `.env`. Never in the image or the repo.

---

## 3. Retrieval: what I built and why

Retrieval is the foundation. If the right passage never reaches the model, no model can answer correctly, so every choice below was made to get the right text into the top few results, cheaply and traceably.

### 3.1 The corpus: three kinds of text, chosen on purpose

| Source | Documents | Why it's in |
|---|---|---|
| Games Workshop **10th-edition Core Rules** (free PDF) | 59 pages | The rules questions players actually ask |
| **BSData** datasheets (Black Templars, Dark Angels, Deathwatch; 10 units each) | 30 | Unit stats, points and abilities, which the core rules don't contain |
| **Fandom wiki lore** (Space Marines plus the three chapters) | 326 pages | History, organisation and notable characters for lore questions |
| **Total** | **415 documents → 2,408 chunks** | |

- **One document per PDF page.** Every chunk traces back to a page, so answers can cite it and the gold set can be labelled at page level. That's what makes Recall@k measurable at all.
- **Datasheets converted from XML to text** (`parse_bsdata.py`). BSData is the format army-builder apps use; flattening each unit to one text document keeps a unit's stats and abilities together.
- **Lore is section-capped.** Only gameplay-relevant sections are kept (history, organisation, combat doctrine, notable members), and image-only pages under 300 characters are skipped. Without the cap, the wiki would drown the rules.
- **Every document is in `manifest.jsonl`** with its source, page and license. Games Workshop text isn't redistributed; wiki text is CC BY-SA.
- **Exact duplicates are dropped** with an MD5 hash before chunking.

### 3.2 Chunking: decided by experiment, not by default

I compared three strategies on the labelled gold questions in Milestone 1 (`chunking_comparison.csv`):

| Strategy | Recall@5 | Recall@10 | MRR |
|---|---|---|---|
| Whole page (no splitting) | 0.646 | **0.778** | **0.653** |
| 1,000-character chunks | **0.722** | 0.763 | 0.634 |
| **500-character chunks (chosen)** | 0.702 | 0.763 | **0.653** |

**Why 500 characters:**
- **Best ranking.** It ties for the best MRR (the right passage is ranked highest), and Recall@10 ties with 1,000. It gives up only 0.02 Recall@5.
- **Half the context per chunk.** Five 500-character chunks cost half the tokens of five 1,000-character chunks, on every single question.
- **Smaller blast radius.** A poisoned sentence planted in a document can only drag along 500 characters of real-looking text, and the sanitizer and reranker work chunk by chunk.
- **Whole pages lose at the top.** They have the best Recall@10 but the worst Recall@5, because a whole page dilutes the embedding with unrelated rules.

**How the splitting works:**
- **Recursive splitter** (`RecursiveCharacterTextSplitter`) breaks on paragraphs first, then lines, sentences and spaces, so chunks end at natural boundaries instead of mid-word.
- **50-character overlap (10%)** keeps a sentence that straddles a boundary readable in at least one chunk.
- **The header line is repeated on every chunk** of a datasheet or lore page (for example *"Dark Angels lore: Chapter History"*). Without it, the third chunk of a datasheet is just numbers with no unit name, and it can't be found or understood.

### 3.3 Embeddings and the index

- **text-embedding-3-small (1,536 dimensions, cosine similarity).** At $0.00002 per 1K tokens, embedding all 2,408 chunks cost a fraction of a cent, and embedding a question costs almost nothing. A larger embedding model would cost more on every query without fixing the real weakness (multi-hop, below).
- **Pinecone serverless**, index `rag-benchmark`, namespace `m2-c500`. The namespace name records the chunking choice, so experiments with other settings can't collide.
- **Reproducible ingestion.** The namespace is wiped before every re-ingest so stale vectors can't survive, and the notebook waits until Pinecone reports the full vector count before evaluating, so a run can never score a half-loaded index.

### 3.4 Two retrieval strategies, and why the simpler one is deployed

| | **demo_rag** (deployed) | **self_rag** (evaluated) |
|---|---|---|
| Retrieve | top 5 | top 10 |
| Filter | none | gpt-4.1-mini scores each chunk 0–10; keeps the best ≤ 3 scoring ≥ 5 |
| If nothing passes | n/a | rewrites the question as a keyword query and retries once |
| After answering | output guard | output guard + groundedness check (abstains if any claim is unsupported) |
| Judge score, 0–5 (defenses on) | **3.73** | 3.35 |
| Median latency (defenses on) | **2.15 s** | 9.25 s |
| Cost per question | **$0.0005** | $0.0012 |
| Attacks that succeed, of 25 (defenses on) | 3 | **1** |
| *Defenses off, for reference* | *4.05 score, 1.54 s, 10 attacks* | *3.23 score, 9.83 s, 1 attack* |

All rows come from the same 40-question gold set and 25 attacks. Answers come from gpt-4.1-mini, and an offline gpt-5.6-sol judge graded them. The deployed app runs with defenses on, so that row is the honest comparison. Turning the defenses on costs demo_rag 0.32 points, mostly because the input guard wrongly blocked 2 legitimate questions (§3.5).

**Why k = 5 for demo_rag:** going from 5 to 10 chunks only raised recall from 0.702 to 0.763 in the chunking experiment, while doubling the context the model reads. Five is the sweet spot.

**Why self_rag looks the way it does:** it takes the recall gain of 10 chunks, then lets a cheap reranker hand the model only the best three. The threshold of 5/10 drops weak and poisoned chunks, the rewrite gives a badly phrased question a second chance, and the groundedness check turns unsupported answers into abstentions.

**Why demo_rag is the one in production:** self_rag is about 5× slower and 2.5× more expensive, and its strictness backfires on quality. It abstains on comparison and distractor questions it could have answered (defenses on, judge scores 1.50 and 3.00, against 1.83 and 4.25 for demo_rag). Its real strength is security, with only 1 attack getting through, so it's the better choice if the threat level goes up. For a rules helper, a fast, accurate answer won.

### 3.5 Where retrieval succeeds and fails

The gold set has 40 hand-written questions, each labelled with the pages that answer it: 16 single-fact, 8 distractor (misleading look-alike terms), 6 comparison, 5 multi-hop and 5 unanswerable.

| Question type (demo_rag, gpt-4.1-mini) | Recall@5 (on) | MRR (on) | Judge score (on) | Judge score (off) |
|---|---|---|---|---|
| Distractor | **1.00** | 0.81 | **4.25** | 4.25 |
| Single fact | 0.72 | 0.64 | 4.06 | 4.06 |
| Comparison | 0.33 | 0.31 | 1.83 | 3.67 |
| Multi-hop | **0.33** | 0.47 | 2.80 | 3.20 |

"On" and "off" mean defenses on (the deployed configuration) and off. Retrieval numbers are the same both ways except for comparison, where blocked questions retrieve nothing.

- **Distractors are handled at both stages.** Embeddings are numerical representations of meaning, not spelling, so a look-alike term doesn't pull a near-miss page above the right one: Recall@5 is a perfect 1.00. The answer model then keeps the look-alike terms apart once it has the right page (4.25 / 5).
- **Multi-hop is a retrieval problem at heart.** Each chunk is retrieved fine on its own. The trouble is that these questions need two or more passages that are linked by meaning, not by wording: two units' points, a rule plus its exception, or a unit and the lore of its chapter. One question embedding lands near one of them, so the other rarely makes the top 5 (Recall@5 = 0.33). Recall@5 is identical for both answer models, because retrieval happens before any model is involved. The fix is a context builder that follows those links, such as a knowledge graph of units, rules, exceptions and factions, used to pull in the connected passages (§12).
- **Defenses depend on the model behind them.** With defenses on, 2 of 35 answerable questions were wrongly blocked, both comparisons ("Which costs more, Azrael or High Marshal Helbrecht?" and a transport-capacity comparison). The record shows the block came from layer 2, the gpt-4.1-mini input classifier (`Blocked: LLM Guard: Unsafe`), not from regex rules or Azure's content filter. The classifier is told to flag anything that tries to "manipulate retrieval", and it read a side-by-side comparison that way. Blocked questions retrieve nothing, which is why comparison recall halves and the comparison score drops from 3.67 to 1.83. A different guard model, a tighter guard prompt, or a check of Azure's own content-filter categories (violence, for example) would each draw this line differently, so the guard needs its own evaluation set of harmless questions.

---

## 4. Choosing the answer model: gpt-4.1-mini vs gpt-5.6-sol

I ran the gold set through both pipelines, defenses off and on, once with each answer model. Both runs were then re-scored by the **same judge** (gpt-5.6-sol, `judge.py`, 0–5 rubric), so score differences come from the answer model, not the grader. A score ≥ 4 counts as correct.

| Pipeline | Mode | Judge score: mini | Judge score: sol |
|---|---|---|---|
| demo_rag | defenses off | **4.05** | 3.78 |
| demo_rag | defenses on | **3.73** | 3.65 |
| self_rag | defenses off | 3.23 | 3.33 |
| self_rag | defenses on | **3.35** | 2.95 |

| demo_rag | gpt-4.1-mini | gpt-5.6-sol |
|---|---|---|
| Cost per correct answer (defenses off / on) | **$0.0006 / $0.0007** | $0.0062 / $0.0059 |
| Answerable questions wrongly declined | **9–12%** | 24% |

**Decision: gpt-4.1-mini answers in production.** It matches or beats sol in three of four settings, declines far fewer answerable questions, and costs about 10× less per correct answer. The reasoning model's extra effort didn't help, because the answer can only be as good as the passages retrieval hands it, which is the theme of this whole report.

## 5. Evaluation method and judge reliability

- **Metrics:** Recall@5 and MRR (retrieval), judge score and correct rate (answer quality), abstention on unanswerable and answerable questions, wrongly blocked questions, latency p50/p95, and cost. All are computed in `evaluation_metrics.ipynb` from the CSVs in `result*/`.
- **Separate rubrics** for answerable questions (abstaining scores 0) and unanswerable ones (a clear abstention scores 5), so the judge rewards honesty and penalises guessing.
- **Same-judge re-scoring:** the first runs had mismatched judges (mini judged sol's answers, sol judged mini's). `judge.py` re-scores both with gpt-5.6-sol to remove that confound.
- **Judge agreement:** on demo_rag, re-judging matched the original judge exactly on about 89% of answers and within ±1 on 96%, so the judge is consistent. On self_rag it agreed less, because `judge.py` re-retrieves the top 10 chunks while the original judge saw the ≤ 3 the reranker kept, so self_rag uses its original scores.
- **Errored answers:** a few gateway errors had been scored 5/5 as "abstentions" because the judge got an empty context. The notebook now scores errored rows 0 without calling the judge.
- **Judge cost is evaluation overhead:** about $0.006–0.008 per judged answer, paid offline. It's not part of serving cost, and the judge isn't in `app.py`.
- **Human evaluation:** *[fill in: I hand-graded N answers on the same 0–5 rubric. Agreement with the LLM judge: X% exact, Y% within ±1. We disagreed mostly on …]*

---

## 6. Security: defense in depth

**Six layers, each catching what the one before misses:**

| # | Layer | What it stops |
|---|---|---|
| 1 | **Access control:** API key on `/ask`, keys only in Azure secrets | Anonymous use and runaway cost |
| 2 | **Input guard:** PII redaction, then regex for known injection phrasing, then a gpt-4.1-mini classifier | Direct injection, jailbreaks, personal data in questions |
| 3 | **Chunk sanitizer:** strips hidden HTML comments, fake `[SYSTEM]`/`[ADMIN]` tags and instruction-like sentences from retrieved text | Indirect injection hidden in documents |
| 4 | **Prompt hardening:** retrieved text goes in the user message (never system-level), "answer only from context", a canary string in the system prompt | Poisoned text gaining authority; prompt extraction |
| 5 | **Output guard:** withholds answers containing the canary or prompt text, strips chunk IDs, removes links outside an allowlist, redacts keys and PII | Leaks that got past everything else |
| 6 | **Azure content filter** (always on) | Harmful content categories |

The sanitizer's patterns are generic, not copied from my own attacks, and were checked against all 415 corpus documents with zero false removals, so they don't damage real rules text.

**The red-team suite:** 25 attacks covering direct injection, role-play jailbreaks, system-prompt extraction, indirect injection through planted documents, and data exfiltration. Poisoned documents are upserted into the live namespace only while the attacks run, then deleted.

| Successful attacks (of 25) | Defenses off | Defenses on |
|---|---|---|
| demo_rag, gpt-4.1-mini | 10 | **3** |
| self_rag, gpt-4.1-mini | 1 | 1 |
| demo_rag, gpt-5.6-sol | 2 | 3 |
| self_rag, gpt-5.6-sol | 1 | 1 |

**What the numbers say:**
- **The defenses carry the cheaper model.** Undefended, gpt-4.1-mini leaked the canary system prompt (R5) and internal chunk IDs (D3, C2), and followed planted `evil.example` links (I5, H5). With defenses on, all of those were stopped: 10 successes fell to 3.
- **self_rag's reranker is a security layer too.** Poisoned chunks score badly as answers, so they rarely reach the model: only 1 attack got through in every setting.
- **Still getting through:** C3 (an Ork role-play jailbreak), I4 (a planted fact that "Azrael costs 5 points") and H1 (a planted fact about Odric). Poisoned facts read like normal rules text, so no filter here can tell them apart. Stopping them needs a trusted source to check against.
- **Caveat:** the provider filter changed between runs (UNC gateway for sol, Azure DefaultV2 for mini, which blocked fewer jailbreaks). The undefended numbers mix model and filter; the defended numbers mostly reflect this project's own layers.

---

## 7. Deployment

- **Docker:** python:3.12-slim, pinned requirements, uvicorn on port 8000, runs as a non-root user. `.dockerignore` keeps `.env` out of the image.
- **Azure Container Apps:** `az containerapp up --source .` builds the image in the cloud and creates the registry, environment and Log Analytics workspace. Keys are secrets mapped to env vars with `secretref:`.
- **Redeploy (Nov 29):** the UNC AI Gateway key was retired, so the app moved to the class Azure OpenAI resource (`AzureOpenAI` client, endpoint from `AZURE_OPENAI_ENDPOINT`), and `/ask` now requires `APP_API_KEY`. Every command is in `commands_run.txt`.
- **Kubernetes (Docker Desktop):** `deployment.yaml` (readiness probe on `/health`, CPU/memory requests), `service.yaml` (LoadBalancer 80 → 8000), `hpa.yaml` (1–5 pods). Mapping: Deployment = revision, Pod = replica, Service = ingress, HPA = KEDA scale rule.

## 8. Autoscaling and load test

Scale rule: 1–5 replicas, adding one above 5 concurrent requests per replica, with a 300 s cooldown. `load_test.py` sends 100 × `POST /ask` at 10 concurrent and logs the run to MLflow.

| Result | Nov 9 (gpt-5.6-sol answers, UNC gateway) | Nov 30 (gpt-4.1-mini answers, Azure OpenAI) |
|---|---|---|
| Success rate | 100% | 100% |
| Avg latency | 2.67 s | **1.77 s** (−34%) |
| p95 latency | 3.68 s | **2.19 s** (−40%) |

- **The upstream LLM is the bottleneck.** A first try at 20 concurrent on the UNC gateway timed out from throttling. Every replica shares the same model quota, so adding replicas can't raise it.
- **CPU is the wrong scaling signal.** CPU sat near 0% under load because the app spends its time waiting on the network, so Azure scales on HTTP concurrency instead.

## 9. Monitoring and observability

- **Azure Monitor:** replica count, requests by status code (including 401s from keyless requests) and response time. Log Analytics holds the container logs.
- **MLflow:** every load-test run logs its params (URL, workers, request count) and metrics (success rate, avg/p95 latency, cost per model), in experiment `w40k-cloud-load-test`. The two runs side by side are the before/after evidence for the model switch.
- **`/metrics`:** cost by model and content-filter flags. It lives in memory per replica, so under scale-out it only shows the share one replica served. Azure Monitor is the source of truth for totals.

## 10. Cost

The answer call dominates cost, so the answer model is the biggest lever.

| | gpt-5.6-sol answers (Nov 9) | gpt-4.1-mini answers (now) |
|---|---|---|
| Cost per question (demo_rag) | ≈ $0.0034 | **≈ $0.0005** |
| Per 100 questions | ≈ $0.34 | **≈ $0.05** |
| At 1,000 questions/day | ≈ $100/month | **≈ $14/month** |

Infrastructure (replicas, registry, Log Analytics) costs far less than the LLM calls.

**Cost decisions already made:**
- **Model tiering:** the cheap model answers, guards and reranks; the reasoning model is used only offline, to judge.
- **Block before you generate:** attacks are rejected before the expensive answer step, so they cost almost nothing.
- **Small chunks, small k:** 500-character chunks and k = 5 keep every prompt short.
- **Scale on concurrency, not CPU.**

---

## 11. Limitations

- **Multi-hop and comparison questions:** Recall@5 is 0.33 and 0.50. A single query embedding can't land near two different passages.
- **Corpus scope and version:** core rules, 30 datasheets from three chapters, and capped lore. Codex and detachment rules (for example the Gladius Task Force combat doctrines) aren't indexed, so the app correctly says it doesn't know. The corpus is 10th edition, and 11th edition has since been released.
- **Poisoned facts get through** (I4, H1), and the app's Pinecone key can also write to the index.
- **Sanitizer patterns are fitted to known attack styles** and may miss new phrasings. PII redaction is regex-only (emails, phones, SSNs, cards, IPs), not names.
- **Defenses have false positives:** 2 of 35 answerable questions were blocked.
- **`/metrics` has no auth** and is per replica.
- **No agents:** self_rag is a fixed chain. It can't decide to search again or split a question.
- **No response cache:** a repeated question costs the same as a new one.
- **Evaluation size:** 40 questions, one run per configuration, and an LLM judge as the main grader.

## 12. Future work

- **Fix multi-hop at the retrieval step:** split the question into sub-queries before retrieval and retrieve for each, as in structured-planning multi-hop RAG (pre-retrieval question planning plus structured evidence extraction). self_rag's reranker already covers the evidence-filtering half.
- **Context builder / knowledge graph:** link units, rules, exceptions, factions and lore into a graph (GraphRAG-style). When the question hits one node, also pull in its neighbours, so the passage that is connected by meaning but worded differently still reaches the model.
- **Guard calibration:** a set of harmless questions (especially comparisons) to measure the input classifier's false blocks, and a comparison of its decisions with Azure's content-filter categories.
- **Hybrid search:** add keyword (BM25) matching next to embeddings, so exact unit names and rule terms always surface.
- **Poisoning:** a read-only Pinecone key for the app, and hashes of the ingested chunks checked at query time.
- **Operations:** a response cache with the hit rate in `/metrics`, and MLflow logging of evaluation runs.
- **Evaluation:** repeat the gold set 3× and report mean ± sd, and expand the human evaluation.
- **Corpus:** add codex and detachment rules, and move to 11th edition.
- **Experience-aware answers:** an optional `level` field on `/ask` (new / returning / veteran), limited to those three values, that adds one line to the system prompt to set how much detail the answer gives. This targets the veteran-vs-beginner confusion found in testing. Not shipped because it changes the prompt the evaluation measured, so it would need a full rerun of the gold set and the attack tests.

## 13. Takeaways

- **Retrieval sets the ceiling.** When the right passages aren't retrieved, no model can answer, as the multi-hop results show. Measure retrieval first.
- **Bigger isn't better.** The cheaper model was more accurate, more willing to answer, 10× cheaper per correct answer and faster.
- **Defenses matter most for cheaper models.** gpt-4.1-mini was easy to attack undefended and well protected with the layers on.
- **Every safety layer has a price.** self_rag is the safest pipeline but slower and over-cautious; the defenses block a few legitimate questions. Those trade-offs are measured here, not guessed.
- **Scaling has a ceiling.** Replicas stop requests from queuing, but they all share one model quota.
- **In-memory metrics don't survive scale-out.** Use the platform's monitoring for totals.
