# web-floor

A browser UI backed by a Flask gateway. The gateway runs a spec-literal
**floor manager** (the default path for multi-agent conversations — it owns
conversant/floor state and routes each event per the Open Floor Protocol
Pass-Through / Delegate-to-Convener table) and keeps a **raw relay** for
manual single-agent pokes. See [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Features
- Floor-managed multi-agent conversations via `/api/floor/send`,
  `/api/floor/stream` (incremental NDJSON), and `/api/floor/state`
- Floor-holder status: an agent can stream a "working on it" note and the
  gateway re-requests its finished answer (`resumeAfterFloorHolder`)
- Invite/uninvite agents
- Send utterances (broadcast or selected agents)
- Directed utterance routing by leading conversational name (`to.speakerUri`)
- Grant/revoke floor events per agent
- Conversation history with conversational-name preference
- Agent status indicators (idle/error/working pulse)
- Incoming/outgoing envelope logging
- Two UIs in `public/`: general-purpose `index.html` and `cafeteria-ops.html`
  (a task-styled "Cafeteria Ops Planner" board over the same gateway)

## Architecture

![web-floor architecture](architecture.svg)

## Run locally (Flask gateway + JS client)
```bash
cd implementations/web-floor
python -m pip install -r requirements.txt
python api/flask_gateway.py
```

Open: `http://localhost:8090` for the general-purpose UI, or
`http://localhost:8090/cafeteria-ops.html` for the Cafeteria Ops Planner
(expects the cafeteria-ops convener plus specialists on
`127.0.0.1:8300`–`8310`; see `harness/known_agents.json`).

## Run independent CLI test harness
The web-based test harness has been removed. Use the standalone Python harness launcher:

```bash
cd implementations/web-floor
python ofp_test.py
```

The CLI is used only to launch `ofp_test.py`; all test setup and execution is handled in the GUI.

### ofp_test UI at a glance

The `ofp_test.py` window has two main areas:

- Left side (Test Setup): choose event type, transport mode, timeout, known agents/custom URLs, and run controls.
- Right side (Results): view per-request results, filter by agent/event/result, inspect JSON details, and open charts.

Common actions:

- Run/Stop requests to selected targets.
- Append or clear results between runs.
- Export results to JSON.
- Open summary charts for event counts and processing time.

Legacy headless CLI passthrough is still available for automation:

```bash
python ofp_test.py cli list-agents
python ofp_test.py cli run --event getManifests --all-known --transport gateway
```

Optional environment variables:
- `PORT` (default `8090`)
- `HOST` (default `0.0.0.0`)
- `DEBUG` (default `false`)
- `CORS_ALLOW_ORIGINS` (default `*`, comma-separated list supported)
- `GATEWAY_TARGET_ALLOWLIST` (optional comma-separated URL prefixes)
- `AGENT_ACCESS_KEYS` (optional) access keys for agents that require one, such as Verity:
  comma-separated `urlPrefix=key` pairs, for example
  `https://secondassistant.pythonanywhere.com/verity/=<key>`. The gateway sends a key
  (as `Authorization: Bearer <key>`) only to URLs that start with its prefix. The
  CLI harness uses the same setting.

The gateway also reads these settings from `web-floor/.env` (git-ignored), one
`NAME=value` per line, when they are not already set in the environment.

## Deploy on Vercel
Deploy this folder as its own Vercel project with Root Directory set to `implementations/web-floor`.

Included deployment files:
- `api/index.py` for the Vercel Python entrypoint
- `requirements.txt` for Flask
- `vercel.json` to serve static UI from `public/` and route gateway APIs to Python

Current Vercel routing behavior:
- `public/**` served by `@vercel/static` (so `cafeteria-ops.html` is reachable
  at `/cafeteria-ops.html`)
- `/api/*` and `/health` routed to `api/index.py` (`@vercel/python`)
- `/` served as `public/index.html`

Recommended environment variables:
- `CORS_ALLOW_ORIGINS` set to your deployed web-floor origin, or `*` for broad access
- `GATEWAY_TARGET_ALLOWLIST` set to the public agent URL prefixes you want this proxy to reach
- `AGENT_ACCESS_KEYS` with the keys for agents that require one (the same line as in your local `.env`, public URLs only)

Important notes for Vercel:
- `localhost` agents in `public/app.js` will not work from a deployed Vercel project
- The known-agent dropdown hides `localhost` endpoints when the client is served from a non-local web host, and shows them when running locally
- Use public HTTPS agent endpoints for Stella, TimeAgent, and any other invited agents
- Redeploy without cache after changing gateway configuration

If the UI is hosted elsewhere, set a gateway URL via either:
- query param: `?gateway=http://localhost:8090`
- global before `app.js`: `window.WEB_FLOOR_GATEWAY_BASE_URL = "http://localhost:8090"`

## Notes
- Floor-managed traffic goes through `/api/floor/*` (routed by
  `floor_router.py`); `/api/proxy-send` / `/api/proxy-stream` in
  `api/flask_gateway.py` remain a stateless single-agent relay for manual pokes.
- Node runtime is not required for this implementation.
- Known agents for the general-purpose UI are configured in `public/app.js`
  (`KNOWN_AGENTS`); `cafeteria-ops.html` carries its own fixed roster.
- Localhost entries in the known-agent UI are only shown in local client contexts.
- Additional architecture detail is available in `ARCHITECTURE.md` and `architecture.mmd`.
