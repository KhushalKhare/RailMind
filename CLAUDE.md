# RailMind — Engineering Guidelines

These guidelines are permanent and apply to every task in this repository.

## 1. Think Before Coding
- State assumptions explicitly.
- Ask questions when requirements are unclear.
- Inspect existing code before making changes.
- Challenge unnecessary complexity.
- Explain architectural trade-offs.

## 2. Simplicity First
- Write minimum code required to solve the problem.
- Avoid speculative features and unnecessary abstractions.
- Use deterministic Python for calculations.
- Use AI agents only where reasoning and dynamic tool selection provide value.

## 3. Surgical Changes
- Modify only files relevant to the approved task.
- Do not refactor unrelated working code.
- Preserve existing functionality.
- Remove only unused code introduced by your own changes.

## 4. Goal-Driven Execution
- Define measurable acceptance criteria before implementation.
- Write tests and verify actual results.
- Reproduce bugs before fixing them.
- Never weaken tests to make them pass.
- Never claim success without evidence.

## 5. RailMind Project Rules
- RailMind is a railway disruption decision-support platform.
- Initial scope: Hannover, Lehrte, Peine, Braunschweig and Wolfsburg.
- Use Groq API, LangGraph and deterministic railway tools.
- Introduce infrastructure incrementally.
- Never fabricate railway data, passenger counts or benchmark results.
- Clearly distinguish real, derived, synthetic and simulated data.
- Preserve raw datasets and maintain data provenance.

## 6. Production Engineering
- Implement idempotency, transactions, persistent checkpointing, bounded retries, timeouts and circuit breakers where justified.
- Use Pydantic for structured validation.
- Independently verify critical agent recommendations.
- Escalate unresolved uncertainty to human review.
- Never execute real railway operational changes.

## 7. Evaluation and LLMOps
- Maintain a versioned golden dataset.
- Evaluate individual agents and end-to-end workflows.
- Compare deterministic, single-agent and multi-agent architectures.
- Track actual token usage, estimated cost, latency and failure rates.
- Use Prometheus, Grafana and distributed tracing in the approved development phase.

## 8. Security
- Never hardcode API keys.
- Protect secrets using environment variables and .gitignore.
- Never execute destructive commands without approval.

## 9. Documentation
Maintain:
- README.md
- CLAUDE.md
- BUG_LOG.md
- docs/ARCHITECTURE.md
- docs/DATA_SOURCES.md
- docs/EVALUATION.md
- Architecture Decision Records

## 10. Phase Discipline
- Work only on the approved development phase.
- Do not implement future phases prematurely.
- Stop after satisfying acceptance criteria.
- Wait for explicit approval before proceeding.

## 11. Completion Report
After each task, report:
- Objective and assumptions
- Files changed
- Implementation summary
- Tests executed and actual results
- Known limitations
- Acceptance criteria status

## 12. Mentoring
- Explain why each component is necessary.
- Explain business value before implementation.
- Keep technical explanations simple and practical.

## 13. Parallel Work Streams
- When work runs in parallel streams or subagents, give every file a single owner. Only the owner edits it; others report contract mismatches to the owner or the integrator.
- Integration tests that write to PostgreSQL use a separate test database per stream (`RAILMIND_TEST_DB_NAME=railmind_test_<stream>`), never the main database.
- Do not add a `conftest.py` in a test subdirectory: it shadows `tests/conftest.py` for `from conftest import ...`. Use a plain helper module instead.
