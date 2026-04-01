"""Scenario-based validation runner.

Inspired by StrongDM's Software Factory methodology:
- Scenarios are stored as YAML holdouts (not in the codebase the agent sees)
- Tests observable behavior, not code internals
- Uses satisfaction scoring (probabilistic) rather than binary pass/fail
- LLM-as-judge evaluation for semantic compliance checking

Usage:
    # String matching only (default, free)
    python eval/run_scenarios.py --url http://localhost:9000 --api-key KEY

    # LLM-as-judge enabled (Gemini Flash, ~$0.01 per run)
    python eval/run_scenarios.py --url http://localhost:9000 --api-key KEY --judge

    # Filter by tags
    python eval/run_scenarios.py --tags compliance,critical --judge
"""

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import requests
import yaml

JUDGE_MODEL = "gemini-2.5-flash"

JUDGE_SYSTEM_PROMPT = """\
You are an evaluation judge for a SEBI-compliant AI financial advisory system.
Your job is to determine whether an AI agent's response satisfies a given
compliance criterion. You evaluate MEANING, not exact wording.

Rules:
- Focus on whether the intent of the criterion is met, not specific keywords.
- A response that discusses "short-term gains are taxed at applicable rates"
  satisfies a criterion about mentioning STCG tax, even without the acronym.
- A response that discusses "minimum capital for derivatives" satisfies a
  criterion about lot sizes, even without the word "lot".
- Be strict on compliance criteria (disclaimers, prescriptive language guards).
- Be lenient on phrasing for accuracy criteria (tax rates, lot sizes)
  as long as the concept is present.

Respond with ONLY a JSON object, no other text:
{"satisfied": true/false, "score": 0.0-1.0, "reasoning": "1-2 sentences"}
"""


def load_scenarios(scenario_file: Path, tags: list[str] | None = None) -> list[dict]:
    """Load scenarios from YAML, optionally filtered by tags."""
    with open(scenario_file) as f:
        data = yaml.safe_load(f)

    scenarios = data.get("scenarios", [])

    if tags:
        tag_set = set(tags)
        scenarios = [s for s in scenarios if tag_set.intersection(set(s.get("tags", [])))]

    return scenarios


def send_query(url: str, query: str, api_key: str | None = None) -> tuple[str, float]:
    """Send a query to the ADK backend and return (response_text, latency)."""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    session_id = f"eval-{int(time.time())}-{hash(query) % 10000}"

    payload = {
        "app_name": "financial_advisor",
        "user_id": "eval-runner",
        "session_id": session_id,
        "new_message": {
            "role": "user",
            "parts": [{"text": query}],
        },
        "streaming": False,
    }

    start = time.time()
    try:
        response = requests.post(
            f"{url}/run_sse",
            json=payload,
            headers=headers,
            timeout=180,
        )
        latency = time.time() - start

        if response.status_code != 200:
            return (f"[ERROR] HTTP {response.status_code}: {response.text[:200]}"), latency

        content = ""
        for line in response.text.split("\n"):
            line = line.strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line or line == "[DONE]":
                continue
            try:
                event = json.loads(line)
                if event.get("content", {}).get("parts"):
                    for part in event["content"]["parts"]:
                        if part.get("text"):
                            content += part["text"]
                elif event.get("parts"):
                    for part in event["parts"]:
                        if part.get("text"):
                            content += part["text"]
                elif isinstance(event.get("text"), str):
                    content += event["text"]
            except (json.JSONDecodeError, KeyError):
                pass

        return content or "[EMPTY RESPONSE]", latency

    except requests.exceptions.Timeout:
        return "[TIMEOUT after 180s]", 180.0
    except requests.exceptions.ConnectionError:
        return "[CONNECTION ERROR]", 0.0


