"""fatmpc-mcp: full access to your PC over MCP, for web chat apps (Gemini, ChatGPT, Claude.ai, ...).

ACCESS=full: whole filesystem, unsandboxed shell with network, background processes via systemd-run.
Otherwise (sandboxed folder mode):
- File tools only touch paths inside WORKSPACE (realpath-checked, symlink escapes rejected).
- run_command executes inside a bubblewrap sandbox that can see only WORKSPACE (read-write),
  read-only system dirs (/usr, /etc), a private /tmp, and a private home. No network by default.
- OAuth 2.1 with Dynamic Client Registration; the consent page asks for a passphrase.
"""

from __future__ import annotations

import asyncio
import functools
import html
import json
import os
import re
import secrets
import signal
import subprocess
import time
from pathlib import Path

from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.types import ToolAnnotations

HERE = Path(__file__).resolve().parent
FULL = os.environ.get("ACCESS") == "full"  # full: whole filesystem, unsandboxed shell, network
HOME = os.path.expanduser("~")
ROOT = "/" if FULL else os.path.realpath(os.environ.get("WORKSPACE", str(HERE.parent / "workspace")))
PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")
PORT = int(os.environ.get("PORT", "8791"))
STATE_DIR = Path(os.environ.get("STATE_DIR", str(HERE / "state")))
ALLOW_NETWORK = FULL or os.environ.get("ALLOW_NETWORK") == "1"
SANDBOX_PATH = "/workspace"  # where the model sees the folder
SCOPE = "workspace"
ACCESS_TTL = 7 * 24 * 3600
REFRESH_TTL = 30 * 24 * 3600
MAX_OUTPUT = 30_000
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".next", "dist", "build"}

STATE_DIR.mkdir(parents=True, exist_ok=True)
SANDBOX_HOME = STATE_DIR / "sandbox-home"
SANDBOX_HOME.mkdir(exist_ok=True)
os.makedirs(ROOT, exist_ok=True)

PASSPHRASE_FILE = STATE_DIR / "passphrase"
if not PASSPHRASE_FILE.exists():
    PASSPHRASE_FILE.write_text(secrets.token_urlsafe(18))
    PASSPHRASE_FILE.chmod(0o600)
PASSPHRASE = PASSPHRASE_FILE.read_text().strip()

# ------------------------------------------------ protection of the server itself (full mode)
# The model must not be able to change its own server, credentials or anything that later runs
# outside the sandbox. HIDDEN: invisible to commands and file tools. READONLY: visible, not writable.
UID = os.getuid()
HIDDEN = [str(HERE), os.path.join(HOME, ".cloudflared"), f"/run/user/{UID}", "/run/docker.sock",
          "/var/lib/lxd/unix.socket", "/var/snap/lxd/common/lxd/unix.socket"]
# Extra protected paths, colon-separated (for example your tunnel credentials or a password store).
HIDDEN += [os.path.expanduser(p) for p in os.environ.get("FATMPC_HIDDEN", "").split(":") if p]
READONLY = [os.path.join(HOME, p) for p in (
    ".config/systemd", ".ssh", ".bashrc", ".profile", ".bash_profile", ".bash_login", ".bash_logout",
    ".bash_aliases", ".local/bin/env")]
READONLY += [os.path.expanduser(p) for p in os.environ.get("FATMPC_READONLY", "").split(":") if p]
NO_FILE_TOOLS = ["/proc", "/sys", "/dev"]  # pseudo-filesystems (e.g. /proc/self/mem) are off limits
HIDDEN = [os.path.realpath(p) for p in HIDDEN]
READONLY = [os.path.realpath(p) for p in READONLY]


def _under(path: str, roots: list[str]) -> bool:
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


FAIL_WINDOW, FAIL_LIMIT = 900, 10  # global lockout: 10 wrong passphrases in 15 min locks login
FAILED_AT: list[float] = []


# ---------------------------------------------------------------- OAuth provider


