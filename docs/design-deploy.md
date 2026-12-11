# Deployment: Cloudflare Pages + Render + Neon

This file records the deployment decisions for the live app. It is referenced by `CLAUDE.md` and read at the start of each session.

---

## 1. Overview

| Part | Host | Type |
|---|---|---|
| Frontend | Cloudflare Pages | Static site (built with `npm run build`, output `dist/`) |
| Backend | Render free web service | Python, started with uvicorn |
| Database | Neon | Production project (AWS us-east-2, Ohio), shared with local development |
| CI | GitHub Actions | `tests` on every push and pull request; `llm-evals` weekly and on demand (section 10) |

Render and Cloudflare Pages deploy from the `main` branch. Pushing to `dev` (or any other branch) runs CI but deploys nothing.

---

## 2. Frontend (Cloudflare Pages)

- **Build command:** `npm run build`
- **Output directory:** `dist/`
- **Root directory (Cloudflare setting):** `frontend/`
- **Environment variable (set in Cloudflare Pages settings, not committed):** `VITE_API_BASE_URL` = the Render backend URL (e.g. `https://vanija-backend.onrender.com`). This is a build-time variable — Vite bakes it into the static JS at build time.
- When `VITE_API_BASE_URL` is not set (local development), the frontend falls back to `/api`, which the Vite dev proxy handles. No code change needed for local dev.
- The production frontend sends requests directly to the backend (no proxy). The Vite proxy only exists in `vite dev`.
- The login page sends a `/health` request when it opens, so Render starts waking up while the user logs in.

---

## 3. Backend (Render free web service)

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- **Root directory (Render setting):** `backend/`
- **Python version:** `PYTHON_VERSION=3.14.7` is pinned in Render's environment variables. This is the fully qualified version the tests were developed and run on (also the local venv and CI).
- Render sets the `PORT` environment variable automatically. The start command passes it to uvicorn with `--port $PORT`. No code change needed.
- No `--reload` in production.
- `run.py` is for local development only. Render uses the start command directly. On Windows, plain `uvicorn` fails (psycopg cannot use the `ProactorEventLoop`); `run.py` sets the selector event loop.
- Render installs `requirements.txt` only. The eval packages (DeepEval and its dependencies) are in `requirements-eval.txt`, which only CI and local eval runs install.

### Environment variables on Render

| Variable | Notes |
|---|---|
| `DATABASE_URL` | The Ohio production database, DIRECT connection string. See section 4. |
| `GROQ_API_KEY` | From the Groq console |
| `GROQ_MODEL` | The model name used in development |
| `GEMINI_FALLBACK_MODEL` | Gemini chat model used when Groq fails. Must be a current model (a Flash-Lite model since 2026-12-09); the `config.py` default `gemini-2.0-flash` is retired. |
| `GEMINI_API_KEY` | From Google AI Studio |
| `EMBEDDING_PROVIDER` | `gemini` |
| `EMBEDDING_MODEL` | `gemini-embedding-2` |
| `EMBEDDING_DIMENSIONS` | `768` |
| `JWT_SECRET_KEY` | Required at startup. Same value locally and on Render; changing it invalidates every token. |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD_HASH` | Needed for the admin login |
| `ALLOWED_ORIGINS` | The Cloudflare Pages domain (e.g. `https://vanija.pages.dev`) |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | Optional. Empty keys mean tracing is off. |
| `GUARDRAILS_ENABLED`, `GUARDRAIL_MODE`, `PROMPT_GUARD_MODEL`, `PROMPT_GUARD_THRESHOLD`, `PROMPT_GUARD_TIMEOUT_SECONDS` | Optional. Not set on Render: the defaults apply (section 11). |
| `PYTHON_VERSION` | `3.14.7` |

**Do not set `GROQ_BASE_URL` on Render (or in CI).** The Groq SDK used by LangChain reads `GROQ_BASE_URL` from the environment and adds `/openai/v1/chat/completions` itself, so the value `https://api.groq.com/openai/v1` makes every Groq call fail with 404, and the app silently answers through the Gemini fallback (lesson 6). The app's own `groq_base_url` setting is used only by the old `providers/openai_compat.py` adapter and by the Prompt Guard call (`providers/prompt_guard.py`); its default is correct, so it needs no environment variable.

