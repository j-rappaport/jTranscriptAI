# jTranscript AI

Court transcription SaaS. FastAPI backend + React frontend.

## Structure
- `main.py` — FastAPI backend (all API routes, DB, transcription)
- `postprocess.py` — Post-processing rules applied to AssemblyAI output (editable transcript only; add rules to `RULES`). Optional post-processing rules go in `OPTIONAL_RULES` and get a button via `OPTIONAL_POSTPROCESSING` in `frontend/src/review/info.js`
- `frontend/src/App.jsx` — main upload page + login
- `frontend/src/review/` — transcript review UI. `ReviewPage.jsx` loads the job and edits blocks; parts: `BlockRow.jsx` (row + text box), `SpeakerPicker.jsx`, `AudioPanel.jsx`, `TranscriptInfo.jsx`, `HeaderBar.jsx`, `MacroEditor.jsx`, `ErrorCheckPanel.jsx`, `ShortcutsHelp.jsx`; hooks `useBlockSaving` (saves, stale-tab protection), `useUndoHistory`, `useErrorCheck`, `useTranscriptInfo`, `useMacros`
- `frontend/src/checks.js` — Check for errors (spelling with nspell, duplicate speakers)
- `frontend/src/autoEdit.js` — automatic edits while typing on the Review page (macros, auto-capitalization); each rule returns the new text and the ranges it changed, which the page flashes
- `legal/terms-of-service.html` — Terms of Service, served at `/terms` (`.pdf` is a printed copy). Users must accept it (`frontend/src/TermsGate.jsx`) before using the app; bump `TERMS_VERSION` in `main.py` when it changes so everyone accepts again
- `frontend/dist/` — built frontend (must be committed for deploy)
- `deploy/aws/` — AWS server setup (see Stack); `deploy.ps1` — deploy to it
- `uploads/` — temporary audio files; `storage/` — stored audio in local development (S3 in production)

## Stack
- Backend: FastAPI, psycopg2, AssemblyAI
- Frontend: React + Vite
- Database: Postgres (Supabase, moving on the `aws-migration` branch to Postgres in Docker on the AWS server, backed up nightly to S3); audio in S3
- Deploy: Railway (moving to one AWS EC2 server, Ohio region us-east-2). AWS CLI profiles: `crp-deploy` (deploy-only key, used by `deploy.ps1`) and `crp-admin` (short-lived, from `aws login --profile crp-admin` in a browser session; no permanent admin key). `deploy.ps1` ships the last commit; server setup is in `deploy/aws/` (Docker Compose: Postgres, app, Caddy for HTTPS); secrets in Parameter Store under `/crp/`; no SSH, use Session Manager

## Key facts
- Single user auth via HTTP Basic Auth (credentials in .env)
- Audio files deleted when new job uploaded
- Frontend must be rebuilt (`npm run build` in frontend/) and dist committed on every frontend change
- Local dev: `dev.ps1` starts a local Postgres copy (portable, `%LOCALAPPDATA%\pgsql`, data in `pgdata-crp`, port 5433), uvicorn on 8000, Vite on 5173; `.env` has `LOCAL_STORAGE=1` so audio stays in `storage/`
- Production: Railway serves everything from main.py

## Ignore
- frontend/node_modules/
- venv/
- frontend/dist/assets/ (build artifacts)