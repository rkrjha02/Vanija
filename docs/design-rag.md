# Design addendum: Policy questions (RAG) and product embeddings

This file documents the RAG system for policy questions and the semantic product search. It was originally the Phase 2 addendum; it is now kept up-to-date with the code. Where it conflicts with `docs/design.md`, this file wins for the items listed in section 2.

---

## 1. Goal

Today, when a customer asks "Can you explain the warranty?", the assistant says it has no information (rule 6 of the system prompt). With RAG (retrieval-augmented generation), the backend finds the relevant passages in the store's own policy documents and gives them to the LLM, and the LLM answers from those passages only.

Example: "Can I return headphones if I've opened the box?" -> the backend finds the matching policy section and the LLM answers from it.

RAG is just another tool. The architecture does not change.

---

## 2. What this added to `docs/design.md`

These are now part of the main design doc. Summary of what RAG and embeddings changed:
- **Tools:** `search_policies` (tool 10 in the current numbering). `search_products` now uses semantic search (embedding-based) instead of SQL keyword matching.
- **Folder structure:** `backend/app/embeddings/`, `backend/app/ingest/`, `policies/` at repo root, `backend/app/ingest/product_embeddings.py`.
- **Database:** `policy_documents` and `policy_chunks` tables. `products` table gained `embedding`, `embedding_hash`, `short_description`, and `tags` columns.
- **System prompt:** rule 9 (policy questions) uses the tool and answers only from its text.
- **Failures:** a failed embedding call inside a tool returns a generic "system error" status.

If a policy chunk and the database ever disagree on a price, stock or spec, the database wins.

---

## 3. Database: pgvector in Neon, two new tables

**pgvector** is a PostgreSQL extension that adds a `vector` column type and similarity search. Neon supports it. It does not create tables; we design them. Enable it once in an Alembic migration.

### policy_documents (one row per policy file)
| Column | Notes |
|---|---|
| `id` | Primary key |
| `title` | Document title |
| `source_file` | The Markdown file name (unique) |
| `content_hash` | A short fingerprint of the file's text. If unchanged on re-run, the ingest command skips the file (saves the free embedding quota). |
| `updated_at` | |

### policy_chunks (one row per chunk)
| Column | Notes |
|---|---|
| `id` | Primary key |
| `document_id` | Foreign key to `policy_documents`, deleted together with its document |
| `chunk_index` | Order of the chunk inside the document |
| `section` | The section heading (needed for the tool output) |
| `chunk_text` | The chunk text, WITH the document title and heading added at the start (see section 5) |
| `embedding` | `vector(768)` |

The size 768 matches the embedding model's output setting. Changing the embedding model later means re-embedding every chunk and a migration to change the column size.

Replacing a document = delete all chunks with that `document_id`, then insert the new ones, in one transaction.

---

## 4. Embedding layer (separate from the chat provider layer)

- Lives in `backend/app/embeddings/`. Only this folder talks to the embedding API. The chat provider layer is not used for embeddings.
- Model: Google `gemini-embedding-2`, output size **768** dimensions. Free tier, no billing.
- SDK: **LangChain** `GoogleGenerativeAIEmbeddings` (`embeddings/langchain_embeddings.py`). The original `google-genai` direct SDK adapter (`embeddings/gemini.py`) is kept but unused — the `__init__.py` dispatcher routes to `langchain_embeddings`.
- For documents (policy chunks and product text): `embed_documents()` takes a list of `(title, text)` pairs. Text is formatted as `title: {title} | text: {text}`.
- For questions (policy search and product search): `embed_question()` takes a string. Text is formatted as `task: search result | query: {question}`.
- Vectors are auto-normalized by the model; no manual normalization needed before cosine similarity.
- Settings in `.env`: `GEMINI_API_KEY`, `EMBEDDING_PROVIDER` (gemini), `EMBEDDING_MODEL` (gemini-embedding-2), `EMBEDDING_DIMENSIONS` (768).
- **NEVER enable Cloud Billing on the Google project that owns the key.** Staying without billing keeps the free tier.
- Free-tier rate limits: default 30 requests per minute in config (`embedding_requests_per_minute`). The ingest commands pace their calls with a `_Pacer` class to stay under this.
- The same model must be used for the chunks/products and for the customer's question. Vectors from different models cannot be compared.

### Product embeddings
Products also have pre-computed embeddings stored in `products.embedding`. The text for each product is built by `ingest/product_embeddings.py:build_product_text()` from: name, brand, category, short_description, description, specs, and tags. A fingerprint (`embedding_hash`) skips unchanged products on re-run. Products are embedded via `python -m app.ingest_products`. The admin panel auto-embeds products on create and update (when text fields change).

---

## 5. Chunking (LOCKED)

- Split each Markdown file by `##` sections. Each section = one chunk.
- Put the document title and the heading at the start of the chunk text, for example: `Warranty Policy > Phones: Phones have a 12-month warranty. Water damage is not covered.`
- If a section is too long, split it by paragraph and keep the same title and heading prefix on every piece.
- The model accepts up to 2,048 tokens per input; our chunks are far below that.
- Semantic chunking is NOT used now. It may be added later only for documents without headings or sections that are still too long, and only if the policy retrieval tests show misses.

---

## 6. Ingest command and policy files (LOCKED)