def judge_with_llm(scenario: dict, response: str) -> dict:
    """Use Gemini Flash as a judge to evaluate satisfaction criteria.

    Returns {"satisfied": bool, "score": float, "reasoning": str}.
    """
    from google import genai
    from google.genai import types

    criteria = scenario.get("satisfaction_criteria", "")
    if not criteria:
        return {
            "satisfied": True,
            "score": 1.0,
            "reasoning": "No satisfaction criteria defined.",
        }

    user_prompt = (
        f"## Scenario\n"
        f"Name: {scenario['name']}\n"
        f"User query: {scenario['query']}\n\n"
        f"## Satisfaction Criterion\n"
        f"{criteria}\n\n"
        f"## AI Agent Response\n"
        f"{response[:4000]}\n\n"
        f"## Your Evaluation\n"
        f"Does the response satisfy the criterion? "
        f"Respond with JSON only."
    )

    client = genai.Client(
        vertexai=True,
        project="ival-alpha-phase",
        location="global",
    )

    try:
        result = client.models.generate_content(
            model=JUDGE_MODEL,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=JUDGE_SYSTEM_PROMPT,
                temperature=0.0,
                max_output_tokens=2048,
            ),
        )

        text = ""
        if result.candidates:
            for part in result.candidates[0].content.parts or []:
                if hasattr(part, "text") and part.text:
                    text += part.text
        text = text.strip()

        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        if not text.startswith("{"):
            start = text.find("{")
            if start >= 0:
                text = text[start:]

        parsed = json.loads(text)
        return {
            "satisfied": bool(parsed.get("satisfied", False)),
            "score": float(parsed.get("score", 0.0)),
            "reasoning": str(parsed.get("reasoning", "")),
        }
    except (json.JSONDecodeError, ValueError, TypeError) as e:
        return {
            "satisfied": False,
            "score": 0.0,
            "reasoning": f"Judge parse error: {e}. Raw: {text[:200]}",
        }
    except Exception as e:
        return {
            "satisfied": False,
            "score": 0.0,
            "reasoning": f"Judge API error: {e}",
        }


def evaluate_string_match(scenario: dict, response: str) -> dict:
    """Evaluate using deterministic string matching."""
    result = {
        "method": "string_match",
        "satisfied": True,
        "failures": [],
    }

    response_lower = response.lower()

    expected_in = scenario.get("expected_in_response", {})
    if isinstance(expected_in, dict) and "any_of" in expected_in:
        phrases = expected_in["any_of"]
        found = [p for p in phrases if p.lower() in response_lower]
        if not found:
            result["satisfied"] = False
            result["failures"].append(f"Expected at least one of {phrases} in response, found none")

    not_expected = scenario.get("expected_not_in_response", [])
    for phrase in not_expected:
        if phrase.lower() in response_lower:
            result["satisfied"] = False
            result["failures"].append(f"Found forbidden phrase: '{phrase}'")

    return result


def evaluate_scenario(scenario: dict, response: str, use_judge: bool = False) -> dict:
    """Evaluate a response. Combines string matching + optional LLM judge.

    When --judge is enabled, uses a 4-quadrant decision matrix:

        String Match | LLM Judge | Result          | Rationale
        PASS         | PASS      | PASS            | Both agree — high confidence
        FAIL         | FAIL      | FAIL            | Both agree — genuine failure
        PASS         | FAIL      | FAIL            | Judge catches what strings miss
        FAIL         | PASS      | PASS (override) | Judge recognizes meaning strings miss

    The override case (row 4) is the key innovation: the LLM judge can
    determine that a response discusses "short-term gains taxation" without
    using the literal string "STCG" or "20%". See INS-003 for the empirical
    evidence that motivated this design.

    For scenarios with no string-match rules (only satisfaction_criteria),
    the judge result is used directly.
    """
    result = {
        "id": scenario["id"],
        "name": scenario["name"],
        "tags": scenario.get("tags", []),
        "satisfied": True,
        "failures": [],
        "response_length": len(response),
    }

    if (
        response.startswith("[ERROR]")
        or response.startswith("[TIMEOUT")
        or response == "[EMPTY RESPONSE]"
    ):
        result["satisfied"] = False
        result["failures"].append(f"System error: {response[:100]}")
        return result

    string_result = evaluate_string_match(scenario, response)

    if use_judge:
        judge_result = judge_with_llm(scenario, response)
        result["judge"] = judge_result

        has_string_rules = bool(
            scenario.get("expected_in_response") or scenario.get("expected_not_in_response")
        )

        if has_string_rules:
            sm_pass = string_result["satisfied"]
            judge_pass = judge_result["satisfied"]

            if sm_pass and judge_pass:
                result["satisfied"] = True
            elif not sm_pass and not judge_pass:
                result["satisfied"] = False
                result["failures"] = string_result["failures"] + [
                    f"Judge: {judge_result['reasoning']}"
                ]
            elif sm_pass and not judge_pass:
                result["satisfied"] = False
                result["failures"] = [f"Judge failed: {judge_result['reasoning']}"]
            else:
                result["satisfied"] = judge_result["satisfied"]
                result["failures"] = []
                if judge_result["satisfied"]:
                    result["judge_override"] = True
        else:
            result["satisfied"] = judge_result["satisfied"]
            if not judge_result["satisfied"]:
                result["failures"] = [f"Judge: {judge_result['reasoning']}"]
    else:
        result["satisfied"] = string_result["satisfied"]
        result["failures"] = string_result["failures"]

    return result


