# AGENTS.md

Agent-oriented project guide for Comicarr. Prefer retrieval-led reasoning: consult the codebase over general assumptions.

## Stack (current)

- **Python 3.11+** (`requires-python = ">=3.11"`)
- **FastAPI + uvicorn** — `Comicarr.py` runs `uvicorn.run("comicarr.app.main:app", ...)`
- **SQLAlchemy Core** (not ORM), INI config via `comicarr.app.config.ini.Config`
- **urllib3>=2.7.0**
- **React 19 + Vite + Base UI** frontend; production assets served from `frontend/dist`
- Default HTTP port: **8090**

## Commands

| Action | Command |
|--------|---------|
| Install (backend) | `uv sync` |
| Install (dev) | `uv sync --extra dev` |
| Validate dependency lock | `uv lock --check` |
| Install with pip (unlocked) | `pip install .` |
| Install (frontend) | `cd frontend && npm ci` |
| Run app | `python3 Comicarr.py --nolaunch` |
| Dev frontend | `cd frontend && npm run dev` → **https://comicarr.localhost:1355** (portless) |
| Dev frontend (raw Vite) | `cd frontend && npm run dev:vite` → localhost:5173 |
| Build frontend | `cd frontend && npm run build` |
| Test backend | `pytest tests/unit -v` |
| Test frontend | `cd frontend && npm run test:run` |
| Lint backend | `ruff check comicarr/` |
| Lint modern backend | `npm run lint:modern` (`comicarr/app` + `Comicarr.py`) |
| Format check | `ruff format --check comicarr/` |
| Format fix | `ruff format comicarr/` |
| Lint frontend | `cd frontend && npm run lint` |
| Format frontend | `cd frontend && npm run format` / `format:check` |
| Typecheck | `cd frontend && npm run typecheck` |
| Lint all (CI parity) | `npm run lint` |
| Lint fix all | `npm run lint:fix` |
| Install git hooks | `pre-commit install` (after `uv sync --extra dev`) |
| Run hooks on tree | `pre-commit run --all-files` |
| Add dependency | `uv add <package>` |
| Add dev dep | `uv add --optional dev <package>` |

When using Vite with a separate backend process, the proxy targets `http://localhost:8090`. Override with `VITE_API_PROXY_TARGET` if needed.

