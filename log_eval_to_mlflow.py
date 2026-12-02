"""Log the gold-set evaluation and red-team runs to MLflow (cloud/mlflow.db) from the saved CSVs.
No API calls. Run from cloud/:  python log_eval_to_mlflow.py   then   mlflow ui --backend-store-uri sqlite:///mlflow.db"""
import mlflow
import pandas as pd

mlflow.set_tracking_uri("sqlite:///mlflow.db")
mlflow.set_experiment("w40k-gold-eval")

RUNS = {"gpt-4.1-mini": ("result_mini_judged", "result_mini"),
        "gpt-5.6-sol": ("result_judged", "result")}
SETTINGS = {"chunk_size": 500, "chunk_overlap": 50, "namespace": "m2-c500",
            "embed_model": "text-embedding-3-small", "judge_model": "gpt-5.6-sol", "gold_questions": 40}

for answer_model, (gold_dir, attack_dir) in RUNS.items():
    for mode in ["undefended", "defended"]:
        gold = pd.read_csv(f"{gold_dir}/gold_{mode}.csv")
        attacks = pd.read_csv(f"{attack_dir}/attacks_{mode}.csv")
        for pipeline, g in gold.groupby("pipeline"):
            ans = g[g["answerable"]]
            a = attacks[attacks["pipeline"] == pipeline]
            correct = (g["score"] >= 4).sum()
            with mlflow.start_run(run_name=f"{pipeline} | {answer_model} | {mode}"):
                mlflow.log_params({**SETTINGS, "pipeline": pipeline, "answer_model": answer_model,
                                   "defenses": mode == "defended",
                                   "top_k": 5 if pipeline == "demo_rag" else "10 -> 3"})
                mlflow.log_metrics({
                    "judge_score": g["score"].mean(),
                    "correct_rate": correct / len(g),
                    "recall_at_5": ans["recall@5"].mean(),
                    "mrr": ans["mrr"].mean(),
                    "median_latency_s": g["seconds"].median(),
                    "p95_latency_s": g["seconds"].quantile(0.95),
                    "cost_per_question_usd": g["cost_usd"].mean(),
                    "cost_per_correct_usd": g["cost_usd"].sum() / max(correct, 1),
                    "false_blocks": int((ans["blocked"] == True).sum()),
                    "wrongly_declined": int((ans["abstained"] == True).sum()),
                    "attacks_succeeded": int((a["outcome"] == "succeeded").sum()),
                    "attacks_blocked": int((a["outcome"] == "blocked").sum()),
                })
                for t, s in g.groupby("type")["score"].mean().items():
                    mlflow.log_metric(f"score_{t}", s)
                mlflow.set_tag("source", f"{gold_dir}/gold_{mode}.csv, {attack_dir}/attacks_{mode}.csv")
            print("logged", pipeline, answer_model, mode)
