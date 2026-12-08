# Intervals.icu MCP server

An [MCP](https://modelcontextprotocol.io) server that connects Claude, or any other MCP client, to [Intervals.icu](https://intervals.icu). Claude can look at your activities, fitness/fatigue (CTL/ATL/TSB), power curve and wellness to give training advice, and put planned workouts on your calendar.

It runs in two ways:

- **Locally**: the Claude desktop app starts it on your computer (stdio).
- **On a server**: it runs as a small web service (Streamable HTTP), protected by a token, so you can use it from anywhere.

## Tools

**Read**

| Tool | What Claude gets |
|---|---|
| `athlete_profile` | FTP, LTHR, max HR, zones per sport |
| `weekly_summary` | Hours / km / load per week, split by sport, plus time in power and HR zones (default 12 weeks) |
| `list_activities` | Compact list of sessions with load, power, HR, EF, decoupling (default 28 days) |
| `activity_detail` | One session in depth, including zone times and its intervals/laps |
| `power_curve` | Best 5s–60min power, last 42 days vs. the 42 days before, with % change |
| `fitness_trend` | Daily CTL, ATL, TSB and ramp rate (default 90 days) |
| `wellness` | Resting HR, HRV, sleep, weight, subjective scores (default 28 days) |
| `planned_workouts` | What's on your calendar (default next 14 days), with event ids |

**Write** (planned workouts only)

| Tool | What it does |
|---|---|
| `create_workout` | Adds a structured workout on a day; returns the load Intervals.icu calculated |
| `update_workout` | Moves, renames or restructures a planned workout |
| `delete_workout` | Removes a planned workout |

Safety: the write tools refuse to touch anything that isn't a planned workout (races, notes, completed activities). The read tools are marked read-only and the write tools as changing data, so MCP clients can ask for your permission before each write. Don't choose "always allow" for update/delete.

## Configuration

All settings are environment variables:

| Variable | Needed for | Description |
|---|---|---|
| `INTERVALS_API_KEY` | always | Intervals.icu → Settings → Developer Settings → API key |
| `INTERVALS_ATHLETE_ID` | always | Your athlete ID, visible in the URL when logged in (`i12345`) |
| `TIMEZONE` | optional | e.g. `Europe/Brussels`. Decides what "today" is; set it on a server, which usually runs in UTC |
| `MCP_TRANSPORT` | server | `stdio` (default) or `http` |
| `MCP_AUTH_TOKEN` | server | Secret token clients must send. The server refuses to start in HTTP mode without one |
| `HOST`, `PORT` | server | Default `0.0.0.0` and `8000` |

## Run locally with the Claude desktop app

1. **Install uv** (it runs the script and installs its dependencies automatically).
   - Mac: `curl -LsSf https://astral.sh/uv/install.sh | sh`
   - Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
2. **Put `server.py` in a fixed folder**, e.g. clone this repo to `~/intervals-icu-mcp`.
3. **Get your API key and athlete ID** (see the table above).
4. **Test it once** in a terminal (it should start and wait silently; stop with Ctrl+C):
   ```
   INTERVALS_API_KEY=yourkey INTERVALS_ATHLETE_ID=i12345 uv run ~/intervals-icu-mcp/server.py
   ```
5. **Add it to the Claude desktop app.** Settings → Developer → Edit Config opens `claude_desktop_config.json`. Add:
   ```json
   {
     "mcpServers": {
       "intervals": {
         "command": "/full/path/to/uv",
         "args": ["run", "/full/path/to/intervals-icu-mcp/server.py"],
         "env": {
           "INTERVALS_API_KEY": "yourkey",
           "INTERVALS_ATHLETE_ID": "i12345"
         }
       }
     }
   }
   ```
   Find the full path to uv with `which uv` (Mac) or `where uv` (Windows). Using the full path avoids the "spawn uv ENOENT" error.
6. **Fully quit and reopen the Claude desktop app.** "intervals" should appear in the tools menu.

## Run on a server

With `MCP_TRANSPORT=http` the same `server.py` becomes a web service:

- `POST /mcp`: the MCP endpoint (Streamable HTTP, stateless, so it can be restarted or scaled without losing anything)
- `GET /health`: returns `{"status": "ok"}` for the hosting platform's health checks (no token needed)

One deployment serves one Intervals.icu account: the API key in its environment.

### 1. Create a token

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Every request to `/mcp` must carry this token, otherwise it gets `401 Unauthorized`. Treat it like a password: anyone with the token can read your training data and change your planned workouts.

### 2. Start the server

**With Docker**

```bash
cp .env.example .env    # then fill in your key, athlete ID, timezone and token
docker build -t intervals-icu-mcp .
docker run -d --name intervals-mcp --env-file .env -p 8000:8000 intervals-icu-mcp
```

**Without Docker**

```bash
pip install -r requirements.txt
export INTERVALS_API_KEY=yourkey INTERVALS_ATHLETE_ID=i12345 TIMEZONE=Europe/Brussels
export MCP_TRANSPORT=http MCP_AUTH_TOKEN=yourtoken
python server.py
```

Check it with `curl http://localhost:8000/health`.

### 3. Host it

Any service that runs a Docker container and gives it an **HTTPS** address works, e.g. Fly.io, Railway, Render, Google Cloud Run, or your own VPS behind a reverse proxy (Caddy, nginx). Set the variables from `.env.example` as secrets in the platform's settings, not in the image. Most platforms set `PORT` themselves; the server picks it up. Always use HTTPS, otherwise the token travels in plain text.

### 4. Connect a client

The server URL is `https://your-host/mcp`. Pass the token in one of two ways:

- **As a header** (preferred), if your client lets you set headers:
  `Authorization: Bearer <token>`.
  For example in Claude Code:
  ```bash
  claude mcp add --transport http intervals https://your-host/mcp --header "Authorization: Bearer <token>"
  ```
- **In the URL**, for clients that only accept a URL:
  `https://your-host/mcp?token=<token>`.
  The whole URL is then the secret, so don't share it. The server doesn't write request URLs to its logs.

## Try it

- "Look at my last 12 weeks and tell me if my build is consistent."
- "How fatigued am I right now, and should tomorrow be easy?"
- "Analyse my last interval session."
- "Plan next week: 8 hours, two quality sessions, around what's on my calendar."
- "Has my 20-minute power improved since summer?"
- "Move Thursday's intervals to Saturday."

## Files

| File | Purpose |
|---|---|
| `server.py` | The whole server: tools, Intervals.icu API calls, stdio and HTTP modes |
| `requirements.txt` | Dependencies for the server/Docker setup (for local use, uv reads them from the top of `server.py`) |
| `Dockerfile` | Container image that runs the server in HTTP mode |
| `.env.example` | Template for the environment variables |

## Notes

- Pinned to MCP SDK v1 (`mcp>=1.10,<2`); v2 renamed FastMCP.
- Field names were written from the Intervals.icu API docs but not tested against a live account. If a value is missing in Claude's answers, the field name may differ; that's a one-line fix in the field mappings.
- Your API key is only sent to intervals.icu. Locally it stays in the Claude config file; on a server, in the platform's secrets.