class Provider:
    """Minimal persistent OAuth authorization server. One user: whoever knows the passphrase."""

    def __init__(self, path: Path):
        self.path = path
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.access: dict[str, AccessToken] = {}
        self.refresh: dict[str, RefreshToken] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.pending: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self.failures: dict[str, int] = {}
        if path.exists():
            data = json.loads(path.read_text())
            self.clients = {k: OAuthClientInformationFull.model_validate(v) for k, v in data["clients"].items()}
            self.access = {k: AccessToken.model_validate(v) for k, v in data["access"].items()}
            self.refresh = {k: RefreshToken.model_validate(v) for k, v in data["refresh"].items()}

    def _save(self) -> None:
        now = time.time()
        self.access = {k: v for k, v in self.access.items() if not v.expires_at or v.expires_at > now}
        self.refresh = {k: v for k, v in self.refresh.items() if not v.expires_at or v.expires_at > now}
        data = {
            "clients": {k: v.model_dump(mode="json") for k, v in self.clients.items()},
            "access": {k: v.model_dump(mode="json") for k, v in self.access.items()},
            "refresh": {k: v.model_dump(mode="json") for k, v in self.refresh.items()},
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    async def get_client(self, client_id: str):
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.clients[client_info.client_id] = client_info
        self._save()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        req = secrets.token_urlsafe(24)
        self.pending[req] = (client.client_id, params, time.time() + 600)
        return f"{PUBLIC_URL}/login?req={req}"

    async def load_authorization_code(self, client, authorization_code: str):
        code = self.codes.get(authorization_code)
        if code and code.client_id == client.client_id and code.expires_at > time.time():
            return code
        return None

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        at, rt = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.access[at] = AccessToken(token=at, client_id=client_id, scopes=scopes,
                                      expires_at=now + ACCESS_TTL, resource=resource, subject="owner")
        self.refresh[rt] = RefreshToken(token=rt, client_id=client_id, scopes=scopes,
                                        expires_at=now + REFRESH_TTL, resource=resource, subject="owner")
        self._save()
        return OAuthToken(access_token=at, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=rt)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str):
        rt = self.refresh.get(refresh_token)
        if rt and rt.client_id == client.client_id and (not rt.expires_at or rt.expires_at > time.time()):
            return rt
        return None

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        self.refresh.pop(refresh_token.token, None)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str):
        at = self.access.get(token)
        if at and (not at.expires_at or at.expires_at > time.time()):
            return at
        return None

    async def revoke_token(self, token) -> None:
        self.access.pop(token.token, None)
        self.refresh.pop(token.token, None)
        self._save()


provider = Provider(STATE_DIR / "oauth.json")

mcp = MCPServer(
    name="fatmpc-mcp",
    instructions=(
        f"You have full access to this Linux machine as user {os.environ.get('USER', 'the owner')}. "
        f"Relative paths resolve against the home folder {HOME}. run_command runs bash with "
        "network access; use its cwd argument. sudo, docker and systemctl are unavailable, and the "
        "server's own folder and config are protected. Commands are killed at their timeout, so use "
        "start_background for servers, tunnels and other long-running processes, and stop_background "
        "to stop them. Prefer edit_file for small changes and read a file before editing it."
    ) if FULL else (
        f"You can read, create and edit files in one project folder, shown as {SANDBOX_PATH}. "
        "Paths may be relative to it. Nothing outside it is accessible. run_command runs bash "
        f"in a sandbox whose working directory is {SANDBOX_PATH}"
        + ("." if ALLOW_NETWORK else " and has no network access.")
        + " Prefer edit_file for small changes and read a file before editing it."
    ),
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=PUBLIC_URL,
        resource_server_url=f"{PUBLIC_URL}/mcp",
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
        ),
        revocation_options=RevocationOptions(enabled=True),
    ),
)


SCOPE_NOTE = (
    "This grants whoever you authorize full access to this computer as the user running the server: "
    "every file that user can read or write, and a shell with network access."
    if FULL else "This grants file and sandboxed shell access to one folder on this computer."
)

