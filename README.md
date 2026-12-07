# fatmpc-mcp

**Full access to your PC via MCP.** A small remote [MCP](https://modelcontextprotocol.io) server that lets a web chat app (the Gemini web app, and others that support custom MCP connectors) read and write files and run shell commands on your machine, with OAuth 2.1 and a passphrase in front.

It exists so you can use a model that only lives in a chat UI as if it were a coding agent. The main use is the [`use-gemini-neon`](https://github.com/Wizhill05/mySKILLS/tree/main/use-gemini-neon) skill: Gemini's Neon model reads your project, edits files and builds things through this server, and your own coding agent (Claude Code or similar) hands it work through the bridge in [`bridge/`](bridge).

> [!WARNING]
> In full mode, whoever connects (the chat app, plus any text the model reads that can steer it) can do anything your user account can do. Read [Security](#security) before you run this, and prefer a VM or a dedicated user account over your daily machine.

## Tools

| Tool | What it does |
|---|---|
| `list_files` | List a folder as a tree |
| `read_file` | Read a file, with offset and limit |
| `search` | Regex search across files |
| `write_file` | Create or overwrite a file |
| `edit_file` | Replace text in a file |
| `run_command` | Run a bash command (max 600 s), with network |
| `start_background` | Start a long-running process (dev server, tunnel, watcher) as a systemd user unit, full mode only |
| `stop_background` | Stop one, full mode only |

## Modes

- **Full** (`ACCESS=full`): the whole filesystem, a normal shell with network access, background processes. No sudo. The server's own folder and a few sensitive paths are protected (see below).
- **Sandboxed** (`WORKSPACE=/some/folder`): the model sees one folder only, mounted at `/workspace`. Commands run in a [bubblewrap](https://github.com/containers/bubblewrap) sandbox with a read-only `/usr` and `/etc`, a private `/tmp` and home, and no network unless you set `ALLOW_NETWORK=1`. Use this if you don't need more.

## Requirements

- Linux with systemd user services (for `install.sh`; you can run `server.py` by hand without systemd)
- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 and the dependencies)
- `bubblewrap` (`sudo apt install bubblewrap`)
- A stable public **https** URL that reaches the server. Chat apps connect from their own cloud, so `localhost` is not enough. See [Getting a public URL](#getting-a-public-url).

## Quick start

```bash
git clone https://github.com/Wizhill05/fatmpc-mcp.git
cd fatmpc-mcp
./install.sh https://mcp.example.com            # full access
./install.sh https://mcp.example.com ~/projects # or: sandboxed to one folder
```

`install.sh` runs `uv sync`, writes `~/.config/fatmpc-mcp/env`, installs and starts a `fatmpc-mcp.service` user unit, and prints the MCP URL and your passphrase. Then:

```bash
./run.sh status          # service state and /health
./run.sh logs
./run.sh passphrase      # show the passphrase; ./run.sh passphrase <new> sets one
./run.sh restart         # after editing ~/.config/fatmpc-mcp/env
```

Run `sudo loginctl enable-linger $USER` once if the service should start at boot without you logged in.

Without systemd:

```bash
uv sync
PUBLIC_URL=https://mcp.example.com ACCESS=full .venv/bin/python server.py
```

## Getting a public URL

Any tunnel that gives you a stable https URL pointing at `127.0.0.1:8791` works. The setup I use is a Cloudflare named tunnel (needs a domain on Cloudflare):

```bash
cloudflared tunnel login
cloudflared tunnel create fatmpc-mcp
cloudflared tunnel route dns fatmpc-mcp mcp.example.com
cat > ~/.cloudflared/fatmpc-mcp.yml <<'EOF'
tunnel: <the tunnel id printed by create>
credentials-file: /home/<you>/.cloudflared/<the tunnel id>.json
ingress:
  - hostname: mcp.example.com
    service: http://127.0.0.1:8791
  - service: http_status:404
EOF
./install.sh https://mcp.example.com full --tunnel ~/.cloudflared/fatmpc-mcp.yml
```

The server hides `~/.cloudflared` from the model, so the tunnel credentials stay out of reach. A quick `trycloudflare.com` tunnel works for a first test but gets a new URL on every restart, which means reconnecting the app each time. Other tunnels (Tailscale Funnel, ngrok, a reverse proxy on a server you own) should work the same way; I've only run it through Cloudflare.

## Connect a chat app

1. In the app, add a custom MCP connector with the URL `https://mcp.example.com/mcp`.
2. The app opens a login page served by this server. Enter the passphrase.
3. Give the connector a name you'll recognise (the bridge types `@<first word>` to pick it; its default is **Fatmpc Mcp**).

**Gemini web app:** open `https://gemini.google.com/app`, go to Settings → Connectors (also at `gemini.google.com/u/<n>/customize/connectors`), and add a custom app with the MCP URL. The exact labels change over time. Gemini asks before each new tool the first time; set the tools to "Always allow" if you want unattended runs.

## Configuration

Set in `~/.config/fatmpc-mcp/env` (or the environment, when running by hand).

| Variable | Default | Meaning |
|---|---|---|
| `PUBLIC_URL` | required | The https URL your tunnel serves, without `/mcp` |
| `PORT` | `8791` | Local port |
| `ACCESS` | | `full` for whole-machine access |
| `WORKSPACE` | | Folder for sandboxed mode (used when `ACCESS` isn't `full`) |
| `ALLOW_NETWORK` | off | `1` gives the sandbox network access |
| `STATE_DIR` | `./state` | Passphrase and OAuth tokens (mode 600) |
| `FATMPC_HIDDEN` | | Extra paths, colon-separated, to hide from the model |
| `FATMPC_READONLY` | | Extra paths, colon-separated, the model may read but not write |
| `PATH` | your shell's, at install | `PATH` for commands the model runs |

## Security

What it does:

- OAuth 2.1 with dynamic client registration and PKCE. Logging in needs the passphrase in `state/passphrase`. Wrong guesses are rate limited (5 per attempt, 10 per 15 minutes overall, then locked). Access tokens last 7 days, refresh tokens 30.
- In full mode, commands run under `bwrap` with `no_new_privs`, so there is no sudo or setuid escalation, in their own PID namespace (they can't see or signal the server) and without nested user namespaces (they can't undo the mounts).
- Hidden from both the file tools and the shell: this repo's folder (so the passphrase, tokens and server code), `~/.cloudflared`, `/run/user/<uid>` (the systemd and D-Bus sockets), and the Docker and LXD sockets.
- Read-only: `~/.config/systemd`, `~/.ssh`, and the shell startup files (`.bashrc`, `.profile`, and friends), so the model can't plant something that later runs outside the protections.
- `/proc`, `/sys` and `/dev` are off limits to the file tools.

What it does not do. In full mode the model can read everything else your user can: browser profiles and cookies, API keys and tokens in your home folder, git credentials, other projects. Anything it reads can end up in the chat provider's logs. It can also delete or overwrite anything you can. Text in files or on web pages the model reads can try to steer it (prompt injection). So:

- Use a VM, a spare machine or a separate user account. Don't keep secrets you care about in that user's home.
- Add secret locations to `FATMPC_HIDDEN`.
- Choose a long random passphrase (`./run.sh passphrase <new>`), and keep the URL private.
- Use sandboxed mode when a single folder is enough.
- Revoke access by deleting `state/oauth.json` and restarting.

## Tests

`tests/e2e.py` runs the OAuth flow and then checks the tools and the protections against a running server. Use a throwaway instance:

```bash
STATE_DIR=/tmp/fatmpc-test PUBLIC_URL=http://127.0.0.1:8793 PORT=8793 ACCESS=full .venv/bin/python server.py &
uv run --no-project --with httpx python tests/e2e.py http://127.0.0.1:8793 "$(cat /tmp/fatmpc-test/passphrase)" full "$PWD"
```

Use mode `sandbox` (with `WORKSPACE=...`) for sandboxed mode.

## The Gemini bridge

[`bridge/`](bridge) has two commands that let a coding agent in a terminal hand work to Gemini through its web UI, using this server as Gemini's hands:

- `ask-gemini` opens a Gemini chat in a Chrome it controls (through [agent-browser](https://www.npmjs.com/package/agent-browser) and the Chrome DevTools Protocol), selects the model, attaches this connector and sends the task. It waits for the answer and prints it.
- `gemini-inbox` is what Gemini runs through `run_command` to hand its answer back as a file and, in a longer session, to wait for follow-up questions.

```bash
(cd bridge && ./install.sh)    # copies to /usr/local/bin as root-owned files (sudo)
npm install -g agent-browser   # see its README for details
```

Every setting is an environment variable (`ask-gemini --help` lists them): which Chrome and profile to use, the debugging port, the display, the Google account, the connector name. The full setup and how an agent should use it is in the [`use-gemini-neon` skill](https://github.com/Wizhill05/mySKILLS/tree/main/use-gemini-neon).

## License

MIT, see [LICENSE](LICENSE).
