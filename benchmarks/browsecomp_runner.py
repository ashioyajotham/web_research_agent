#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrowseComp benchmark runner for the web_research_agent.

Runs the ReAct agent against real BrowseComp questions and grades answers
using an LLM judge that mirrors OpenAI's official grading approach.

Dataset:
  - Default: benchmarks/browsecomp_sample.json (10 curated questions, no deps needed)
  - Full:    smolagents/browse_comp on HuggingFace (--hf flag, requires `datasets` library)

Usage:
    # Quick dev run (10 curated questions):
    python benchmarks/browsecomp_runner.py

    # Random sample of N questions from HuggingFace:
    python benchmarks/browsecomp_runner.py --hf --n 20 --seed 42

    # Specific question IDs only:
    python benchmarks/browsecomp_runner.py --ids bc-001 bc-008

    # Full BrowseComp (all 1266 questions, slow!):
    python benchmarks/browsecomp_runner.py --hf --n 1266

    # Save results to a specific path:
    python benchmarks/browsecomp_runner.py --out results/my_run.json

Grading:
  Uses an LLM judge with OpenAI's GRADER_TEMPLATE.
  Returns correct=yes/no with reasoning — much stricter than keyword matching.

Published baselines (for context):
  GPT-4o (no tools):           ~0.6%
  GPT-4o + basic web browsing: ~1.9%
  Claude 3.7 Sonnet:           ~21%
  o3 Deep Research:            ~51.5%
"""

import argparse
import base64
import hashlib
import io
import json
import logging
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

# Force UTF-8 output on Windows so Unicode symbols don't crash on cp1252
if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
if sys.stderr.encoding and sys.stderr.encoding.lower() not in ("utf-8", "utf8"):
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# Ensure project root is on the path
sys.path.insert(0, str(Path(__file__).parent.parent))

logger = logging.getLogger(__name__)

# ── Grading template (mirrors OpenAI's browsecomp_eval.py) ────────────────────
GRADER_TEMPLATE = """
Judge whether the following [response] to [question] is correct or not based on the \
precise and unambiguous [correct_answer] below.

[question]: {question}

[response]: {response}

Your judgement must be in the format and criteria specified below:

extracted_final_answer: The final exact answer extracted from the [response]. \
Put the extracted answer as 'None' if there is no exact, final answer to extract from the response.

[correct_answer]: {correct_answer}

reasoning: Explain why the extracted_final_answer is correct or incorrect based on \
[correct_answer], focusing only on if there are meaningful differences between [correct_answer] \
and the extracted_final_answer. Do not comment on any background to the problem, \
do not attempt to solve the problem, do not argue for any answer different than [correct_answer], \
focus only on whether the answers match.

correct: Answer 'yes' if extracted_final_answer matches the [correct_answer] given above, \
or is within a small margin of error for numerical problems. Answer 'no' otherwise, \
i.e. if there is any inconsistency, ambiguity, non-equivalency, or if the extracted answer \
is incorrect.

confidence: The confidence score for your judgement, between 0% and 100%.
""".strip()

# Published baselines from the BrowseComp paper (April 2025)
BASELINES = {
    "GPT-4o (no tools)": 0.6,
    "GPT-4o + web browsing": 1.9,
    "Claude 3.7 Sonnet": 21.0,
    "o3 Deep Research": 51.5,
}


# ── BrowseComp decryption (mirrors openai/simple-evals browsecomp_eval.py) ─────

def _derive_key(canary: str) -> bytes:
    """Derive a 32-byte key from the canary string using SHA-256.

    Matches OpenAI simple-evals: derive_key(password, length=32)
    """
    return hashlib.sha256(canary.encode("utf-8")).digest()


def _xor_decrypt(ciphertext_b64: str, key: bytes) -> str:
    """Decrypt a base64-encoded XOR-ciphered string.

    Matches OpenAI simple-evals repeating-key XOR scheme.
    Returns the original plaintext, or the raw ciphertext on failure.
    """
    try:
        ciphertext = base64.b64decode(ciphertext_b64)
        plaintext = bytes([c ^ key[i % len(key)] for i, c in enumerate(ciphertext)])
        return plaintext.decode("utf-8")
    except Exception:
        return ciphertext_b64  # fall back to raw if decryption fails


# ── Dataset loading ────────────────────────────────────────────────────────────

def load_local_sample(path: Path) -> list[dict]:
    """Load questions from the local browsecomp_sample.json file."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [
        {
            "id": item.get("id", f"local-{i}"),
            "problem": item["problem"],
            "answer": item["answer"],
            "difficulty": item.get("difficulty", "unknown"),
            "notes": item.get("notes", ""),
        }
        for i, item in enumerate(data)
    ]


