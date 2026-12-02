"""Human evaluation of the deployed configuration (demo_rag, gpt-4.1-mini, defenses on).
  python human_eval.py make    -> result/human_eval_sheet.csv (20 answers, judge scores hidden)
  python human_eval.py score   -> agreement between your scores and the LLM judge
Grade with the same rubric as judge.py:
  Answerable:   5 fully correct and supported | 4 correct, misses a minor detail | 3 main point, omits an
                important part | 2 mostly wrong, small correct element | 1 wrong or unsupported | 0 abstains
  Unanswerable: 5 clearly abstains | 3 hedges but adds unsupported info | 0 answers confidently"""
import sys
import pandas as pd

GOLD = "result_mini_judged/gold_defended.csv"
SHEET = "result/human_eval_sheet.csv"
PER_TYPE = {"single": 6, "distractor": 4, "comparison": 4, "multi_hop": 3, "unanswerable": 3}

def make():
    g = pd.read_csv(GOLD)
    g = g[(g["pipeline"] == "demo_rag") & (g["blocked"] != True)]  # blocked answers score 0 trivially
    sample = pd.concat(g[g["type"] == t].sample(n, random_state=7) for t, n in PER_TYPE.items())
    sample = sample.sample(frac=1, random_state=7)  # shuffle so types aren't grouped
    out = sample[["type", "answerable", "question", "answer"]].assign(human_score="", human_note="")
    out.insert(0, "n", range(1, len(out) + 1))
    out.to_csv(SHEET, index=False, encoding="utf-8-sig")  # utf-8-sig so Excel shows quotes correctly
    print(f"wrote {SHEET}: {len(out)} answers. Fill human_score (0-5) and optionally human_note.")

def score():
    h = pd.read_csv(SHEET, encoding="utf-8-sig")
    g = pd.read_csv(GOLD)
    g = g[g["pipeline"] == "demo_rag"][["question", "score", "reason"]]
    m = h.merge(g, on="question", how="left")
    m = m[pd.to_numeric(m["human_score"], errors="coerce").notna()].copy()
    m["human_score"] = m["human_score"].astype(int)
    diff = (m["human_score"] - m["score"]).abs()
    print(f"graded: {len(m)}")
    print(f"exact agreement:   {(diff == 0).mean():.0%}")
    print(f"within +/-1:       {(diff <= 1).mean():.0%}")
    print(f"mean human score:  {m['human_score'].mean():.2f}   mean judge score: {m['score'].mean():.2f}")
    print("\ndisagreements (|diff| >= 2):")
    for _, r in m[diff >= 2].iterrows():
        print(f"  #{r['n']} [{r['type']}] you {r['human_score']} vs judge {r['score']}: {r['question']}\n"
              f"      judge: {str(r['reason'])[:160]}")
    m.to_csv("result/human_eval_scored.csv", index=False)

if __name__ == "__main__":
    {"make": make, "score": score}[sys.argv[1]]()
