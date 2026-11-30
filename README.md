# Meeting Summarizer

[![Tests](https://github.com/colin-110/meeting-summarizer/actions/workflows/tests.yml/badge.svg)](https://github.com/colin-110/meeting-summarizer/actions/workflows/tests.yml)
[![Smoke test (production)](https://github.com/colin-110/meeting-summarizer/actions/workflows/smoke.yml/badge.svg)](https://github.com/colin-110/meeting-summarizer/actions/workflows/smoke.yml)

Upload or record a meeting and get a timestamped transcript, a summary, decisions, action items and open questions — then search across all your meetings or ask questions about one.

**Live app: https://meeting-summarizer-recorder.vercel.app**

AI runs on Groq's free tier (Whisper + gpt-oss). Meetings and search live in MongoDB Atlas, with questions answered from passages found by keyword (Atlas Search) and by meaning (Voyage AI embeddings in Atlas Vector Search, through LangChain); the job queue, rate limits and caches are in Redis. The frontend is on Vercel; the API and workers run on a USD 5/month AWS Lightsail server, defined in CloudFormation. Tested at four levels — unit, real-browser, production smoke and load — on every push and daily against the live site.

## Features

- **Live recording** — transcribed and summarized while you talk; notes are ready seconds after you stop
- **Upload** — MP3, WAV, M4A, MP4, WebM, OGG, FLAC up to 200 MB
- **Timestamped transcript** and structured notes: summary, decisions, action items (owner + deadline), open questions
- **Long meetings** — summarized section by section, with timestamped chapters
- **Ask this meeting, or all of them** — answers from the relevant transcript passages, found by keyword and by meaning ("costs" finds where people said "budget"), with clickable sources
- **Full-text search** across every meeting, with highlighted snippets
- **Export** to Markdown, copy summary, delete a meeting
- **Private by default** — each browser gets a random token; meetings are only visible to the token that created them (only its hash is stored)
- **Live progress** — preparing audio → transcribing → summarizing
- **Usage per meeting** — audio skipped, AI tokens spent, sections done live

## How it works

~~~text
                       ┌─ MongoDB Atlas ── meetings · transcripts · notes · Atlas Search (BM25) · Vector Search (passages)
Browser ─► web (N) ────┤
                       └─ Redis ────────── job queue · rate limits · token budgets · locks · status and answer caches
                                 ▲
                         worker (N, any machine)
                           ├─ ffmpeg: 16 kHz mono, pauses found in the same pass
                           ├─ long silences cut out, timestamps mapped back
                           ├─ Whisper: chunks in parallel
                           ├─ gpt-oss: sections → merged notes (two model budgets)
                           └─ indexer (one at a time): passages → Voyage embeddings, paced to the free tier
~~~

Web and worker processes keep no state of their own, so either can run as many copies as needed, on as many machines as needed.

## Engineering decisions

**Scaling**
- **Job queue in Redis, built the way BullMQ and Sidekiq are.** Sorted sets hold ready jobs (scored by when they may run) and running ones (scored by lease expiry); claiming is one Lua script, so it's atomic across any number of processes and machines. A heartbeat renews the lease; if a worker dies, the lease expires and the next claim hands the job to someone else — the visibility-timeout pattern SQS uses — or gives up after `MAX_JOB_ATTEMPTS`. Tested with four real OS processes racing: every job runs exactly once.
- **MongoDB is the record, Redis is the scheduler.** Setting a meeting QUEUED enqueues it; COMPLETED or FAILED removes it, so the two can't drift. If Redis ever loses its data, workers rebuild the queue from MongoDB on start (tested). Idle workers block on Redis, so a new job is picked up within milliseconds wherever it was queued.
- **Web and workers scale separately.** Run the API with `RUN_WORKERS=false` and start any number of `python -m backend.app.worker` processes, on any machine that can reach MongoDB and Redis. Rate limits, provider budgets and locks are Lua scripts in Redis, so they hold across every process.
- **Fair scheduling.** A finished live recording is picked first (someone is waiting on it), then the user with the fewest jobs running, then the oldest. One user's batch of uploads can't take every worker, and each user can have at most `MAX_QUEUED_PER_OWNER` meetings waiting.
- **Paced to the provider, not failed by it.** Groq's free tier allows 8,000 tokens/min per model. Every call reserves budget from a shared limiter, then settles to the real usage. When the provider is still out of capacity, the job is re-queued with a delay instead of failing.
- **Two models, two budgets.** Each Groq model has its own per-minute limit. When the main model's budget is full, a call moves to the other model instead of waiting. Measured with two uploads at once on a tight budget: both done in 2.6 s, the second on the fallback model, instead of the second waiting about a minute.
- **Backpressure.** Past `MAX_QUEUE_DEPTH` queued jobs, uploads get `503` + `Retry-After`. `/metrics` exposes queue depth, latency, token usage, audio skipped and cache hits in Prometheus format.
- **Polling never reaches MongoDB.** The UI polls a meeting's status every 2 s. Status, stage, error and the `ETag` inputs are cached in Redis, so a poll is one Redis read, and an unchanged meeting is answered `304` with an empty body (browsers send `If-None-Match` on their own, so the frontend has no code for it). Every write to a meeting bumps a generation counter and drops the cached copy; a reader only stores what it read if the generation hasn't moved, so a read that raced a write can't put an old status back. This was found by load testing: the free Atlas cluster served about 110 operations/s from the server, and at 300 users polling queued behind it (p50 1.6 s). With the cache, the same test gives p50 39 ms (see below).

**Pipeline**
- **Checkpoints.** Each stage saves its output; a retry never re-transcribes audio or re-summarizes a finished section.
- **Live transcription and live summaries.** The browser uploads a self-contained piece every 45 s; each is transcribed on arrival. Sections of a long recording that can no longer change are summarized while the meeting is still going (under a cross-process lock, with a short wait for AI capacity). Stopping leaves only the last section and the merge. Measured on a tight token budget: notes 14.8 s after Stop instead of 65.7 s.
- **Skip silence before transcription.** Pauses longer than 2 s are shortened to 0.6 s before audio is sent; Groq meters Whisper by audio length, and silence is where Whisper hallucinates. A timeline of every cut maps transcript timestamps back to the original recording, and the trimmed file's length is checked against it — any mismatch falls back to the untrimmed audio. Measured on a 91 s recording with long pauses: 61 s sent (33% less), and every line start within about 1 s of the truth (without skipping, the worst was off by 6.4 s).
- **One decode pass.** 16 kHz mono shrinks audio ~10x, and pauses are detected in the same ffmpeg pass. Chunk boundaries snap to pauses so words aren't split. ffmpeg is the pinned static build from `imageio-ffmpeg`, so behaviour is the same on every machine (Ubuntu's ffmpeg 8.0.1 silently ignores the `aselect` filter).
- **Long meetings within the token budget.** Transcripts are split into sections at segment boundaries, summarized individually, then merged — hierarchically if needed. Section titles become chapters.
- **Search and Q&A retrieval with Atlas Search.** Lucene/BM25 over meetings (with highlighted snippets and match-as-you-type) and over individual transcript lines, filtered to the caller's meetings inside the index. Questions retrieve the best lines, add their neighbours, and send only those plus the meeting notes, so requests stay bounded however long the meetings are.
- **Q&A retrieval by meaning, with LangChain.** Each finished meeting is split into passages of about 80 words, plus one passage of its notes, embedded with Voyage AI (`voyage-4-lite`, 512 dimensions) and stored in MongoDB with an Atlas Vector Search index, so there's no separate vector database. A question is embedded the same way, and LangChain's `MongoDBAtlasVectorSearch` retriever returns the closest passages, filtered to the asker's meetings inside the index. Keyword and meaning rankings are merged with reciprocal rank fusion, so "what did we say about costs?" also finds the part where everyone said "budget" (tested with real embeddings: no keyword hits, and the budget passage found by meaning), and a line both agree on ranks first.
- **A relative cut-off, because a fixed one doesn't work.** Measured with real Voyage embeddings on 10 questions: correct passages scored as low as 0.58, while a question with no answer at all ("what is the capital of France?") scored 0.65 against some passage, so no fixed threshold separates them. What does is the gap to the question's own best match: correct passages were within about 0.03 of it, wrong ones mostly more than 0.05 below. So a question keeps the passages within 0.05 of its best match (above a floor of 0.55, at most four), and the model is told to say when the excerpts don't contain the answer.
- **Sized for the free embeddings tier.** Voyage's free trial allows 3 requests and 10K tokens a minute, so meaning is used for questions (one embedding each, and Groq already limits questions to a few a minute) and not for search-as-you-type, which would use that up in seconds. Embedding runs in the background: one indexer across all processes (a Redis lock), batched to the shared token budget, leaving one request and a fifth of the tokens of every minute for questions. On the live server a finished meeting is embedded about 2 s after processing ends. The indexer also backfills older meetings, and re-indexes everything if the model or size changes. Query embeddings are cached in Redis. LangChain is only loaded when a key is set; without one, or when the provider is busy or failing, questions fall back to keyword retrieval. Embeddings go through a small LangChain `Embeddings` class over HTTP, because the official integration downloads a HuggingFace tokenizer just to size batches, and the shared budget is what has to size them here.
- **Answer cache.** Answers are keyed by the question (ignoring case and punctuation) plus the exact excerpts sent. Asking again about unchanged meetings is free and instant (0.01 s vs 0.72 s); any change to the meetings changes the excerpts, so a stale answer is never served. Cached answers live in Redis, expire with the retention period, and are deleted with their meeting.
- **Usage metering.** Every job records the audio it sent and the tokens it spent, per model, and the UI shows it.
- **Hallucination filter.** Whisper invents phrases over silence; segments with high no-speech probability and low confidence are dropped.

**Why MongoDB + Redis (and still no Kafka or Celery):** the first version kept everything in one SQLite file — queue, locks, limits, caches, full-text search — which was simple and fast but tied the app to one machine. Moving the record and search to MongoDB Atlas and the fast-changing shared state to Redis removes that limit without adding a broker: Redis already does everything Celery would, and Kafka solves a throughput problem this app doesn't have. Each store does what it's best at: documents and search in MongoDB, atomic counters, queues and expiring keys in Redis. Retrieval by meaning lives in the same MongoDB (Atlas Vector Search), so there's no separate vector database to run or keep in sync.

**Privacy and cost:** meetings are private to a browser token (only its hash is stored); audio is deleted after processing; meetings and cached answers auto-delete after 30 days. `X-Forwarded-For` is ignored unless `TRUST_PROXY_HEADERS=true`, so clients can't dodge the per-IP limits.

## Run locally

~~~bash
git clone https://github.com/colin-110/meeting-summarizer.git
cd meeting-summarizer

python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

docker compose -f docker-compose.dev.yml up -d   # MongoDB (with Atlas Search) + Redis
cp .env.example .env     # set GROQ_API_KEY (free at console.groq.com); VOYAGE_API_KEY is optional
uvicorn backend.app.main:app --reload
~~~

ffmpeg comes with the `imageio-ffmpeg` package. Locally, MongoDB runs as the official Atlas Local image, which has the same Atlas Search and Vector Search as the cloud. Without `VOYAGE_API_KEY` (made in Atlas under AI Model APIs), questions use keyword retrieval only.

To run workers as their own processes: start the API with `RUN_WORKERS=false`, then run `python -m backend.app.worker` once per worker process.

## Project structure

~~~text
backend/app/
  main.py              FastAPI app; serves the API and the frontend
  worker.py            standalone worker process (python -m backend.app.worker)
  api/                 HTTP routes: meetings, recordings, ask, health, /metrics
  services/            audio (ffmpeg), transcription, summarization, Q&A, retrieval by meaning (LangChain), queue workers
  database/            MongoDB (meetings, Atlas Search), Redis (job queue, status and answer caches), indexes
  utils/               rate limits, token budgets and locks (Redis + Lua), retries, usage metering
frontend/              plain HTML/CSS/JS; config.js says where the API is
deploy/
  lightsail.yaml       CloudFormation: server, static IP, firewall
  setup.sh             installs or updates the app on the server
tests/
  test_*.py            unit and API tests
  e2e/                 Playwright browser tests + the fake Groq client they use
  smoke/               checks against the deployed site
  load/                Locust load test
  fixtures/            25 s public-domain speech clip (LibriVox)
.github/workflows/     CI on every push; daily production smoke test
docker-compose.dev.yml MongoDB + Redis for development and tests
~~~

## Testing

Four layers, each catching what the one before can't:

| Layer | What it checks | Run it |
|---|---|---|
| **Unit + API** (213 tests) | Services, the Redis queue (fair order, leases, retries, four processes racing, rebuilding after Redis data loss), the status cache (every write invalidates it, a racing read can't restore an old status, polling makes no MongoDB reads), Atlas Search, retrieval by meaning on real Atlas Vector Search (found where keywords miss, never another user's meetings, falls back to keywords when the provider is busy, indexing leaves room for questions, a meeting deleted mid-indexing leaves nothing behind), rate limits, budgets, API contracts, privacy, the worker process. Real ffmpeg, MongoDB and Redis; the AI and embeddings clients are faked. Fails under 90% branch coverage (currently 92%). | `docker compose -f docker-compose.dev.yml up -d`<br>`pytest --cov` |
| **Browser** (18 tests) | Real Chromium against the real server: upload, notes, ask (and the cache), ask across meetings, search, export, copy, delete, privacy between browsers, live recording with a fake microphone, phone/tablet/desktop layouts, no JS errors. Only the Groq network call is faked, so it's free and deterministic. | `playwright install chromium`<br>`pytest -m e2e --browser chromium` |
| **Smoke** (12 tests) | The deployed site with the real AI: health, HTTPS redirect, CORS only for the frontend, a real 25 s clip transcribed and summarized, Q&A, export, another user gets 404, ETag/304. Cleans up after itself. Runs daily in CI. | `BASE_URL=https://3-7-91-183.sslip.io FRONTEND_URL=https://meeting-summarizer-recorder.vercel.app pytest -m live` |
| **Load** | What browsers do most (status polling, opening meetings, search, the page) without spending AI quota. | `pip install locust`, then see `tests/load/locustfile.py` |

Lint and formatting: `ruff check . && ruff format --check .`. CI runs lint, unit and browser tests on every push, with MongoDB and Redis as service containers; Playwright traces of failed browser tests are kept as artifacts.

**Load test on the live USD 5 server** (from India to Mumbai, 60 s each, MongoDB Atlas M0 + Redis):

| Users | Requests/s | Failures | p50 | p95 | p99 | Server CPU |
|---|---|---|---|---|---|---|
| 50 | 24 | 0 | 38 ms | 49 ms | 190 ms | ~5% |
| 300 | 138 | 0 | 39 ms | 60 ms | 220 ms | ~27% |

Before the status cache, 300 users got 79 requests/s at p50 1.6 s and p95 2.5 s, with the CPU 80% idle: requests were waiting on the free Atlas cluster, not the server. For comparison, the earlier SQLite version did 137 requests/s at p95 150 ms. The app's memory stayed around 74 MB, Redis used under 2 MB, and nothing restarted. The catch is CPU credits: the plan guarantees 5% CPU and bursts above it, so 138 requests/s holds for bursts, while sustained traffic would settle around 20 requests/s. The AI quota runs out long before either.

The tests were checked against deliberate bugs: breaking three things in the frontend made 7 of the 18 browser tests fail.

## Deployment

~~~text
Browser ─► Vercel (static frontend)
   │
   └─ API calls ─► Lightsail, Mumbai (USD 5/month: 512 MB RAM, 2 vCPU, 20 GB)
                     Caddy (HTTPS) ─► uvicorn: API + worker + indexer
                                        ├─► Redis (same server, localhost only)
                                        ├─► MongoDB Atlas M0 (free, AWS Mumbai): data, Search, Vector Search
                                        ├─► Groq (free tier): Whisper, gpt-oss
                                        └─► Voyage AI via Atlas AI Model APIs (free tokens): embeddings
~~~

- **Frontend:** Vercel serves `frontend/` and redeploys on every push to `main`. `frontend/config.js` points it at the API, and the server's `ALLOWED_ORIGINS` accepts only that origin.
- **Server:** `deploy/lightsail.yaml` (CloudFormation) creates the instance, a static IP, and a firewall that opens only 80/443 to everyone and SSH to one IP (plus the Lightsail console's browser SSH). When your IP changes, re-run the `cloudformation deploy` line below with the new `SshCidr`.
- **App:** `deploy/setup.sh` installs it on Ubuntu as a systemd service with Caddy for automatic HTTPS on an `sslip.io` name (no domain to buy) and 1 GB swap. It is safe to re-run; that's how a new version is deployed.
- **Redis** runs on the same server: localhost only, written to disk every second (queued jobs survive a reboot), capped at 64 MB with `noeviction`, so it refuses writes rather than silently dropping queued jobs.
- **MongoDB** is a free Atlas M0 cluster in the same AWS region as the server. The server's IP must be on the cluster's IP access list (Atlas answers with a TLS error otherwise).
- **Secrets:** the Groq key, the MongoDB connection string and the Voyage key live only in `/etc/meeting-summarizer/secrets.env` on the server.

**Sized from measurements, not guesses.** Run locally with the server's settings, an 11-minute and a 48-minute recording peaked at 113 MB RAM and used 31 CPU-seconds in total; a 3-hour file's ffmpeg pass peaked at 37 MB. On the live server an 11-minute meeting is done in 13 s, and the app uses about 72 MB, rising to 107 MB once LangChain loads for the first embedding (it's only loaded when a Voyage key is set), with about 135 MB of RAM still free. Groq's free token limit runs out long before the USD 5 machine does.

Create the server and install the app:

~~~bash
aws cloudformation deploy --region ap-south-1 --stack-name meeting-summarizer \
  --template-file deploy/lightsail.yaml \
  --parameter-overrides KeyPairName=<lightsail-key> SshCidr=<your-ip>/32
scp deploy/setup.sh ubuntu@<ip>:/tmp/
ssh ubuntu@<ip> 'sudo bash /tmp/setup.sh <ip-with-dashes>.sslip.io https://<app>.vercel.app'
ssh ubuntu@<ip> 'printf "GROQ_API_KEY=...\nMONGODB_URI=mongodb+srv://...\nVOYAGE_API_KEY=...\n" | sudo tee /etc/meeting-summarizer/secrets.env >/dev/null && sudo systemctl restart meeting-summarizer'
~~~

Deploy a new version: push to `main` (CI must be green), re-run the `setup.sh` line, then run the smoke tests (`pytest -m live`, or "Run workflow" on the smoke action).

## Build next

- **Search box by meaning too.** The same passages and index would serve it; it needs the higher embeddings limit that comes with a payment method on the Atlas organization (2,000 requests a minute instead of 3).
- **Push status instead of polling.** Redis pub/sub to Server-Sent Events, so the UI updates the moment a stage changes.
- **Calendar export.** Turn action items with deadlines into an `.ics` file.

## Limits to know about

- **The free AI tier is the real ceiling, not the app.** Measured: a short meeting's summary uses ~1,700–2,300 tokens, so each model's 8,000 tokens/min allows about 4 short summaries a minute, roughly 8 with the fallback model. An hour-long meeting takes several minutes of budget (spread across the meeting when it's recorded live). The limiter queues work instead of failing.
- **Free-tier database throughput.** Measured from the server, the Atlas M0 cluster serves about 110 operations/s before requests start to queue. Polling is served from Redis, so it's search, listing and writes that use that budget. A paid tier lifts it without code changes.
- **Free-tier search indexes.** Atlas M0 allows three Atlas Search and Vector Search indexes, and this uses all three (meetings, transcript lines, passages).
- **Free-tier embeddings.** Without a payment method, Voyage allows 3 requests and 10K tokens a minute, so a backlog of long meetings is indexed slowly (roughly a minute per hour of meeting). Until a meeting is indexed, questions about it use keyword retrieval.
- **Free-tier storage.** Atlas M0 gives 512 MB, which holds thousands of meetings (a 48-minute transcript with its notes is well under 1 MB). Redis runs on the app server; adding more app machines means pointing them all at one Redis (a managed one, or its own small server).
- **CPU credits.** The USD 5 plan guarantees 5% CPU and bursts above it: about 138 requests/s in bursts, around 20/s sustained (see the load test above).
- **No accounts.** Privacy uses an anonymous browser token; clearing browser storage loses access to your meetings.
- **No speaker labels.** Groq's Whisper doesn't identify speakers.
- **Live pieces are cut on a timer**, not at pauses, so a word can occasionally be split at a 45-second boundary. Uploaded files are cut at pauses.

## Tech stack

Python 3.12 · FastAPI · MongoDB Atlas (Atlas Search, Vector Search) · Redis (Lua scripts) · LangChain · Voyage AI embeddings · ffmpeg · Groq Whisper and gpt-oss · plain HTML/CSS/JS · Pytest, Playwright, Locust, Ruff · GitHub Actions · Prometheus metrics · Docker (dev and CI services) · AWS Lightsail + CloudFormation · Caddy · Vercel
