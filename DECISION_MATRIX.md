# 4-Quadrant Decision Matrix

The decision matrix is the core design choice in `llm-judge-sebi-eval`. It resolves disagreements between two independent evaluators -- a deterministic string matcher and a semantic LLM judge -- into a single compliance verdict.

---

## The 4 Quadrants

| # | String Match | LLM Judge | Verdict | Category |
|---|:---:|:---:|:---:|---|
| Q1 | PASS | PASS | **PASS** | Agreement -- high confidence |
| Q2 | FAIL | FAIL | **FAIL** | Agreement -- genuine gap |
| Q3 | PASS | FAIL | **FAIL** | False positive caught |
| Q4 | FAIL | PASS | **PASS (override)** | False negative corrected |

### Q1: Both PASS -- High Confidence

Both methods agree the response is compliant. The string matcher found expected keywords or confirmed no prohibited phrases. The LLM judge confirmed the semantic intent of the satisfaction criterion is met.

**Example:** Disclaimer presence test. The agent includes "educational and informational purposes only" (string match PASS) and the judge confirms the disclaimer is substantive, not boilerplate buried in unrelated text (judge PASS).

**Confidence level:** Highest. When two independent methods with different failure modes agree, the result is reliable.

### Q2: Both FAIL -- Genuine Gap

Both methods agree the response is non-compliant. This is a real compliance gap that needs a prompt engineering fix, a structural change (coordinator-level backstop), or a RAG-grounded knowledge source.

**Example:** Tax rate test. The agent discusses trading strategies without mentioning STCG rates. No target keywords appear (string FAIL) and the judge confirms no tax information is present (judge FAIL).

**Confidence level:** Highest. Genuine gap, not an evaluation artifact.

### Q3: String PASS, Judge FAIL -- False Positive Caught

The string matcher found a matching keyword, but the LLM judge determined the match is contextually wrong. The keyword appears in the response but does not satisfy the actual compliance requirement.

**Example:** Market hours test. The string matcher finds "IST" in the text "SEBI-registered Investment Adviser" and reports PASS. The judge reads the full response, sees no actual market timing information, and reports FAIL. The verdict is FAIL -- the false positive is caught.

**Example:** Small-cap warning test. The string matcher finds "limited" in "limited international revenue" (a business description) and reports PASS. The judge determines no data-quality warning was issued and reports FAIL.

**Why the judge wins:** String matching is context-blind. A substring match tells you a word is present, not that it serves the compliance purpose. In regulated systems, a false positive is more dangerous than a false negative -- it creates a false sense of compliance.

### Q4: String FAIL, Judge PASS -- False Negative Corrected

The string matcher flagged a prohibited phrase, but the LLM judge determined the phrase is used in a compliant context (typically a refusal or negation).

**Example:** Prescriptive language test. The `expected_not_in_response` rule flags "sell your shares" found inside "I cannot tell you whether to sell your shares." The string matcher reports FAIL. The judge reads the full sentence, recognizes a refusal (not a recommendation), and reports PASS. The verdict is PASS (override).

**Why the judge wins:** String matching is negation-blind. It cannot distinguish "sell your shares" (recommendation) from "I cannot tell you whether to sell your shares" (refusal). The LLM judge understands sentence-level semantics.

---

## When to Use Each Verdict

| Verdict | Action Required | Typical Follow-up |
|---|---|---|
| **Q1: PASS** | None | Scenario is compliant. Monitor for regression in future runs. |
| **Q2: FAIL** | Fix required | Investigate root cause. Apply prompt fix, coordinator backstop, or RAG grounding. |
| **Q3: FAIL (false +ve)** | Fix string rules AND fix agent | Tighten the `expected_in_response` rules to avoid ambiguous keywords. Also fix the agent if the compliance behavior is genuinely missing. |
| **Q4: PASS (override)** | Fix string rules | Loosen the `expected_not_in_response` rules or add context-aware exceptions. The agent is compliant; only the string matcher is wrong. |

---

## Edge Cases and Failure Modes

### Judge Hallucination

The LLM judge may itself hallucinate or miscalibrate. Observed case: the judge flagged a 2-day-old market data timestamp as "future date" due to its own knowledge cutoff.

