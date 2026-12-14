# Canvas LMS MCP Server

A remote MCP server (Streamable HTTP) that gives AI clients read-only access to SNU eTL (`myetl.snu.ac.kr`).
Users sign in with their Canvas ID and password, or paste a Canvas access token.

## Settings

| Variable | Meaning |
|---|---|
| `PUBLIC_URL` | Public https URL of this server |
| `SERVER_SECRET` | Encrypts client IDs and tokens. `openssl rand -hex 32`. Changing it signs everyone out |
| `PORT`, `HOST` | Listen address (default `0.0.0.0:8787`) |
| `TRUST_PROXY=1` | Use `X-Forwarded-For` for the sign-in rate limit |

## Run

```bash
uv sync
uv run canvas-mcp
```

With Docker, put `SERVER_SECRET=...` in `.env` next to `compose.yaml` and run `docker compose up -d`.
The container downloads the latest `main` from GitHub each time it starts, so `docker compose restart` updates it.

Put it behind a TLS reverse proxy. In claude.ai, add a custom connector with `https://<your-host>/mcp`.

To serve it under a path such as `https://mcp.example.com/etl`, set `PUBLIC_URL=https://mcp.example.com/etl`.
The OAuth discovery addresses live at the domain root, so Caddy needs two extra routes:

```
mcp.example.com {
	handle /.well-known/oauth-protected-resource/etl/mcp {
		reverse_proxy 127.0.0.1:44333
	}
	handle /.well-known/oauth-authorization-server/etl {
		rewrite * /.well-known/oauth-authorization-server
		reverse_proxy 127.0.0.1:44333
	}
	handle_path /etl/* {
		reverse_proxy 127.0.0.1:44333
	}
}
```

The connector URL is then `https://mcp.example.com/etl/mcp`.

## How it works

- The server is its own OAuth server and stores nothing: client IDs, codes and tokens are encrypted with `SERVER_SECRET`.
- Password sign-in submits the Canvas login form, then creates a personal access token ("MCP connector").
  If Canvas forbids that, the Canvas web session is used instead and kept in `/data/sessions.bin`.
  The password is never stored.
- Access tokens last 1 hour, refresh tokens 180 days.
- `get_file` and `read_file` give 1-hour download links (`/f/<id>/<name>`) that stream the file from Canvas.
- `fetch_url` reads Canvas links with the user's login and other links without it. Private network addresses are blocked.

## Tools

`get_profile`, `list_courses`, `get_course`, `list_assignments`, `get_assignment`, `get_submission`, `list_modules`,
`list_module_items`, `list_pages`, `get_page`, `list_announcements`, `list_discussions`, `get_discussion`, `list_files`,
`get_file`, `read_file` (PDF, PowerPoint, Word, Excel, HWPX, HTML, text, images), `fetch_url`, `get_todo`,
`get_upcoming_events`, `list_planner_items`, `list_calendar_events`, `get_grades`.