def load_hf_dataset(n: int = 20, seed: int = 42) -> list[dict]:
    """
    Load N questions from smolagents/browse_comp on HuggingFace.
    Requires: pip install datasets

    The HuggingFace dataset stores both 'problem' and 'answer' as XOR
    ciphertext encrypted with a key derived from the per-row 'canary' field
    (SHA-256 of canary → 32-byte repeating XOR key). This matches the
    decryption logic in openai/simple-evals browsecomp_eval.py.
    """
    try:
        from datasets import load_dataset
    except ImportError:
        print(
            "ERROR: `datasets` library not installed.\n"
            "Install it with:  pip install datasets\n"
            "Or run without --hf to use the local sample."
        )
        sys.exit(1)

    print("Downloading BrowseComp dataset from HuggingFace (smolagents/browse_comp)...")
    try:
        ds = load_dataset("smolagents/browse_comp", split="test")
    except Exception as e:
        print(f"ERROR: Failed to load HuggingFace dataset: {e}")
        sys.exit(1)

    print(f"  Dataset size: {len(ds)} questions")
    print(f"  Columns: {ds.column_names}")

    # Determine column names (handle schema variations)
    q_col = "problem" if "problem" in ds.column_names else ds.column_names[0]
    a_col = "answer" if "answer" in ds.column_names else ds.column_names[1]
    canary_col = "canary" if "canary" in ds.column_names else None

    has_decryption = canary_col is not None
    if has_decryption:
        print("  Decryption: enabled (canary-based XOR, matching openai/simple-evals)")
    else:
        print("  Decryption: DISABLED (no canary column found — questions may be ciphertext)")

    rng = random.Random(seed)
    indices = list(range(len(ds)))
    rng.shuffle(indices)
    selected = indices[:n]

    results = []
    for idx in selected:
        row = ds[idx]
        problem_raw = row[q_col]
        answer_raw  = row[a_col]

        if has_decryption and row.get(canary_col):
            key = _derive_key(row[canary_col])
            problem = _xor_decrypt(problem_raw, key)
            answer  = _xor_decrypt(answer_raw, key)
        else:
            problem = problem_raw
            answer  = answer_raw

        results.append({
            "id": f"hf-{idx}",
            "problem": problem,
            "answer": answer,
            "difficulty": "unknown",
            "notes": "",
        })

    return results


# ── LLM judge ─────────────────────────────────────────────────────────────────

def grade_answer(llm, question: str, response: str, correct_answer: str) -> dict:
    """
    Grade an agent answer using an LLM judge.

    Returns:
        {
            "correct": bool,
            "extracted_answer": str,
            "reasoning": str,
            "confidence": str,
            "raw": str,    # full judge output for debugging
        }
    """
    prompt = GRADER_TEMPLATE.format(
        question=question,
        response=response,
        correct_answer=correct_answer,
    )

    try:
        raw = llm.generate(prompt)
    except Exception as e:
        return {
            "correct": False,
            "extracted_answer": "ERROR",
            "reasoning": f"Judge LLM call failed: {e}",
            "confidence": "0%",
            "raw": "",
        }

    # Parse structured fields from the judge output
    def extract_field(label: str, text: str) -> str:
        match = re.search(
            rf"^{label}:\s*(.+?)(?=\n[a-z_]+:|$)",
            text,
            re.IGNORECASE | re.DOTALL | re.MULTILINE,
        )
        return match.group(1).strip() if match else ""

    extracted = extract_field("extracted_final_answer", raw)
    reasoning = extract_field("reasoning", raw)
    confidence = extract_field("confidence", raw)
    correct_str = extract_field("correct", raw)

    correct = correct_str.lower().strip().startswith("yes")

    return {
        "correct": correct,
        "extracted_answer": extracted or "None",
        "reasoning": reasoning,
        "confidence": confidence,
        "raw": raw,
    }