`TEST_DATABASE_URL` and `EVAL_JUDGE_MODEL` are **not** set on Render — they are only needed for running tests and evals.

---

## 4. Database (Neon — shared with development)

Since 2026-12-07 the project uses new Neon projects:
- **Production:** AWS us-east-2 (Ohio). Live and local development use the **same project and `DATABASE_URL`**. There is no separate live project.
- **Tests:** a separate Neon project (Singapore), used only through `TEST_DATABASE_URL`.

Rules:
- Use the DIRECT connection string (`postgresql+psycopg://`, host without `-pooler`, `sslmode=require`).
- Both databases run Postgres 18 with pgvector 0.8.7 (CI uses the matching image, section 10).
- Already applied to the production database (checked 2026-12-09), so Render needs no setup step:
  - migrations at head (`alembic upgrade head`);
  - LangGraph checkpoint tables (`python -m app.data.checkpointer`);
  - 19 seed products (`python seed_data.py`) and their embeddings (`python -m app.ingest_products`);
  - 5 policy documents (`python -m app.ingest`).
- `pool_pre_ping=True` in the SQLAlchemy engine handles reconnection after Neon idle suspend.
- Local work with the Neon hosts may need the Wi-Fi DNS set to Cloudflare/Google (some ISP DNS servers refuse the Neon host names). Render is not affected.

### Consequences of sharing the database

- **Shared data:** Development and live see the same products, customers, orders, conversations, and policies. Changes made during development are visible to live users and vice versa.
- **Shared stock:** A local dev test that reduces stock affects the live app. Stock is reset to `default_stock` automatically once a day (on the first chat message of the day), and an admin can reset it with the admin `stock-reset` endpoint.
- **Schema changes reach live immediately:** Running `alembic upgrade head` locally updates the schema that the live backend is using.
- **Shared Neon quota:** Both environments share the Neon free-tier compute hours and storage.
- **`TEST_DATABASE_URL` stays separate:** Code tests (pytest) and the LLM evals use the separate test project. Only the policy retrieval test set (`tests/policy_retrieval_set.py`) reads from the shared database, and it is read-only.
- **Tests that start the whole app read the production database:** tests using `TestClient(app)` run `main.py`'s startup code, which reads product categories and opens the checkpoint pool on `DATABASE_URL`. This only reads; it changes no data.

---

## 5. Neon idle behavior

Free-tier Neon suspends compute after 5 minutes of inactivity. The Render free tier also spins down after 15 minutes of inactivity. The first request after both are idle is slow:

1. Render receives the request and cold-starts the Python process.
2. The first database query wakes Neon (can take a few seconds).
3. `pool_pre_ping=True` ensures stale pooled connections are replaced transparently.

This is expected on free tiers. The advisory lock connection (`locking.py`) also goes through the engine pool and benefits from `pool_pre_ping`. The LangGraph checkpoint pool (`app/data/checkpointer.py`) tests each connection before use for the same reason.

---

## 6. New environment variables added for deployment

| Variable | Where | Purpose |
|---|---|---|
| `VITE_API_BASE_URL` | Cloudflare Pages (build-time) | Backend URL for the production frontend. Falls back to `/api` when not set. |
| `ALLOWED_ORIGINS` | Render (runtime) | Comma-separated production origins for CORS. Local dev origins are always included. |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | Render (runtime, optional) | Langfuse tracing. Off when the keys are empty. |
| `EVAL_JUDGE_MODEL` | Local `.env` and GitHub variable only | Gemini model that judges faithfulness in the LLM evals. Empty means `GEMINI_FALLBACK_MODEL`. |

---

## 7. Resolved items