**Local frontend URL:** `npm run dev` runs through [portless](https://github.com/vercel-labs/portless) at **https://comicarr.localhost:1355** (proxy on unprivileged port 1355 — no sudo). Other projects can use their own names without stealing 5173. First HTTPS session may need `npx portless trust` once. Optional clean URL without `:1355`: `sudo npx portless proxy start --https` then set `PORTLESS_PORT=443` (or stop the 1355 proxy and re-run). Escape hatch: `npm run dev:vite` for bare `localhost:PORT` (feval uses this).

## Architecture

[Comicarr Code Index]|root: ./comicarr
|Web Layer:{app/main.py:FastAPI app+lifespan,app/<domain>/router.py:HTTP routes,app/core/security.py:JWT+API key+OPDS auth,app/core/middleware.py:CSRF+headers+setup gate,app/mcp/:MCP server at /mcp (docs/architecture/mcp-server.md)}
|Business Logic:{app/search/engine.py:provider search,app/search/evaluation.py:release-candidate evaluation,app/downloads/postprocess_match.py:post-processing,app/metadata/cv.py:ComicVine,app/metadata/metron.py:Metron,app/manga/mangadex.py:MangaDex,app/manga/myanimelist.py:MyAnimeList,app/manga/mangasync.py:manga library scan,app/manga/manga_parser.py:manga filenames,app/common/series_kind.py:comic-vs-manga,app/manga/:ledger+sync+bare-numbers+rescan,app/series/comic_add.py:series add,app/series/comicsync.py:comic library scan,app/imports/importinbox.py:import inbox,app/search/rss_feeds.py:RSS,app/weekly/pull_list.py:pull list,app/attention/:needs-attention policy+resolution,app/downloads/:journal+recovery}
|Config/Data:{app/config/ini.py:INI config,app/core/encrypted.py:Fernet,app/core/db.py:SQLAlchemy Core,app/core/lifecycle.py:startup+scheduler+shutdown,app/core/runtime.py:AppContext process state,app/system/migration.py:Mylar3 migration}
|Downloaders:{app/downloads/ddl/:Mega/MediaFire/Pixeldrain,app/downloads/torrent/clients/:qBittorrent/Deluge/Transmission/rTorrent/uTorrent,app/downloads/nzbget.py,app/downloads/sabnzbd.py}
|Frontend:{frontend/src/pages,components,hooks,lib,contexts,types}
|Tests:{tests/unit,tests/integration,frontend/tests}

Domain packages under `comicarr/app/`: `series`, `search`, `attention`, `downloads`, `system`, `dashboard`, `metadata`, `storyarcs`, `weekly`, `opds`, `ai`, plus `core` and `common`.

Post-processing callers use `app/downloads/postprocessing.py`: `run(request)` for new work and `recover(release_key)` for restart continuation. The module owns the processing lock, maintenance lease, journal claim, and atomic completion. Busy direct requests return HTTP 409; the queue retries and the folder monitor defers. Behind it, `postprocess_pipeline.py` does the side effects and `postprocess_match.py:match_folder` holds the matching rules; there is no legacy processor.

## Tests

- Backend: `tests/unit/`, `tests/integration/` via pytest
- Frontend: `frontend/tests/` (unit) and Playwright e2e under `frontend/`
- CI runs pytest, frontend tests, lint/format, and Playwright smoke

## Style & anti-patterns

- **Formatting**: `ruff format` enforced in CI and pre-commit; do not use Black
- **Lint**: `ruff check comicarr/`; modern FastAPI-layer code (`comicarr/app/**` and `Comicarr.py`) must also pass `npm run lint:modern`, which ratchets `E722`, `F821`, `F823`, and `B904`. Frontend ESLint + Prettier are enforced in CI and pre-commit.
- **Legacy boundary**: global Ruff waivers remain for inherited modules; do not add new waivers in modern code or expand legacy scope without a focused cleanup plan.
- **Type hints**: do not mass-add to large inherited modules (`app/search/engine.py`, `app/downloads/postprocess_pipeline.py`); new `comicarr/app/**` code may use annotations like neighboring files
- Always `except Exception as e` — never bare `except:`
- GPL license header on new Python files
- Frontend: `npm` only (not bun)
- Do not manually bump versions — Changesets automation
- **State vocabularies**: a status or state that crosses a layer is declared in `comicarr/app/common/state_machines.py`; read the entry before branching on a status string, and never hand-write the frontend union (`npm run lint:fix:generated` regenerates `frontend/src/types/states.generated.ts`). Rules and inventory: `docs/architecture/state-machines.md`
- **Before finishing a change**: run `npm run lint` (or `npm run lint:fix` then re-check). Do not skip with `--no-verify`

## Common patterns

```python
from comicarr.app.core import logger
logger.fdebug('[MODULE-CONTEXT] message')

from comicarr.app.core import runtime
runtime.current().config.option_name

from comicarr.app.core import db
from comicarr.app.core.tables import issues
from sqlalchemy import select

db.select_one(select(issues).where(issues.c.IssueID == issueid))
db.upsert("issues", {"Status": "Downloaded"}, {"IssueID": issueid})

# Raw SQL only where a Core expression will not do. `?` placeholders are
# parameterized; never interpolate values into the string.
db.raw_select_one("SELECT * FROM issues WHERE IssueID=?", [issueid])
```

Import order: stdlib → third-party → local (`from comicarr.app.core import logger, runtime`).

## Adding new features

1. Prefer FastAPI domain code: `comicarr/app/<domain>/router.py` + `service.py` (+ `queries.py`)
2. Wire the router in `comicarr/app/main.py`
3. Reuse existing business modules (`app/search/engine.py`, `app/downloads/postprocessing.py`, providers) for heavy logic
4. Frontend: pages/components under `frontend/src/`, API client in `frontend/src/lib/`

## Gotchas

- `SECURE_DIR` must be initialized before `encrypt_items()` / bcrypt migration in `app/config/ini.py`
- Fernet-encrypted config values start with `gAAAAA`
- Auth: JWT session cookie `comicarr_session`; changing auth secrets invalidates sessions
- Vite proxy default is 8090 to match `HTTP_PORT`

Frontend design system — tokens, theming, typography, primitives, and the
visual anti-pattern list — is `DESIGN.md`.

Keep this file aligned with `CLAUDE.md` when architecture changes.

Release candidate matching is owned by `app/search/evaluation.py`. Automatic
search, GetComics, and Interactive release search pass an `EvaluationSession`
explicitly; matching never uses shared candidate globals or collection callbacks.
The module owns verdicts, candidate identity, duplicate history, pack membership,
and item satisfaction. `evaluation_handoff.py` alone translates its private
accepted data for legacy handoff. See `docs/architecture/release-evaluation.md`
for preserved selection and pack-claim timing rules.
