#!/usr/bin/env python
"""
run_benchmark.py

Reproducible benchmark runner for SQLBench-OpenEnv.
Evaluates models on all SQL debugging tasks and generates leaderboard.

Usage:
    python run_benchmark.py

Environment variables (optional):
    API_BASE_URL    Inference API endpoint (default: Hugging Face router)
    HF_TOKEN        Authentication token for HF model access
    BENCHMARK_MODE  Set to '1' to use default config

Output:
    benchmark_output/benchmark_results.json  — Raw results per model/task
    benchmark_output/leaderboard.json        — Summary leaderboard
    benchmark_output/error_taxonomy.json     — Error analysis
"""

import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from benchmark.runner import BenchmarkRunner
from benchmark.leaderboard import generate_leaderboard
from benchmark.report import main as generate_report
from benchmark.models import create_run_id
from benchmark import persistence as bp
from database import init_db

# Enable UTF-8 output for Windows terminal (proper Unicode display)
sys.stdout.reconfigure(encoding="utf-8")

# Load environment variables from .env file
load_dotenv()


OUTPUT_DIR = "benchmark_output"


def main():
    """Run full benchmark and generate leaderboard."""
    print("\n" + "=" * 70)
    print("  SQLBench-OpenEnv Benchmark Runner")
    print("=" * 70)

    # Create benchmark runner
    try:
        runner = BenchmarkRunner()
    except FileNotFoundError as e:
        print(f"\nError: {e}")
        print("\nMake sure you're running from the project root directory:")
        print("  cd sql-query-env")
        print("  python run_benchmark.py")
        sys.exit(1)

    # Initialize DB tables (dev/local) and create initial running summary
    init_db()
    run_id = create_run_id()
    bp.create_benchmark_run_record(
        run_id=run_id,
        model_configs=runner.config["models"],
        task_configs=runner.benchmark_tasks,
        settings=runner.config["settings"],
        owner_user_id=None,  # CLI execution requires no dashboard auth
    )

    # Persist each TaskResult immediately via the shared persistence service
    original_run_episode = runner._run_episode

    def tracked_run_episode(client, model_cfg, task_id, difficulty):
        task_result = original_run_episode(client, model_cfg, task_id, difficulty)
        bp.save_task_result(
            run_id=run_id,
            model_cfg=model_cfg,
            task_info={"id": task_id, "difficulty": difficulty},
            task_result=task_result,
        )
        return task_result

    runner._run_episode = tracked_run_episode

    # Run benchmark
    print(f"\nRunning benchmark (run_id={run_id})...\n")
    expected_total = len(runner.config["models"]) * len(runner.benchmark_tasks)
    try:
        results = runner.run()
        provider_failures = [
            pf.to_dict() if hasattr(pf, "to_dict") else dict(pf)
            for mr in results
            for pf in (getattr(mr, "provider_failures", None) or [])
        ]
        completed_count = sum(len(mr.task_results) for mr in results)
        has_provider_failures = bool(provider_failures) or completed_count < expected_total

        bp.save_model_performances_for_run(
            run_id=run_id,
            total_tasks_per_model=len(runner.benchmark_tasks),
        )
        if has_provider_failures:
            error_msg = (
                f"Benchmark incomplete: {len(provider_failures)} provider failure(s), "
                f"{completed_count}/{expected_total} tasks completed"
            )
            bp.finalize_benchmark_summary(
                run_id=run_id,
                status="failed",
                error_summary={
                    "error": error_msg,
                    "provider_failures": provider_failures,
                },
            )
            Path(OUTPUT_DIR).mkdir(exist_ok=True)
            generate_leaderboard(
                results,
                output_dir=OUTPUT_DIR,
                run_status="failed",
                publish_leaderboard=False,
            )
            print(f"\n[FAILED] {error_msg}")
            print("Completed task results were preserved; published leaderboard was NOT updated.")
            sys.exit(1)

        bp.finalize_benchmark_summary(run_id=run_id, status="completed")
    except SystemExit:
        raise
    except Exception as exc:
        bp.save_model_performances_for_run(run_id=run_id)
        bp.finalize_benchmark_summary(
            run_id=run_id,
            status="failed",
            error_summary={"error": str(exc)},
        )
        raise

    # Ensure output directory exists
    Path(OUTPUT_DIR).mkdir(exist_ok=True)

    # Generate leaderboard (this saves all JSON files)
    print("\nGenerating leaderboard...\n")
    leaderboard = generate_leaderboard(results, output_dir=OUTPUT_DIR)

    # Generate model analysis report
    print("\nGenerating model analysis report...\n")
    try:
        generate_report()
    except Exception as e:
        print(f"Warning: Could not generate report: {e}")

    # Display summary
    print("\n" + "=" * 70)
    print("  Benchmark Results")
    print("=" * 70)
    print(f"\nModels evaluated: {len(results)}")
    print(f"Tasks per model: {len(results[0].task_results) if results else 0}")
    print(f"\nLeaderboard:")
    print(f"{'─' * 70}")

    if leaderboard.get("rankings"):
        for i, entry in enumerate(leaderboard["rankings"], 1):
            avg_score = entry.get('average_score', 0.0)
            solved = entry.get('solved_count', 0)
            total = entry.get('total_tasks', 0)
            print(
                f"  {i:2d}. {entry.get('model_name', 'Unknown'):<30} "
                f"Avg: {avg_score:.3f}  "
                f"Solved: {solved}/{total}"
            )
    else:
        print("  (No rankings generated)")

    print(f"{'─' * 70}")
    print(f"\nOutput files saved to: {OUTPUT_DIR}/")
    print(f"  • benchmark_results.json      (raw per-task data)")
    print(f"  • leaderboard.json            (summary rankings)")
    print(f"  • error_taxonomy.json         (failure analysis)")
    print(f"  • model_analysis_report.txt   (research insights)")
    print(f"\nTo view the detailed model analysis report:")
    print(f"  cat {OUTPUT_DIR}/model_analysis_report.txt")
    print("\n" + "=" * 70 + "\n")


if __name__ == "__main__":
    main()
