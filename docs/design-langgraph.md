# Design: agent loop on LangGraph (migration step 2)

This replaces the hand-written agent loop with a LangGraph graph. Agent behaviour is unchanged: same tools, validation, state block, prompt, message loading, fixed messages, round limit and button rules. Where this file conflicts with design.md section 4 (agent loop) or the "LangChain is deferred" line, this file wins. Every other part of design.md, design-rag.md and design-deploy.md still applies.

## Files
- `app/agent/graph.py`: graph state, the three nodes, the edges, `build_graph(checkpointer)`.
- `app/agent/loop.py`: `run_agent_loop` (same signature and return as before) and `resume_after_button` (used by the two button endpoints).
- `app/agent/cards.py`: card building, moved out of `loop.py` unchanged.
- `app/data/checkpointer.py`: the checkpoint connection pool and saver. It is in `data/` because only `data/` talks to the database.

## Graph

```
START → call_llm ──has tool calls──────────────→ execute_tools → call_llm
                 ├─no tool calls, card waiting──→ await_button ──needs_reconfirm──↺
                 │                                     └─otherwise→ END
                 └─no tool calls / LLM error──────→ END
```

- `call_llm` builds the LLM input exactly like the old loop (state block, the recent messages loaded ONCE per turn, the current turn from the `messages` table) and calls `providers`. LLM errors give the same fixed messages.
- `execute_tools` is the old tool step: validate, stop at the first failure, run, build cards, update the state block after a successful search.
- `await_button` pauses with `interrupt()` when an `order_confirmation` or `cancel_confirmation` card was shown. Nothing changes data before `interrupt()`, because on resume the node runs again from the top.

State: the current turn's messages (cleared at each turn start), customer and conversation IDs, turn ID, recent messages, `shown_products`, `last_search_context`, cards, the button being waited for, the final reply, and the button result. The database session is passed in the run config, not the state, because it cannot be saved.

## Round limit
`recursion_limit = 2 × max_rounds`. One round is one `call_llm` step plus one `execute_tools` step, so 5 rounds is 10 steps. The 5th round's tools still run, and a 6th LLM call raises `GraphRecursionError`. The loop catches it, reads the cards from the last checkpoint, and sends the fixed round-limit message.

## Buttons (design.md sections 10 and 11 unchanged)
- The endpoints, request bodies and responses are unchanged. The button endpoints still never call the LLM.
- A tap resumes the graph with `Command(resume=tap)` only when the graph is paused for that exact card (same kind and same pending ID or order ID) and for the same customer. Otherwise it calls the button logic directly. Both paths run the same `confirm_order` / `confirm_cancel`, so the result is identical.
- The pending confirmation record in the database is still the real protection against double orders, expired summaries and stale cards. The interrupt only adds structure.
- A new chat message while paused starts a new run, and the pause is dropped. The old card still works through the direct path.

## Checkpoints
- `AsyncPostgresSaver` on a psycopg pool with the DIRECT Neon connection (the `+psycopg` part is removed from the URL for psycopg). Connections are checked before use because Neon suspends idle compute.
- One thread per conversation: `conv-<conversation id>`.
- Tables: `checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`. They are created by `python -m app.data.checkpointer` (LangGraph's own `setup()`), not by Alembic. `migrations/env.py` tells autogenerate to ignore them.
- Code tests and the LLM test set use an in-memory saver. The test database needs no checkpoint tables.
- The `messages` and `conversations` tables are still the source of truth for history and the state block.

## Known behaviour kept as it was (fix later, separately)
- The current customer message is sent to the LLM twice (once in the recent history, once as the current message).
- `last_search_context` is not saved between turns.
- Checkpoints are never cleaned up, so the checkpoint tables grow with every message.