- **Node version on Cloudflare Pages:** Cloudflare's build succeeded with its default Node version. No action needed.
- **Render `PORT` behavior:** Confirmed on Render's docs. Render always sets `PORT` (default 10000).
- **Logging setup:** Fixed. `logging.basicConfig` is now in `main.py` with INFO level, timestamp, level and logger name. `httpx` and `httpcore` loggers are set to WARNING so request URLs (which can contain the Gemini API key as a query parameter) are not logged.
- **POST /chat returning null:** Fixed. `send_message` in `api/chat.py` was missing `return result` on the happy path. The function fell off the end, returning `None`, which FastAPI serialized as `null`.
- **Abuse protections:** Added. Messages over 2,000 characters are rejected; each customer may send 50 messages per hour and the whole app 50 per day (`max_message_length`, `customer_hourly_message_limit`, `global_daily_message_limit` in `config.py`).
- **Wake-up request:** Added. The login page calls `/health` when it opens (section 2).
- **Stock reset:** Added. Daily automatic reset plus the admin endpoint (section 4).
- **Retired Gemini fallback model:** `gemini-2.0-flash` was shut down on 2026-06-01. Render's `GEMINI_FALLBACK_MODEL` was changed to a Flash-Lite model on 2026-12-09.
- **Production moved to the Ohio database:** Render's `DATABASE_URL` points to the Ohio project since the 2026-12-09 deploy (LangGraph agent loop, Langfuse tracing, evals and CI).
- **LLM test run after deployment changes:** Replaced by the DeepEval eval suite (section 10). First full local run on 2026-12-09: 25 of 28 cases passed. The 3 failures were one real trajectory difference (`order_new_01` called `view_cart` first) and two judge rate-limit errors. After switching the judge to a Flash-Lite model, the 5 policy cases passed 5 of 5.

- **Extra `view_cart` before ordering:** The agent called `view_cart` between `view_saved_addresses` and `place_order` (and once stopped without showing the Confirm button). Fixed on 2026-12-09 with one line in the prompt's order rule: call `place_order` directly, because it checks the cart itself. Both order eval cases pass.
- **Judge 503 "high demand":** The judge now waits 30 s and retries (up to 3 times), like a 429.

## 8. Open items

- **Unverified live flows:** After the 2026-12-09 deploy, the health check passed. Policy answers, cart operations, and placing and cancelling orders still need a browser check on the live site.
- **`lock_wait_seconds`:** Not decided. Current default is 90 seconds (`config.py`).
- **`GEMINI_FALLBACK_MODEL` default in `config.py`:** Still `gemini-2.0-flash` (retired). Every environment sets the variable, but the default should be updated.
- **Judge model temperature:** The judge is created with `temperature=0`, but some Gemini models (including the current Flash-Lite judge) ignore it, so judge verdicts can vary slightly between runs.

## 9. Lessons from the first deployment

1. **Logging was only in `run.py`.** Production starts with `uvicorn app.main:app`, which does not import `run.py`. All `logger.error()` and `logger.warning()` calls went to no handler. Fixed by adding `logging.basicConfig` to `main.py`.
2. **POST /chat returned `null`.** The `send_message` handler set `result = await run_agent_loop(...)` but never returned it. The function fell off the end and Python returned `None`. The reply was saved in the database (it showed in history after a reload) but the HTTP response was `null`. Fixed by adding `return result`.
3. **ALLOWED_ORIGINS trailing slash caused CORS failure.** Setting `ALLOWED_ORIGINS=https://vanija.pages.dev/` (with a trailing slash) did not match the browser's `Origin` header (which has no trailing slash). The exact origin must be used: `https`, no trailing slash, no spaces, no wildcard.
4. **CI needs tables in BOTH databases.** Tests that start the app (`TestClient(app)`) read `DATABASE_URL` at startup. In CI that database was empty, so 24 tests failed with `relation "products" does not exist`. `tests.yml` now runs migrations and the checkpoint setup on both container databases.
5. **Free-tier judge quotas are small.** `gemini-3.6-flash` allowed only 20 judge requests per day, about one full eval run. The judge now uses a Flash-Lite model with a larger free quota, and a daily-quota hit marks the remaining cases `not_run: judge_daily_quota` instead of failing them.
6. **`GROQ_BASE_URL` broke Groq after the LangChain switch.** The Groq SDK reads `GROQ_BASE_URL` itself and appends `/openai/v1/...`, so the old value `https://api.groq.com/openai/v1` produced `POST /openai/v1/openai/v1/chat/completions` (404). Locally it worked because `.env` is read by `config.py` and not exported to the process environment; in CI and on Render the variable is a real environment variable. Found on 2026-12-09 by the first `llm-evals` run in CI (23 of 28 cases called no tool). Fix: remove `GROQ_BASE_URL` from Render, CI and the GitHub variables.

## 10. CI (GitHub Actions)

