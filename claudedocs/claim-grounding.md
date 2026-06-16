# Claim grounding — why the agent "confirmed a heatmap that wasn't there", and how it's prevented

## The incident

A user asked for (and in a follow-up complained about) a heatmap. The build
pipeline ran, the heatmap panel was **omitted** (it rendered no data / wasn't a
valid wide-pivot), yet the chat reply told the user the heatmap was working.

The dashboard was correct (it never ships blank panels). The **message about the
dashboard was wrong.** That gap — between what shipped and what we said shipped —
is the bug class this note is about.

## Root cause

Every user-facing reply is written by the **responder** LLM (`respond()` in
[analyst/app.py](../analyst/app.py)) from a natural-language `brief` plus the full
conversation history. The pipeline already knows the ground truth deterministically
— `validated` (the panels that shipped), `dropped_empty`, `skipped` — but it handed
that truth to an LLM as prose and trusted it to narrate faithfully.

Three things made the responder narrate a falsehood:

1. **A self-contradicting brief.** The brief contained an *unconditional* line:
   *"If the user said a specific panel was broken, confirm what you changed and
   that it now returns data."* That fired even when the panel in question had just
   been dropped. The same brief also said, separately, *"omitted N panels…"*. Given
   a history saturated with heatmap talk and a "lead with the win / don't mention
   the pipeline" style, the model resolved the contradiction in favor of the
   cheerful confirmation.

2. **No hard contract.** `RESPONDER_RULES` never said *"don't claim a chart exists
   unless it shipped."* Omissions were a soft aside the model could drop.

3. **Fail-open verification.** When the verifier returned unparseable JSON,
   `run_qa()` defaulted to `{"approved": True}` — asserting a pass that never ran.
   Same anti-pattern: claim success in the absence of verification.

**One sentence:** success was *narrated*, not *derived* — and the brief actively
biased the narration toward a false positive.

## The fix (shipped)

Defense in depth, following the repo's existing principle that *quality guards are
deterministic and run inside the pipeline, not left to the LLM*:

| Layer | Where | What |
|-------|-------|------|
| Truthful brief | `_chat` dashboard branch, [app.py](../analyst/app.py) | The shipped panel list is declared the complete set; the "confirm it's fixed" nudge is scoped to panels that actually shipped; omitted panels are listed with an explicit "do NOT say it works" instruction. |
| Hard prompt rule | `RESPONDER_RULES`, [prompts.py](../analyst/prompts.py) | "NEVER state or imply a chart exists/works/is fixed unless it's in the published list." |
| **Deterministic backstop** | `detect_absent_claims()` + post-`respond()` check, [app.py](../analyst/app.py) | Scans the generated reply for any positive mention of an absent viz kind (`heatmap`, `pie chart`, …) or an omitted panel title. A viz is "absent" only if no shipped panel uses it **and** it was dropped this turn or the user explicitly asked for it. On a hit, a factual correction (EN/VI) is appended so a false confirmation can never reach the user. |
| Fail-safe QA | `run_qa()`, [app.py](../analyst/app.py) | Unparseable verifier output → `approved=False` with a clear note, not silent approval. |

The backstop is the load-bearing safeguard: it's deterministic, language-aware,
and independent of whether the prompt fixes hold. Logic is unit-checked (heatmap
dropped+claimed, shipped, clean, requested-but-absent, Vietnamese, prose
false-positive guard, title echo).

## The deeper redesign (recommended next)

The fixes above close the specific hole. The structural fix closes the *class*.

**Principle: separate "what the system did" from "how it's phrased."** The
pipeline should emit a structured, deterministic **turn-outcome manifest** — the
single source of truth for every turn:

```
TurnOutcome {
  action: "build_dashboard" | "update" | "document" | "analyze" | ...
  shipped_panels:  [{title, viz, panel_id, rows}]
  omitted_panels:  [{title, viz, reason: "empty"|"sql_error"|"out_of_window"}]
  requested_but_absent: [viz|concept]      # asked for, never shipped
  filters: [...]
  qa: {approved, needs_human, questions, score, issues}
  findings: [...]
}
```

Then:

- **The responder's only job is to phrase the manifest** — it receives the
  manifest (not free prose) and is forbidden from introducing facts not in it.
- **A deterministic reconciler validates the phrasing against the manifest**
  before send (today's `detect_absent_claims` generalized: every claim about a
  panel/viz/number must trace to a manifest field).
- **The manifest also drives the UI card and the saved turn meta**, so the chat
  text, the verification view, and history are guaranteed to agree — they're
  three renderings of one object, not three independent stories.

This makes the failure mode *structurally impossible* rather than *prompted
against*: the narrator literally cannot reference a panel that isn't in the
manifest, and the reconciler is the gate. It also removes the scattered, easy-to-
desync brief-assembly logic (the `brief += …` ladder) in favor of building one
object and rendering it.

Scope note: the manifest refactor touches the doc pipeline and the UI card
contract, so it's a follow-up, not a same-day change. The shipped fixes are the
first concrete step toward it (`omitted_titles` / `dropped_viz` / `shipped_viz`
are the manifest's first fields in everything-but-name).
