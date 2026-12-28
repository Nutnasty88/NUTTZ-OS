# NUTTZ-OS — Getting started

**Jason Schlagel (Nutnasty88)** · Local development and verification

This walkthrough is for a disposable Linux development environment. It documents the public `v2-foundation` tree at commit [f4cc7a5](https://github.com/Nutnasty88/NUTTZ-OS/commit/f4cc7a5471c24e7ff1c7c937dc3756baa1382ca2), which has a successful GitHub Actions run. The default `main` branch is a repository overview and earlier foundation. Do not assume the later local development features are present in this public snapshot.

## 1. Prepare a clean environment

Use a dedicated unprivileged Linux account or disposable VM, with no production credentials, private records, or third-party systems connected. Keep development services on loopback.

Check your tools:

```bash
git --version
python3 --version
node --version
npm --version
curl --version
```

The public CI workflow uses Python 3.12, and the frontend uses Vite 8 and React 19. Use a compatible Node.js release; the documented local development machine used Node.js 24. Check dependency requirements before installation.

## 2. Retrieve the reviewed public snapshot

```bash
git clone https://github.com/Nutnasty88/NUTTZ-OS.git
cd NUTTZ-OS
git switch --detach f4cc7a5471c24e7ff1c7c937dc3756baa1382ca2
git status --short
git log -1 --oneline
```

Expected: a clean working tree at the named commit. This intentionally pins the public evidence checkpoint instead of assuming the changing branch head matches every historical feature.

## 3. Understand the repository layout

| Path | Purpose |
| --- | --- |
| [backend/app/](https://github.com/Nutnasty88/NUTTZ-OS/tree/f4cc7a5471c24e7ff1c7c937dc3756baa1382ca2/backend/app) | FastAPI application and API routes |
| [backend/tests/](https://github.com/Nutnasty88/NUTTZ-OS/tree/f4cc7a5471c24e7ff1c7c937dc3756baa1382ca2/backend/tests) | Backend regression suite |
| [frontend/](https://github.com/Nutnasty88/NUTTZ-OS/tree/f4cc7a5471c24e7ff1c7c937dc3756baa1382ca2/frontend) | React/Vite dashboard source |
| [core/](https://github.com/Nutnasty88/NUTTZ-OS/tree/f4cc7a5471c24e7ff1c7c937dc3756baa1382ca2/core) | Earlier application layout; distinct from top-level components |
| [CI workflow](https://github.com/Nutnasty88/NUTTZ-OS/blob/f4cc7a5471c24e7ff1c7c937dc3756baa1382ca2/.github/workflows/backend-tests.yml) | Reproducible Python regression job |

Run the following backend and frontend steps from the repository root rather than a nested `core` directory.

## 4. Install backend dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r backend/requirements.txt -r backend/requirements-dev.txt
python -m pip check
```

The dependency file includes FastAPI, Uvicorn, Docker's Python client, psutil, Pydantic, requests, and pytest through the development requirements. Installing a client library does not require you to grant access to a Docker daemon, connect an external service, or run a privileged process.

## 5. Check the project with the existing regression suite

```bash
PYTHONPATH=backend python -m pytest -q backend/tests
```

The public GitHub Actions job for the pinned commit recorded **341 passed, 2 warnings in 6.31 seconds** on October 13, 2026. Your results and timing can differ. The warnings in that run relate to FastAPI startup event deprecation. Review actual failures rather than assuming success.

![Actual public GitHub Actions status for the pinned development commit](ci-status.jpg)

![Actual public regression output: 341 passed, 2 warnings in 6.31 seconds](ci-regression.jpg)

[Open the original public CI run](https://github.com/Nutnasty88/NUTTZ-OS/actions/runs/38364566741) · [Open the test job](https://github.com/Nutnasty88/NUTTZ-OS/actions/runs/38364566741/job/115186487341)

A later local development checkpoint recorded 478 passing backend tests. It is separately documented in the [portfolio case study](https://github.com/Nutnasty88/jasonschlagel/blob/main/projects/NUTTZ-OS.md); it is not the public CI run above. No new regression run was executed for this documentation update.

## 6. Build the frontend

From the same repository root:

```bash
cd frontend
npm ci
npm run build
```

The package lock is present in this branch. A successful build produces a `dist/` output directory. If dependency resolution fails, use the configured compatible Node.js release and review the actual package error; do not disable integrity checks or replace the lock file merely to suppress an error.

## 7. Preview the dashboard locally

```bash
npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

Open `http://127.0.0.1:5173` in your browser. Without its backend, the dashboard may display offline or empty-data states. That is not evidence of a running backend or completed work. This preview is for visual inspection of the interface only, using an isolated development environment.

The public frontend connects to a local backend on port 8000; do not point it toward a live or third-party system.

## 8. Optional local health check

Use a separate terminal in the clean, disposable checkout with the virtual environment active. Before starting any backend, confirm no existing mission database, credentials, Docker socket, or external integrations are present. The checked-in application includes startup recovery logic; do not start it against an existing work database as part of a preview.

```bash
source .venv/bin/activate
PYTHONPATH=backend python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In another terminal:

```bash
curl -fsS http://127.0.0.1:8000/api/health
```

The route implementation returns a JSON object containing `"status": "healthy"` and an ISO timestamp. This checks basic connectivity only. The end-to-end boot sequence was not executed during the documentation update, so these are source-checked instructions, not a claim that the complete stack was freshly validated.

Do not grant elevated privileges or expose the development service publicly to work around local startup errors.

## 9. Capture real application evidence

For an accurate project portfolio, take screenshots from your own running local instance after verifying the checkout and health status.

- Capture the dashboard overview with synthetic or empty records.
- Capture neutral status cards or a read-only demonstration report.
- Record the branch, commit and date alongside the pictures.
- Exclude private hostnames, local file paths, tokens, real user records, browser tabs and account information.
- Inspect images before publishing. Never describe a mockup or GitHub Actions screenshot as a live application screenshot.

The current guide includes actual CI evidence. Live dashboard captures are pending verified images from a running local instance.

## 10. Troubleshooting and cleanup

| Symptom | Check |
| --- | --- |
| Python import error | Activate the environment, verify dependency installation, and run from the repository root |
| Frontend dependency or build error | Check Node.js compatibility and the package lock |
| Port already in use | Stop the previous local development process; the checked-in interface expects port 8000 for its backend |
| Backend offline | Check the local health route and server output; do not assume the frontend itself proves connectivity |
| Tests fail | Capture the exact failure and checkout commit; compare with the recorded CI run |

Stop the local processes with Ctrl+C in their terminals. Run `deactivate` in the Python terminal. Keep local state and private artifacts out of public commits.

## Further reading

- [Repository overview](README.md)
- [Public development branch](https://github.com/Nutnasty88/NUTTZ-OS/tree/v2-foundation)
- [Portfolio case study](https://github.com/Nutnasty88/jasonschlagel/blob/main/projects/NUTTZ-OS.md)

This is a research and development project, not an independently assured production service.