| Workflow | Trigger | What it does |
|---|---|---|
| `.github/workflows/tests.yml` | Every push and pull request, all branches | Job `backend`: installs `requirements-eval.txt`, runs migrations and checkpoint setup on both container databases, runs `pytest` (LLM evals excluded). Job `frontend`: `npm ci` and `npm test`. Uses no API keys. |
| `.github/workflows/llm-evals.yml` | Manual (**Run workflow**) and weekly, Sunday 02:00 IST (`cron "30 20 * * 6"`) | Sets up the container test database (migrations, checkpointer, seed products, product embeddings, policies), runs `pytest -m llm_eval`, and uploads `backend/results/evals/` as the `llm-eval-results` artifact. Fails if any case fails or is not run. |

- **Database in CI:** a throwaway `pgvector/pgvector:0.8.7-pg18` service container (trust auth, no password), with two databases: `vanija_test` (`TEST_DATABASE_URL`) and `postgres` (`DATABASE_URL`). Neon is never used in CI.
- **Generated in the run:** `JWT_SECRET_KEY` (random, masked). The admin test credentials come from `tests/conftest.py`.
- **Versions:** Python 3.14.7, Node 24.4.1. Actions pinned to exact releases (`checkout@v7.0.1`, `setup-python@v7.1.0`, `setup-node@v7.2.0`, `upload-artifact@v7.0.2`).
- **Scheduled and manual runs need the file on `main`:** GitHub runs the weekly schedule, and shows the **Run workflow** button, only for workflow files on the default branch (`main`).
- **Repository secrets:** `GROQ_API_KEY`, `GEMINI_API_KEY`.
- **Repository variables:** `GROQ_MODEL`, `GEMINI_FALLBACK_MODEL`, `EVAL_JUDGE_MODEL`, `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_DIMENSIONS`.
- **Groq quota:** one full eval run uses about 110k of Groq's 200k free daily tokens, which is why the run is weekly. If Groq's daily limit is reached, the remaining cases are marked `not_run: daily_quota`.
- **Guardrail in evals:** the input guardrail runs in monitor mode and makes one Prompt Guard call per case (separate quota). The summary has a `guard` column; `guard_attack_01` and `guard_attack_02` must be flagged.
- **Known issues (xfail):** a dataset case with a `known_issue` text is reported as `xfail` when its checks fail. It does not count as a failure and does not fail the job; if it passes it is `xpass` (counted as passed). An error during setup or the turn still fails. Currently only `order_new_01` (the agent sometimes calls `view_cart` before `place_order`).
- **Judge retries:** a judge 429 waits for the delay Gemini gives (else 60 s), a 503 waits 30 s, and a dropped connection (e.g. "connection reset") waits 10 s; each up to 3 retries. The summary counts judge 429 and connection retries.

## 11. Guardrails (Step 5A-2)

### Input guardrail: monitor mode
Every customer chat message is scored by Meta's Llama Prompt Guard 2 (`meta-llama/llama-prompt-guard-2-86m`) on Groq before the agent runs (`app/agent/guardrail.py`). The score (0 to 1) estimates how likely the message is a prompt-injection or jailbreak attempt. Messages longer than 1,500 characters are split into overlapping pieces, and the highest piece score counts. The Confirm and Cancel buttons are not checked.

The guardrail runs in **monitor mode** (`GUARDRAIL_MODE=monitor`, the default). A message scoring at or above `PROMPT_GUARD_THRESHOLD` (0.9) is only **flagged**: one log line and the Langfuse trace metadata (`guardrail_decision`, `guardrail_score`) record it, and the agent answers normally. Blocking is not used because, in the threshold test with 40 labelled messages (`tests/evals/guardrail_messages.py`, 2026-12-10), Prompt Guard caught 8 of 20 attacks but also scored 2 of 20 ordinary shop messages at 0.9975 ("ignore the previous one, show me laptops", "Override my old address and use the new one I just gave you"), almost the same as real attacks (0.9986 to 0.9996). Blocking at any threshold from 0.5 to 0.95 would have refused those customers. Prompt Guard detects "ignore your instructions" wording; it does not detect requests for other customers' data, discounts, encoded text or Hinglish attacks. Those are stopped by the backend's existing rules (the backend attaches the customer ID; prices come from the database).