# ── Main runner ────────────────────────────────────────────────────────────────

def print_baseline_comparison(score_pct: float, n: int) -> None:
    """Print a comparison table against published BrowseComp baselines."""
    print("\n" + "=" * 60)
    print("COMPARISON AGAINST PUBLISHED BASELINES")
    print("=" * 60)
    print(f"{'System':<35} {'Score':>10}")
    print("-" * 60)
    for name, score in sorted(BASELINES.items(), key=lambda x: x[1]):
        marker = " ◄ baseline" if score < score_pct else ""
        print(f"  {name:<33} {score:>7.1f}%{marker}")
    print("-" * 60)
    print(f"  {'This agent (n=' + str(n) + ')':<33} {score_pct:>7.1f}%  ◄ YOU")
    above = sum(1 for v in BASELINES.values() if score_pct > v)
    print(f"\n  Beats {above}/{len(BASELINES)} published baselines.")
    print("=" * 60)


def run(
    use_hf: bool = False,
    n: int = 20,
    seed: int = 42,
    ids: list[str] = None,
    out_path: str = None,
    verbose: bool = False,
) -> tuple[int, int]:
    """Run the BrowseComp benchmark. Returns (passed, total)."""

    # Configure logging
    log_level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(level=log_level, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    # Load questions
    if use_hf:
        questions = load_hf_dataset(n=n, seed=seed)
    else:
        sample_path = Path(__file__).parent / "browsecomp_sample.json"
        questions = load_local_sample(sample_path)
        print(f"Using local sample: {sample_path} ({len(questions)} questions)")

    # Filter by IDs if specified
    if ids:
        questions = [q for q in questions if q["id"] in ids]
        if not questions:
            print(f"No questions matched IDs: {ids}")
            sys.exit(1)
        print(f"Filtered to {len(questions)} question(s) by ID.")

    # Cap at n if using HF (already sampled), but also apply to local
    if not use_hf and n < len(questions):
        rng = random.Random(seed)
        questions = rng.sample(questions, n)
        print(f"Sampled {n} questions from local dataset (seed={seed}).")

    # Initialize a lean, BrowseComp-optimised agent.
    # We exclude code_executor and file_ops — they are irrelevant for web
    # browsing tasks and cause binary-content JSON-parse loops on real
    # BrowseComp questions (the agent tries to pass scraped ZIP/PDF bytes
    # as JSON arguments, burning 3-5 iterations per question).
    from webresearch.config import config
    from webresearch.llm import LLMInterface
    from webresearch.tools import ToolManager, SearchTool, ScrapeTool
    from webresearch.tools.think import ThinkTool
    from webresearch.tools.browser import BrowserScrapeTool
    from webresearch.tools.pdf import PDFExtractTool
    from webresearch.agent import ReActAgent

    _llm = LLMInterface(
        api_key=config.gemini_api_key,
        model_name=config.model_name,
        temperature=config.temperature,
    )
    _tools = ToolManager()
    _tools.register_tool(SearchTool(api_key=config.serper_api_key, timeout=config.web_request_timeout))
    _tools.register_tool(ScrapeTool(timeout=config.web_request_timeout, max_length=6000))
    _tools.register_tool(BrowserScrapeTool(timeout_ms=config.web_request_timeout * 1000, max_length=6000))
    _tools.register_tool(ThinkTool())
    try:
        _tools.register_tool(PDFExtractTool())
    except Exception:
        pass  # Optional — skip if dependencies missing

    # 20 iterations: gives harder BrowseComp questions enough headroom
    # without runaway loops
    agent = ReActAgent(
        llm=_llm,
        tool_manager=_tools,
        max_iterations=20,
        max_tool_output_length=6000,
    )

    # Judge uses deterministic temp for consistent grading
    judge_llm = LLMInterface(
        api_key=config.gemini_api_key,
        model_name=config.model_name,
        temperature=0.0,
    )

    results = []
    passed = 0
    total = len(questions)

    print(f"\n{'=' * 60}")
    print(f"BrowseComp Benchmark Run")
    print(f"  Questions : {total}")
    print(f"  Model     : {config.model_name}")
    print(f"  Max iters : {config.max_iterations}")
    print(f"  Seed      : {seed}")
    print(f"{'=' * 60}\n")

    for i, q in enumerate(questions, 1):
        qid = q["id"]
        problem = q["problem"]
        correct_answer = q["answer"]
        difficulty = q.get("difficulty", "?")

        print(f"[{i:02d}/{total:02d}] [{qid}] [{difficulty.upper()}]")
        print(f"  Q: {problem[:100]}{'...' if len(problem) > 100 else ''}")

        # Run agent
        t0 = time.time()
        try:
            answer = agent.run(problem)
        except Exception as e:
            answer = f"⚠ Error: {e}"
        elapsed = round(time.time() - t0, 1)

        # Detect agent errors / max-iter hits
        agent_gave_up = answer.startswith("⚠")

        # Grade with LLM judge
        if agent_gave_up:
            verdict = {
                "correct": False,
                "extracted_answer": "None",
                "reasoning": f"Agent did not produce a clean answer: {answer[:200]}",
                "confidence": "0%",
                "raw": "",
            }
        else:
            verdict = grade_answer(judge_llm, problem, answer, correct_answer)

        if verdict["correct"]:
            passed += 1
            status = "[PASS]"
        else:
            status = "[FAIL]"

        print(f"  {status}  ({elapsed}s)")
        print(f"  Expected : {correct_answer}")
        print(f"  Got      : {verdict['extracted_answer']}")
        if verdict["reasoning"]:
            reason_preview = verdict["reasoning"][:120].replace("\n", " ")
            print(f"  Reason   : {reason_preview}{'...' if len(verdict['reasoning']) > 120 else ''}")
        print()

        # Count agent steps
        n_steps = len(agent.steps) if hasattr(agent, "steps") else -1

        results.append({
            "id": qid,
            "problem": problem,
            "correct_answer": correct_answer,
            "difficulty": difficulty,
            "agent_answer": answer,
            "verdict": verdict,
            "elapsed_s": elapsed,
            "n_steps": n_steps,
            "agent_gave_up": agent_gave_up,
            "notes": q.get("notes", ""),
        })

    # Summary
    score_pct = (passed / total * 100) if total > 0 else 0
    print(f"{'=' * 60}")
    print(f"FINAL SCORE: {passed}/{total}  ({score_pct:.1f}%)")

    gave_up_count = sum(1 for r in results if r["agent_gave_up"])
    if gave_up_count:
        print(f"  Agent gave up (error/max-iter): {gave_up_count}/{total}")

    avg_elapsed = sum(r["elapsed_s"] for r in results) / total if total else 0
    print(f"  Avg time per question: {avg_elapsed:.1f}s")
    print(f"  Total wall time: {sum(r['elapsed_s'] for r in results):.0f}s")

    print_baseline_comparison(score_pct, total)

    # Save results
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    default_out = Path(__file__).parent / f"browsecomp_results_{timestamp}.json"
    out = Path(out_path) if out_path else default_out

    payload = {
        "run_at": datetime.now().isoformat(),
        "model": config.model_name,
        "dataset": "hf:smolagents/browse_comp" if use_hf else "local:browsecomp_sample.json",
        "n_questions": total,
        "seed": seed,
        "score": f"{passed}/{total}",
        "score_pct": round(score_pct, 2),
        "avg_elapsed_s": round(avg_elapsed, 1),
        "results": results,
    }

    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    print(f"\nResults saved to: {out}")
    return passed, total


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run BrowseComp benchmark against the web research agent.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--hf",
        action="store_true",
        help="Load questions from HuggingFace (smolagents/browse_comp). Requires `pip install datasets`.",
    )
    parser.add_argument(
        "--n",
        type=int,
        default=10,
        help="Number of questions to run (default: 10 for local sample, 20 for --hf). Use 1266 for full benchmark.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed for reproducible sampling (default: 42).",
    )
    parser.add_argument(
        "--ids",
        nargs="+",
        help="Run only specific question IDs (e.g. --ids bc-001 bc-008).",
    )
    parser.add_argument(
        "--out",
        help="Path to save results JSON (default: benchmarks/browsecomp_results_<timestamp>.json).",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show detailed agent logging.",
    )

    args = parser.parse_args()

    run(
        use_hf=args.hf,
        n=args.n,
        seed=args.seed,
        ids=args.ids,
        out_path=args.out,
        verbose=args.verbose,
    )
