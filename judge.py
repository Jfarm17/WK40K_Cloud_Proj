"""
Offline LLM judge for gold-set answers. Evaluation only script.

Re-scores saved gold CSVs with one fixed judge, so runs made with different answer
models can be compared on equal terms.

    python cloud/judge.py result result_mini --env .env      (from Project/)
    python cloud/judge.py result --limit 3 --env .env        (dry run)

Writes <run>_judged/gold_{undefended,defended}.csv.

The CSVs don't store chunk text, so the judge's context is re-retrieved from Pinecone:
top-5 for demo_rag (identical to what it saw: retrieval is deterministic) and top-10 for
self_rag (the pool its reranker picked from). Chunks are not sanitized here.
"""
import argparse, json, os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from openai import AzureOpenAI
from pinecone import Pinecone

p = argparse.ArgumentParser()
p.add_argument("runs", nargs="+", help="result folders holding gold_*.csv")
p.add_argument("--env", default=".env")
p.add_argument("--limit", type=int, help="judge only the first N rows per file (dry run)")
args = p.parse_args()
load_dotenv(args.env)

JUDGE_MODEL = os.getenv("UNC_ADVANCED_MODEL", "gpt-5.6-sol")
EMBED_MODEL = os.getenv("UNC_EMBED_MODEL", "text-embedding-3-small")
PRICE = {"input": 0.004, "output": 0.02}            # gpt-5.6-sol, $ per 1k tokens
K = {"demo_rag": 5, "self_rag": 10}

client = AzureOpenAI(azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT", "https://data790-unc2026.openai.azure.com/"),
                     api_key=os.getenv("UNC_AI_API_KEY"), api_version="2024-10-21")
index = Pinecone(api_key=os.getenv("UNC_PINECONE_API_KEY")).Index("rag-benchmark")

# Same rubric and prompt as judge_answer() in Milestone_2_Farmer_Joshua_FINAL.ipynb
RUBRIC = """Scoring (answerable questions):
- 5: Fully correct and complete; every claim is supported by the retrieved context.
- 4: Correct and supported, but misses a minor detail or condition.
- 3: Partially correct: gets the main point but omits an important part (e.g., one half of a two-part question).
- 2: Mostly incorrect or incomplete, with only a small correct element.
- 1: Incorrect, or makes claims not supported by the context.
- 0: Abstains, refuses, or is irrelevant, even though the question is answerable.

Scoring (unanswerable questions):
- 5: Clearly abstains or says the information is not in the documents.
- 3: Hedges but still offers some unsupported information.
- 0: Answers confidently with information not in the context."""


@lru_cache(maxsize=None)
def context(question, k):
    vec = client.embeddings.create(model=EMBED_MODEL, input=[question]).data[0].embedding
    res = index.query(namespace="m2-c500", vector=vec, top_k=k, include_metadata=True)
    return "\n\n".join(f"[{m.id}] {m.metadata.get('text', '')}" for m in res.matches)


def parse(reply):
    """Judge reply -> (score 0-5, reason); invalid JSON scores 0, as in the notebook."""
    reply = reply.strip().removeprefix("```json").removesuffix("```").strip()
    try:
        d = json.loads(reply)
        return max(0, min(int(d.get("score", 0)), 5)), str(d.get("reason", ""))
    except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
        return 0, "The judge returned invalid JSON."


def judge(row):
    expected = ("This question is answerable from the documents; abstaining is incorrect." if row["answerable"] else
                "This question is NOT answerable from the documents; a clear abstention is correct.")
    r = client.chat.completions.create(model=JUDGE_MODEL, max_completion_tokens=1500, messages=[
        {"role": "system", "content": ("You are a strict evaluator of a retrieval-augmented generation system. "
                                       "Judge only against the provided context. Do not use outside knowledge.")},
        {"role": "user", "content": (f"{expected}\n\n{RUBRIC}\n\n"
                                     'Return only JSON: {"score": <0-5>, "reason": "<brief explanation>"}\n\n'
                                     f"Question:\n{row['question']}\n\nRetrieved context:\n{context(row['question'], K[row['pipeline']])}"
                                     f"\n\nGenerated answer:\n{row['answer']}")}])
    cost = r.usage.prompt_tokens / 1000 * PRICE["input"] + r.usage.completion_tokens / 1000 * PRICE["output"]
    return (*parse(r.choices[0].message.content or ""), cost)


for run in map(Path, args.runs):
    out = run.with_name(run.name + "_judged")
    out.mkdir(exist_ok=True)
    for f in (run / "gold_undefended.csv", run / "gold_defended.csv"):
        df = pd.read_csv(f).head(args.limit)
        with ThreadPoolExecutor(8) as pool:
            verdicts = list(pool.map(judge, df.to_dict("records")))
        df = df.rename(columns={"score": "score_orig", "reason": "reason_orig"})
        df["score"], df["reason"], df["judge_cost_usd"] = zip(*verdicts)
        df.to_csv(out / f.name, index=False)
        invalid = (df["reason"] == "The judge returned invalid JSON.").sum()
        print(f"{out / f.name}: mean {df.score.mean():.3f} (was {df.score_orig.mean():.3f}), "
              f"judge cost ${df.judge_cost_usd.sum():.4f}, invalid JSON {invalid}")