LOGIN_PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Authorize fatmpc-mcp</title>
<style>body{{font:16px system-ui;background:#111;color:#eee;max-width:28rem;margin:4rem auto;padding:0 1rem}}
input,button{{font:inherit;padding:.6rem;width:100%;box-sizing:border-box;margin:.4rem 0;border-radius:6px;border:1px solid #444;background:#1b1b1b;color:#eee}}
button{{background:#eee;color:#111;cursor:pointer}}.err{{color:#f77}}</style>
<h2>Authorize fatmpc-mcp</h2>
<p>{scope}</p>
{error}
<form method=post><input type=hidden name=req value="{req}">
<input type=password name=passphrase placeholder="Passphrase" autofocus required>
<button>Authorize</button></form>"""


@mcp.custom_route("/login", methods=["GET", "POST"])
async def login(request: Request) -> Response:
    if request.method == "GET":
        req = request.query_params.get("req", "")
        if req not in provider.pending:
            return HTMLResponse("Authorization request expired. Start again from your chat app.", 400)
        return HTMLResponse(LOGIN_PAGE.format(req=html.escape(req), error="", scope=SCOPE_NOTE))

    form = await request.form()
    req = str(form.get("req", ""))
    entry = provider.pending.get(req)
    if not entry or entry[2] < time.time():
        provider.pending.pop(req, None)
        return HTMLResponse("Authorization request expired. Start again from your chat app.", 400)
    client_id, params, _ = entry
    now = time.time()
    FAILED_AT[:] = [t for t in FAILED_AT if t > now - FAIL_WINDOW]
    if len(FAILED_AT) >= FAIL_LIMIT:
        wait = int((FAILED_AT[0] + FAIL_WINDOW - now) / 60) + 1
        return HTMLResponse(f"Too many failed attempts. Login is locked for about {wait} more minutes.", 429)
    if not secrets.compare_digest(str(form.get("passphrase", "")), PASSPHRASE):
        FAILED_AT.append(now)
        provider.failures[req] = provider.failures.get(req, 0) + 1
        if provider.failures[req] >= 5:
            provider.pending.pop(req, None)
            return HTMLResponse("Too many attempts. Start again from your chat app.", 403)
        await asyncio.sleep(1)
        return HTMLResponse(LOGIN_PAGE.format(req=html.escape(req), error='<p class=err>Wrong passphrase.</p>', scope=SCOPE_NOTE), 401)

    provider.pending.pop(req, None)
    code = secrets.token_urlsafe(32)
    provider.codes[code] = AuthorizationCode(
        code=code,
        scopes=params.scopes or [SCOPE],
        expires_at=time.time() + 300,
        client_id=client_id,
        code_challenge=params.code_challenge,
        redirect_uri=params.redirect_uri,
        redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        resource=params.resource,
        subject="owner",
    )
    return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> Response:
    return JSONResponse({"ok": True, "workspace": ROOT, "network": ALLOW_NETWORK})


# ---------------------------------------------------------------- path confinement


def resolve(path: str, write: bool = False) -> str:
    """Map a model-supplied path to a real path the model may use, or raise."""
    if FULL:
        full = os.path.realpath(os.path.join(HOME, os.path.expanduser((path or ".").strip())))
        if _under(full, HIDDEN + NO_FILE_TOOLS):
            raise ValueError(f"'{path}' is protected and not accessible")
        if write and _under(full, READONLY):
            raise ValueError(f"'{path}' is protected and read-only")
        return full
    p = (path or ".").strip()
    if p == SANDBOX_PATH or p.startswith(SANDBOX_PATH + "/"):
        p = p[len(SANDBOX_PATH):].lstrip("/") or "."
    elif os.path.isabs(p):
        raise ValueError(f"Absolute paths must be under {SANDBOX_PATH}")
    full = os.path.realpath(os.path.join(ROOT, p))  # follows symlinks, including dangling ones
    if full != ROOT and not full.startswith(ROOT + os.sep):
        raise ValueError(f"'{path}' is outside the workspace")
    return full


def shown(full: str) -> str:
    if FULL:
        return full
    rel = os.path.relpath(full, ROOT)
    return SANDBOX_PATH if rel == "." else f"{SANDBOX_PATH}/{rel}"


# ---------------------------------------------------------------- tools

def safe(fn):
    """Turn expected failures into ToolError so the model sees the reason, with host paths hidden."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        print(f"[tool] {fn.__name__} {str(kwargs)[:120]}", flush=True)
        try:
            return fn(*args, **kwargs)
        except (ValueError, OSError, re.error) as exc:
            msg = f"{type(exc).__name__}: {exc}"
            if not FULL:
                msg = msg.replace(ROOT, SANDBOX_PATH)
            raise ToolError(msg) from exc
    return wrapper


READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


@mcp.tool(annotations=READ)
@safe
def list_files(path: str = ".", depth: int = 3) -> str:
    """List files and folders under a workspace path (default the root), up to `depth` levels."""
    base = resolve(path)
    if not os.path.isdir(base):
        raise ValueError(f"{shown(base)} is not a directory")
    out: list[str] = []
    base_depth = base.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS
                             and not _under(os.path.join(dirpath, d), HIDDEN + NO_FILE_TOOLS))
        level = dirpath.count(os.sep) - base_depth
        if level >= depth:
            dirnames[:] = []
        for d in dirnames:
            out.append(os.path.relpath(os.path.join(dirpath, d), base) + "/")
        for f in sorted(filenames):
            out.append(os.path.relpath(os.path.join(dirpath, f), base))
        if len(out) > 1000:
            out.append("... (truncated)")
            break
    return "\n".join(sorted(out)) or "(empty)"


@mcp.tool(annotations=READ)
@safe
def read_file(path: str, offset: int = 1, limit: int = 2000) -> str:
    """Read a text file with line numbers. `offset` is the 1-based first line."""
    full = resolve(path)
    with open(full, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    start = max(offset, 1) - 1
    chunk = lines[start:start + limit]
    body = "".join(f"{i:>6}\t{line}" for i, line in enumerate(chunk, start + 1))
    more = f"\n... {len(lines) - start - len(chunk)} more lines" if start + len(chunk) < len(lines) else ""
    return (body or "(empty file)") + more


@mcp.tool(annotations=WRITE)
@safe
def write_file(path: str, content: str) -> str:
    """Create a file, or overwrite it completely. Parent folders are created as needed."""
    full = resolve(path, write=True)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    existed = os.path.exists(full)
    with open(full, "w", encoding="utf-8") as f:
        f.write(content)
    return f"{'Overwrote' if existed else 'Created'} {shown(full)} ({len(content)} chars)"


@mcp.tool(annotations=WRITE)
@safe
def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    """Replace exact text in a file. old_string must match exactly once unless replace_all is true."""
    full = resolve(path, write=True)
    with open(full, encoding="utf-8") as f:
        text = f.read()
    count = text.count(old_string)
    if not old_string or count == 0:
        raise ValueError("old_string not found in file")
    if count > 1 and not replace_all:
        raise ValueError(f"old_string matches {count} times; add context or set replace_all")
    text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)
    return f"Edited {shown(full)} ({count if replace_all else 1} replacement{'s' if replace_all and count > 1 else ''})"


@mcp.tool(annotations=READ)
@safe
def search(pattern: str, path: str = ".", file_glob: str = "*", max_results: int = 200) -> str:
    """Search file contents with a Python regular expression. Returns path:line: text."""
    base = resolve(path)
    rx = re.compile(pattern)
    hits: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS
                       and not _under(os.path.join(dirpath, d), HIDDEN + NO_FILE_TOOLS)]
        for name in filenames:
            if not Path(name).match(file_glob):
                continue
            fp = os.path.join(dirpath, name)
            try:
                if os.path.getsize(fp) > 2_000_000:
                    continue
                with open(fp, encoding="utf-8") as f:
                    for n, line in enumerate(f, 1):
                        if rx.search(line):
                            hits.append(f"{fp if FULL else os.path.relpath(fp, ROOT)}:{n}: {line.rstrip()[:300]}")
                            if len(hits) >= max_results:
                                return "\n".join(hits) + "\n... (max_results reached)"
            except (UnicodeDecodeError, OSError):
                continue
    return "\n".join(hits) or "No matches"


def full_sandbox_argv(command: str, cwd: str) -> list[str]:
    """Full mode: whole filesystem and network, but no privilege escalation (no_new_privs, so no
    sudo/setuid), protected paths hidden or read-only, no systemd/docker sockets, own PID namespace
    (cannot see or signal the server), no nested user namespaces (cannot undo the mounts)."""
    argv = ["bwrap", "--bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc", "--new-session"]
    for p in HIDDEN:
        if os.path.isdir(p):
            argv += ["--tmpfs", p]
        elif os.path.lexists(p):
            argv += ["--ro-bind", "/dev/null", p]
    for p in READONLY:
        if os.path.exists(p):
            argv += ["--ro-bind", p, p]
    return argv + ["--chdir", cwd, "--", "/bin/bash", "-lc", command]


def sandbox_argv(command: str) -> list[str]:
    argv = [
        "bwrap",
        "--unshare-all", "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", "/etc", "/etc",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--bind", str(SANDBOX_HOME), "/home/sandbox",
        "--bind", ROOT, SANDBOX_PATH,
        "--chdir", SANDBOX_PATH,
        "--clearenv",
        "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
        "--setenv", "HOME", "/home/sandbox",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "TERM", "dumb",
    ]
    if ALLOW_NETWORK:
        argv += ["--share-net", "--ro-bind", "/run/systemd/resolve", "/run/systemd/resolve"]
    return argv + ["--", "/bin/bash", "-lc", command]


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=ALLOW_NETWORK))
@safe
def run_command(command: str, timeout_seconds: int = 120, cwd: str = ".") -> str:
    """Run a bash command. Returns exit code and combined stdout/stderr. Max timeout 600s.
    Sandboxed mode: cwd is ignored and the command runs in /workspace."""
    timeout_seconds = max(1, min(timeout_seconds, 600))
    if FULL:
        argv, workdir = full_sandbox_argv(command, resolve(cwd)), None
    else:
        argv, workdir = sandbox_argv(command), None
    proc = subprocess.Popen(argv, cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout_seconds)
        status = f"exit code {proc.returncode}"
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        status = f"killed after {timeout_seconds}s timeout"
    text = out.decode("utf-8", errors="replace")
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT // 2] + f"\n... ({len(text) - MAX_OUTPUT} chars cut) ...\n" + text[-MAX_OUTPUT // 2:]
    return f"[{status}]\n{text}"


if FULL:
    def _unit(name: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", name):
            raise ValueError("name may only contain letters, digits, '_', '.', '-'")
        return f"mcp-bg-{name}"

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    @safe
    def start_background(name: str, command: str, cwd: str = ".") -> str:
        """Start a long-running process (dev server, tunnel, watcher) that keeps running after this call.
        It runs as systemd user unit mcp-bg-<name>. Starting an existing name replaces it.
        Read output with: journalctl --user -u mcp-bg-<name> -n 50 --no-pager"""
        unit = _unit(name)
        subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
        subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True)
        r = subprocess.run(["systemd-run", "--user", f"--unit={unit}", "--collect",
                            f"--setenv=PATH={os.environ.get('PATH', '')}",
                            *full_sandbox_argv(command, resolve(cwd))], capture_output=True, text=True)
        if r.returncode:
            raise ValueError(r.stderr.strip() or "systemd-run failed")
        time.sleep(3)
        log = subprocess.run(["journalctl", "--user", "-u", unit, "-n", "30", "--no-pager", "-o", "cat"],
                             capture_output=True, text=True).stdout
        state = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True).stdout.strip()
        return f"{unit}: {state}\n--- first output ---\n{log[-MAX_OUTPUT:]}"

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
    @safe
    def stop_background(name: str) -> str:
        """Stop a process started with start_background."""
        unit = _unit(name)
        r = subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, text=True)
        return f"Stopped {unit}" if r.returncode == 0 else r.stderr.strip()