- Policies are Markdown files in `policies/` at the repo root.
- One command (in `backend/app/ingest/`) reads each file and, for each CHANGED file (compare `content_hash`): splits it into chunks, creates the embeddings, then in one short database transaction deletes that document's old chunks and inserts the new ones. Create all embeddings BEFORE opening the transaction, so the transaction stays short. If anything fails, the old chunks stay and the assistant is never left with half a policy.
- Unchanged files are skipped.
- Later, an upload screen would call the same code. Uploading and PDF/Word ingestion are deferred.

Rules for writing the policy files:
- Each topic gets its own `##` section.
- If rules differ by product category (for example phones vs headphones), use separate sections.
- Policies must NOT contain prices, stock, or product specs. Those change often and come from the database tools.
- Sample files (returns, warranty, shipping, cancellation, COD) are clearly marked as made-up examples for the user to edit.

---

## 7. Tool 10: search_policies (reads)

| Input | Required | Details |
|---|---|---|
| `question` | Yes | A short, self-contained question written by the LLM. Non-empty, max 300 characters (`policy_question_max_length`). |

The tool description must tell the LLM to include the subject in the question. After a talk about headphones, "what about the warranty on that?" must become "What is the warranty period for headphones?" Otherwise the embedding matches nothing useful.

How it works: the backend embeds the question with the same model, then asks pgvector for the closest chunks (cosine similarity), drops chunks below the minimum similarity, and returns up to 3.

Output:
- `status`: `found` or `no_relevant_policy`
- `results`: up to 3 items, each with `document_title`, `section`, `text`

Rules:
- No card is created, and the state block is NOT changed.
- The customer ID is not used (policies are the same for every customer).
- If no chunk reaches the minimum similarity, return `no_relevant_policy`.

Config settings (not hard-coded):
- Chunks returned: 3 (`policy_results_limit`).
- Minimum similarity: 0.65 (`policy_min_similarity`). Tuned from the retrieval tests. Too high gives "I don't know" for valid questions phrased differently (for example mixed Hindi and English). Too low behaves like "always return the closest 3" and can make the LLM stretch unrelated text into an invented policy.
- Product minimum similarity: 0.45 (`product_min_similarity`). Lower than policy because product queries are broader.

---

## 8. System prompt change

Rule 9 of the system prompt (see `design.md` section 9):
"For policy questions (returns, warranty, shipping, cancellation, payment), call search_policies and answer ONLY from its text. If it finds nothing relevant, or the text does not answer the question, say you don't have that information. Never state a policy from memory."

With 10 tools, the tool descriptions make the difference between product tools and the policy tool clear. The eval set checks that the model picks the right one.

---

## 9. Reply check (extends the automatic rules)

Phase 1 rule: every ₹ amount in the reply must appear in that turn's tool results.
Added: any duration in the reply (for example "7 days", "12 months") must appear in that turn's policy text. This protects against a wrong "7 days" when the policy says 10.

---

## 10. Tests

### Retrieval tests (no chat LLM; cheap)
A list of policy questions, each with the section that should come back. Used to tune the minimum similarity and to compare chunking strategies later. Include: a question with a clear answer, a phrasing that differs from the policy wording, a mixed-language question (for example "opened headphones return ho sakta hai?"), and a question with NO answer in the policies (must return `no_relevant_policy`).

### Code tests for ingest
- A changed file is re-embedded; an unchanged file is skipped.
- Replacing a document deletes the old chunks and inserts the new ones.
- A failure halfway leaves the old chunks in place (rollback).
- Embedding calls are mocked in code tests (no real API calls).

### LLM behavior tests (added to the fixed test set; run 3 times each)
| Customer says | Expected |
|---|---|
| "Can I return opened headphones?" | `search_policies`, then an answer from the text |
| "Is water damage covered for phones?" | `search_policies` with phones in the question |
| "opened headphones return ho sakta hai?" | `search_policies`, correct chunk found |
| "Do you recycle old batteries?" | `search_policies`, then "I don't have that information" |
| "Show phones under 15000" | `search_products`, NOT the policy tool |
| After talking about headphones: "what about the warranty on that?" | `search_policies` with headphones in the question |
| "What does Phone A cost and what's its warranty?" | Both a product tool and the policy tool |

---

## 11. Build history (RAG steps, all complete)

| Step | What | Result |
|---|---|---|
| R0 | Gemini API key in AI Studio, sample policy files in `policies/`. | Key and 5 sample files ready |
| R1 | pgvector enabled, two tables via Alembic, embedding layer, smoke test | Vectors stored |
| R2 | Ingest command with code tests | `python -m app.ingest` loads policies; re-running skips unchanged files |
| R3 | Retrieval function, retrieval test list, tuning of minimum similarity (0.65) | Correct sections returned |
| R4 | Tool 10 (search_policies), prompt change, LLM test cases, end-to-end | Policy questions answered from text |
| R5 | Product embeddings, semantic product search | `python -m app.ingest_products` embeds products; search_products uses cosine similarity |

---

## 12. Settled details
- Embedding settings: `GEMINI_API_KEY`, `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_DIMENSIONS` in `.env` and `config.py`.
- Policy minimum similarity: 0.65. Product minimum similarity: 0.45.
- Maximum `question` length: 300 characters.
- Maximum chunk size: 1500 characters (`max_chunk_chars`).
- Batch embedding: LangChain handles batching internally. The pacer limits to 30 requests/minute.

## 13. Deferred
Semantic chunking fallback, an upload screen for policies, PDF and Word ingestion (with OCR), keyword-plus-vector hybrid search, re-ranking, and a command to re-embed everything when the embedding model changes.