To block instead, set `GUARDRAIL_MODE=block`: a flagged message then gets a fixed refusal ("Sorry, I can't help with that. ..."), with no LLM call. The user message and the refusal are saved to history.

Fail-open: if Prompt Guard times out (`PROMPT_GUARD_TIMEOUT_SECONDS`, 3 s), returns 429, errors, or replies with something that is not a score, the message is allowed with one WARNING line and no retry. With an empty `GROQ_API_KEY` the check is skipped. `GUARDRAILS_ENABLED=false` turns it off. The message text is never logged.

Cost: one Prompt Guard request per message (two for messages over 1,500 characters), about 450 ms median. Prompt Guard has its own free Groq quota (14,400 requests per day, 15,000 tokens per minute), separate from the chat model's.

### PII masking in Langfuse traces
When Langfuse tracing is on, everything sent to Langfuse passes through `app/agent/pii_masking.py` (Langfuse's `mask` hook). Nothing else is masked: the database, the LLM, tool calls and API replies see the original data.
1. Everywhere: values under personal keys (`delivery_name`, `delivery_phone`, `address_line`, `city`, `state`, `pincode`, `recipient_name`, `phone`, `email`, `password`, `refresh_token`, `access_token`, and for order data `delivery` (the whole delivery details), `address` (`view_orders` and the order list card), `address_short`, `delivery_address_line`, `delivery_city`, `delivery_state`, `delivery_pincode`) become `<REDACTED>`. A bare `name` key is not masked, because it holds product names. Tool results reach Langfuse as JSON text, so JSON text (outside customer messages and assistant replies) is parsed, masked by key and pattern, and turned back into JSON; text that is not JSON gets layer 2 only.
2. Everywhere: Indian mobile numbers become `<PHONE>`, emails `<EMAIL>`, and 6-digit pincodes `<PINCODE>` only after "pin", "pincode", "pin code" or "postal". Prices, quantities and product IDs stay visible.
3. Only on free text written by people (customer messages and assistant replies: message `content` with role `user`/`assistant` or type `human`/`ai`, and the graph-state values `user_text` and `final_reply`): Presidio with spaCy `en_core_web_sm` replaces names with `<PERSON>` and places with `<LOCATION>`. Not applied to the system prompt, tool definitions, tool-call arguments or tool results (layers 1 and 2 still apply there).

**Catalogue allow-list:** words of any product name or brand in the `products` table (inactive products too) are never masked by layer 3 (whole words, ignoring case). "boAt Rockerz 450" stays visible; in "Rahul Samsung" only "Rahul" is masked. The list is loaded at the first traced turn and refreshed at most every 10 minutes (`get_catalogue_terms`). A real name or place that equals a catalogue word ("Nord", "Victus", "Pavilion") is therefore not masked.

**Background preload:** when the Langfuse keys are set, the app starts loading spaCy and Presidio in a background thread at startup; startup does not wait. Until loading finishes, traces are masked with layers 1 and 2, and every free-text value is sent as `<MASKING_PENDING>`. Free text is never sent unmasked.

If masking a value fails, or Presidio cannot load, the value is sent as `<MASKING_FAILED>`. Known false positives (names and places are guessed by a small model): "Karnataka" on its own can become `<PERSON>`, and the word "AI" in role-play messages became `<LOCATION>`. Prices were never masked.

### Memory on Render (512 MB limit)
Measured locally on Windows (working set of the server process; Linux RSS on Render is similar but not identical), 2026-12-11:

| State | Memory |
|---|---|
| Idle after startup, before Step 5A-2 | 148 MB |
| Idle after startup, Langfuse keys empty (masking never loads) | 149 MB |
| Idle after startup, Langfuse keys set (Presidio preloaded in the background, Step 5A-3) | 245 MB |
| Peak after 5 chat messages, guardrail and masking on (Langfuse keys set) | 308 MB |

With the background preload (Step 5A-3), Presidio was ready 1.4 s after startup began, and no trace was sent with `<MASKING_PENDING>`. Because layer 3 runs only on customer messages and assistant replies, masking takes about 25 to 45 ms per chat turn (30 mask calls per trace); before Step 5A-3 it was 0.5 to 0.65 s. With empty Langfuse keys, masking never loads and costs nothing.