if __name__ == "__main__":
    import uvicorn

    host = PUBLIC_URL.split("://", 1)[1].split("/", 1)[0]
    # Gemini caches MCP session IDs. When one has expired it gets a 404, reconnects without its
    # token, gets a 401 and treats the app as unavailable for that turn. Keep sessions alive for
    # days so that only happens after a server restart. (It needs sessions: stateless mode breaks it.)
    app = mcp.streamable_http_app(
        session_idle_timeout=3 * 24 * 3600,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[host, "127.0.0.1:*", "localhost:*"],
            allowed_origins=[PUBLIC_URL, "https://gemini.google.com", "http://127.0.0.1:*", "http://localhost:*"],
        ),
    )
    inner = app

    async def logged(scope, receive, send):
        # Log what a rejected /mcp request carried, to diagnose clients that drop or reuse tokens.
        if scope["type"] != "http" or scope["path"] != "/mcp":
            return await inner(scope, receive, send)
        h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}

        async def send_logged(msg):
            if msg["type"] == "http.response.start" and msg["status"] in (401, 403, 404):
                auth = h.get("authorization", "")
                tok = auth.split(" ", 1)[-1] if auth else ""
                known = tok in provider.access
                print(f"[auth] {scope['method']} /mcp -> {msg['status']}: authorization="
                      f"{'none' if not auth else tok[:6] + '...'} known={known} "
                      f"session={h.get('mcp-session-id', '-')[:8]} ua={h.get('user-agent', '-')[:40]}", flush=True)
            await send(msg)
        return await inner(scope, receive, send_logged)

    uvicorn.run(logged, host="127.0.0.1", port=PORT, log_level="info", proxy_headers=True)
