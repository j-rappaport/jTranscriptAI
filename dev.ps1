$root = $PSScriptRoot

# Local database copy (portable Postgres 17 on port 5433); "status" exits non-zero when it isn't running
$pg = "$env:LOCALAPPDATA\pgsql\bin\pg_ctl.exe"
$pgData = "$env:LOCALAPPDATA\pgdata-crp"
& $pg -D $pgData status | Out-Null
if ($LASTEXITCODE -ne 0) { & $pg -D $pgData -o "-p 5433" -l "$pgData\server.log" start }

Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$root'; .\venv\Scripts\activate; uvicorn main:app --reload --port 8000"

Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$root\frontend'; npm run dev"