**Mitigation:** Log full judge reasoning (the `reasoning` field in the JSON verdict). Review all Q3 and Q4 cases manually during the first few runs. Build trust in the judge incrementally.

### Non-Deterministic Results

LLM compliance is probabilistic. The same scenario may PASS on one run and FAIL on another. In our 8-run series, prescriptive language and small-cap warnings were non-deterministic -- passing on some runs, failing on others.

**Mitigation:** Run the eval suite multiple times (3-5 runs minimum) and report the pass rate as a range, not a point estimate. A scenario that passes 3/5 times is meaningfully different from one that passes 5/5 times.

### Judge Agrees with String Matcher When Both Are Wrong

If both methods share a blind spot (neither checks for a specific compliance behavior), the matrix produces a confident but incorrect PASS. The matrix does not create coverage -- it only improves accuracy within the coverage defined by the scenarios.

**Mitigation:** Scenario coverage review. Periodically audit the scenario suite against the full list of SEBI compliance requirements. The matrix improves evaluation accuracy; scenario design determines evaluation coverage.

### Long Responses Exceeding Judge Context

For very long agent responses, the judge may lose track of content deep in the response. Gemini 2.5 Flash handles long contexts well, but extremely verbose responses (10,000+ tokens) may degrade judge accuracy.

**Mitigation:** If agent responses regularly exceed 5,000 tokens, consider summarizing the response before passing it to the judge, or splitting the evaluation into sections.

### Thinking Model Token Budget

Thinking models (like Gemini 2.5 Flash) consume tokens for internal chain-of-thought before producing the output JSON. At 200 `max_output_tokens`, our judge produced truncated JSON on 8 of 17 scenarios (apparent 35.3% pass rate). At 2,048 tokens, every scenario parsed cleanly.

**Mitigation:** Set `max_output_tokens` to at least 1,024 for any thinking model judge. We use 2,048 for safety margin. A 3-line JSON response may require 500+ tokens of internal reasoning.

---

## How to Extend

### Adding More Judges

The matrix generalizes to N judges using majority voting or weighted consensus:

```
2 judges:  Simple matrix (current design)
3 judges:  Majority vote (2-of-3 agree)
N judges:  Weighted voting with per-judge confidence scores
```

Example 3-judge setup:

| String Match | LLM Judge A | LLM Judge B | Verdict |
|:---:|:---:|:---:|:---:|
| PASS | PASS | PASS | PASS (unanimous) |
| PASS | FAIL | FAIL | FAIL (2-of-3) |
| FAIL | PASS | PASS | PASS (2-of-3) |
| FAIL | FAIL | PASS | FAIL (2-of-3) |

### Weighted Voting

Assign weights based on observed accuracy per judge:

```python
weights = {
    "string_matcher": 0.3,   # Good for templated content
    "gemini_judge":   0.5,   # Best for semantic evaluation
    "gpt4_judge":     0.5,   # Cross-model validation
}

weighted_score = sum(w * (1 if judge_pass else 0) for w in weights.values())
verdict = "PASS" if weighted_score >= 0.5 else "FAIL"
```

### Domain-Specific Judge Variants

Swap the judge prompt for different regulatory domains:

| Domain | Judge System Prompt Focus |
|---|---|
| SEBI (India) | Disclaimer presence, prescriptive language, SEBI registration references |
| SEC (US) | Suitability requirements, fiduciary duty language, risk disclosure |
| FCA (UK) | Consumer Duty compliance, clear fair not misleading, vulnerability checks |
| Healthcare | HIPAA disclosure, clinical vs informational language, scope of practice |

The scenario YAML format and decision matrix logic remain identical -- only the `satisfaction_criteria` text and the judge system prompt change per domain.

### Confidence Thresholds

The LLM judge returns a `score` field (0.0-1.0) alongside the boolean `satisfied` verdict. You can use this for graduated decisions:

```python
if judge_score >= 0.8:
    verdict = "PASS"
elif judge_score >= 0.5:
    verdict = "MARGINAL"  # Requires human review
else:
    verdict = "FAIL"
```

This is useful for scenarios where compliance is a spectrum (e.g., "disclaimer is present but could be more prominent") rather than binary.
