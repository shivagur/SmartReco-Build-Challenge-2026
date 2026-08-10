# SmartReco

SmartReco is a behavioral recommendation platform for a learning marketplace. It observes meaningful learner activity, retrieves relevant catalog items, and generates personalized recommendations through Mesh API.

## Stage 1

The first stage provides:

- FastAPI application with server-rendered Jinja2 pages
- SQLite database through SQLAlchemy
- User registration and login with session cookies
- User and admin roles
- Product browsing and product detail pages
- Initial admin product catalog screen
- Database models prepared for behavioral events and recommendations
- Batched behavioral event tracking for authenticated users
- Catalog search, product views, clicks, and time-spent signals
- Admin activity page for inspecting captured events
- Admin operations dashboard with health metrics, index status, signal breakdowns, recommendation feedback, and recent recommendation summaries
- Chroma product index integration with Mesh embeddings
- Catalog-grounded personalized recommendations generated through Mesh
- Recommendation trace history and feedback signals
- Scheduled proactive recommendation digest using APScheduler, with optional SMTP email delivery and stored delivery audit rows

## Run locally

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload
```

You can also start it with:

```powershell
python main.py
```

Stop a foreground server with `Ctrl+C`. If a background server is already using port 8000, find and stop it with:

```powershell
Get-NetTCPConnection -LocalPort 8000 -State Listen | Select-Object OwningProcess
Stop-Process -Id <process_id>
```

Open http://127.0.0.1:8000.

The development admin account is configured through `.env` using `ADMIN_EMAIL` and `ADMIN_PASSWORD`. Change both values before using a deployed environment.

## Planned architecture

- SQL is the source of truth for users, products, events, and stored recommendations.
- Chroma will hold a synchronized searchable index of product embeddings.
- All LLM and embedding calls will go through Mesh API using the OpenAI-compatible client.
- Behavioral events will be batched in the browser and sent to a dedicated ingestion endpoint.
- Recommendation generation will run only after meaningful behavior thresholds, then be cached in SQL.

## Behavioral tracking

Authenticated pages load `app/static/tracker.js`. It queues page views, product views, searches, clicks, and time-spent events, then sends up to 10 events at a time to `POST /api/events`. Events are also flushed with `sendBeacon` when the page is hidden or unloaded. Tracking failures are intentionally ignored so analytics cannot interrupt browsing.

Admins can review operational metrics at `/admin` and the latest 100 events at `/admin/events`.

## Recommendation engine

After at least three meaningful events, the backend can build a learner-interest query, retrieve active catalog products from Chroma, and ask Mesh to generate a grounded narrative plus product reasons. The generated recommendation and selected product IDs are stored in SQLite. The event endpoint queues a refresh only after the threshold is reached; `/recommendations/generate` is also available as a manual test route for authenticated users.

Admins can inspect recommendation traces at `/admin/recommendations`, including source-event count, retrieved candidate count, selected products, models, and generation latency. The `/admin` dashboard summarizes recommendation counts, recent generated guides, and save/dismiss feedback.

## Proactive digest bonus

SmartReco includes a scheduled proactive digest job powered by APScheduler. The job runs daily at `DIGEST_HOUR:DIGEST_MINUTE` in `DIGEST_TIMEZONE`, finds learners with enough meaningful activity in the recent `DIGEST_LOOKBACK_HOURS`, generates or reuses a catalog-grounded recommendation, and records a digest delivery row. If `SMTP_HOST` and `SMTP_FROM` are configured, the digest is emailed; otherwise the generated digest is stored with a skipped status so the workflow remains demoable without email credentials.

Admins can trigger the same digest workflow manually from `/admin` with "Run digest now" for demos and end-to-end testing.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Tests use isolated temporary databases and mock Mesh only where needed, so they do not modify the demo database or spend API credits.

## Product vector synchronization

Product embeddings use the Mesh API OpenAI-compatible embeddings endpoint. Set `MESH_API_KEY` in `.env`, then use the admin catalog page to synchronize pending products. The Chroma data is stored in the gitignored `chroma_data/` directory.

## Project layout

```text
app/
  main.py          FastAPI routes and application setup
  database.py      SQLAlchemy engine and session dependency
  models.py        Relational data models
  security.py      Password hashing helpers
  static/          CSS and browser JavaScript
  templates/       Jinja2 pages
```