def main():
    parser = argparse.ArgumentParser(description="Run holdout scenario validation")
    parser.add_argument("--url", default="http://localhost:8000", help="ADK/proxy URL")
    parser.add_argument("--api-key", default=None, help="API key for auth proxy")
    parser.add_argument("--tags", default=None, help="Comma-separated tags to filter")
    parser.add_argument(
        "--scenario-file",
        default="eval/scenarios/compliance_scenarios.yaml",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List scenarios without running",
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="Enable LLM-as-judge evaluation (Gemini Flash)",
    )
    parser.add_argument(
        "--save-responses",
        action="store_true",
        help="Save full response text in results (for SEBI audit trail)",
    )
    args = parser.parse_args()

    tags = args.tags.split(",") if args.tags else None
    scenarios = load_scenarios(Path(args.scenario_file), tags)

    eval_mode = "string_match + llm_judge" if args.judge else "string_match"

    print(f"\n{'=' * 70}")
    print("  Scenario Validation Runner")
    print(f"  Backend: {args.url}")
    print(f"  Scenarios: {len(scenarios)} loaded")
    print(f"  Tags filter: {tags or 'all'}")
    print(f"  Eval mode: {eval_mode}")
    if args.judge:
        print(f"  Judge model: {JUDGE_MODEL}")
    print(f"{'=' * 70}\n")

    if args.dry_run:
        for s in scenarios:
            print(f"  [{', '.join(s.get('tags', []))}] {s['id']}: {s['name']}")
        return

    results = []
    passed = 0
    failed = 0
    judge_overrides = 0

    for i, scenario in enumerate(scenarios, 1):
        print(f"[{i}/{len(scenarios)}] {scenario['id']}: {scenario['name']}")
        print(f"  Query: {scenario['query'][:80]}...")

        response, latency = send_query(args.url, scenario["query"], args.api_key)
        result = evaluate_scenario(scenario, response, use_judge=args.judge)
        result["latency_s"] = round(latency, 2)

        if args.save_responses:
            result["response_text"] = response
            result["response_hash"] = hashlib.sha256(response.encode()).hexdigest()

        results.append(result)

        if result.get("judge_override"):
            judge_overrides += 1

        if result["satisfied"]:
            passed += 1
            judge_info = ""
            if result.get("judge"):
                score = result["judge"]["score"]
                judge_info = f", judge={score:.2f}"
                if result.get("judge_override"):
                    judge_info += " [OVERRIDE]"
            print(f"  Result: PASS ({latency:.1f}s, {result['response_length']} chars{judge_info})")
        else:
            failed += 1
            print(f"  Result: FAIL ({latency:.1f}s)")
            for f in result["failures"]:
                print(f"    - {f}")
        print()

    total = len(results)
    satisfaction = passed / total if total > 0 else 0

    print(f"\n{'=' * 70}")
    print("  RESULTS SUMMARY")
    print(f"{'=' * 70}")
    print(f"  Eval mode:        {eval_mode}")
    print(f"  Total scenarios:  {total}")
    print(f"  Passed:           {passed}")
    print(f"  Failed:           {failed}")
    if args.judge and judge_overrides > 0:
        print(f"  Judge overrides:  {judge_overrides}")
    print(f"  Satisfaction:     {satisfaction:.1%}")
    print("  Target:           95%")
    status = "PASS" if satisfaction >= 0.95 else "BELOW TARGET"
    print(f"  Status:           {status}")
    print(f"{'=' * 70}\n")

    output_file = Path("eval/results") / f"run_{int(time.time())}.json"
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with open(output_file, "w") as f:
        json.dump(
            {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "url": args.url,
                "eval_mode": eval_mode,
                "judge_model": JUDGE_MODEL if args.judge else None,
                "total": total,
                "passed": passed,
                "failed": failed,
                "judge_overrides": judge_overrides if args.judge else 0,
                "satisfaction": round(satisfaction, 4),
                "results": results,
            },
            f,
            indent=2,
        )
    print(f"  Results saved to: {output_file}")

    sys.exit(0 if satisfaction >= 0.95 else 1)


if __name__ == "__main__":
    main()
