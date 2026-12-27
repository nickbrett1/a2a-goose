"""The registered A2A agents, as MCP tools any MCP client can call.

## Why this exists next to `../openwebui/`

The bridge in `../openwebui/` turns each registered agent into an Open WebUI
*model*, which is what you want when the agent **is** the thing you are talking
to. It does nothing for the other direction: a conversation with a *different*
model — an Open WebUI chat on `core`, or a human goose session — that wants to
**hand work** to an agent ("please follow up with the nas agent and finish the
task"). A model cannot discover an agent it has no tool for, so this is that
tool, and MCP is the surface both callers already speak: goose as an extension,
Open WebUI 0.11+ as a Tool Server.

    list_agents()   the roster, read live from the proxy, on every call
    ask_agent()     one A2A `SendMessage`, answered

Those two are the generic escape hatch and keep their exact names and
signatures. On top of them, `tools/list` is answered from the live roster, so
every registered agent also gets its own tool (`nas-goose`, `tiny-goose`, …)
with the agent id bound and only a `message` parameter. A client that lets a
user pick a tool — rather than asking a model to compose `ask_agent(agent=…)` —
then has one entry per agent. The per-agent set is computed per `tools/list`
call, so a newly registered agent appears without restarting this container.

The generic pair exists rather than only a fixed per-agent binding for the same
reason the bridge became a manifold: a hand-maintained roster is invisible when
it is wrong. An agent that comes up is askable immediately; one that is cleared
is not offered.

## One endpoint per agent, for clients that pick servers

MCP clients do not all let a human choose a *tool*: Open WebUI 0.14 lists the
MCP **servers** it is configured with, and everything behind one server is
reachable only by selecting that server. So the same roster is also served
path-based — `POST /mcp/nas-goose` is an MCP app exposing exactly that agent's
tool — and a user can pick an agent directly. `/mcp` stays as it was, with the
generic pair and every per-agent tool, so existing clients are unaffected.

These routes are fixed at startup (`build_app`, fed by
`startup_agent_entries`), unlike the per-agent tools on `/mcp`: an agent
registered later gets a tool at the next `tools/list` but needs a restart for
its own endpoint. A registry that is unreachable at startup costs only the
endpoints; `/mcp` still serves the two generic tools. Each endpoint has its own
session manager, so a client must stay on the path it connected to for the life
of its session.

## What it does not expect the protocol to do

Both measurements this rests on were taken in `spikes/S15.md`:

  * **A 1.0 request is built here.** LiteLLM's `/a2a/{agent_id}` route forwards
    a JSON-RPC method verbatim, so a hand-built `SendMessage`/`ROLE_USER`
    reaches an `a2a-lf` agent. LiteLLM's own model paths (`a2a/<name>`) build
    the body themselves in the 0.3 dialect and the agent answers
    `method not found: message/send`.
  * **A credential is carried here.** The agent's bearer lives in its LiteLLM
    row's `static_headers`, which the route honours. What this process holds is
    a *proxy* virtual key — enough for `GET /v1/agents` and the route, and not
    enough to be an agent's identity.

It is a deliberate copy of the bridge's registry-and-answer handling rather than
an import of it: the bridge has to stay a single file that installs into Open
WebUI through its own UI, and a shared package would break exactly that. The
duplication is two small functions, and `README.md` says so out loud.

## A call has a deadline; the agent does not

`TIMEOUT_SECONDS` is where *this* process gives up, and every caller in front of
it — mcphub, Open WebUI, a goose session — usually gives up sooner. Giving up
does not stop the turn: the agent keeps working with nobody listening, which is
how a caller learns that "the tool call failed" and "the agent failed" are
different claims (`RUNBOOK.md`). So both tools say the number out loud and say
what to do about it, which is the advertising half of the timeout item and not
a change in behaviour.

What is advertised is deliberately about **what to send**, because the deadline
is a property of the task and not of the agent waking up: measured on
mac-studio, a new conversation on a running agent answers in ~2 s, the first
turn after a restart in ~2 s, and three simultaneous turns in ~3 s
(`spikes/S18.md`). There is no warm-up to budget for — there is work, and work
can outlive the call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any, AsyncIterator

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import TextContent
from mcp.types import Tool as MCPTool
from pydantic import Field
from starlette.applications import Starlette
from starlette.routing import Mount

logger = logging.getLogger(__name__)

# Everything deployment-specific is an environment variable, so the compose file
# next to this one is the only place a host is described.
A2A_ROUTE = (os.environ.get("A2A_ROUTE") or "http://litellm:4000/a2a").rstrip("/")
LITELLM_API_KEY = os.environ.get("LITELLM_API_KEY") or ""

# A turn here is an agent loop, not a completion: minutes, not seconds. The
# caller's own timeout is the real ceiling — mcphub and Open WebUI each impose
# one — so this is deliberately the more patient of the two. Where it lands
# *and what to do about it* is in the module docstring; what matters here is
# that the number is read once and then advertised verbatim, so the tool
# description cannot drift from the behaviour.
TIMEOUT_SECONDS = float(os.environ.get("TIMEOUT_SECONDS") or 900)
REGISTRY_TIMEOUT_SECONDS = float(os.environ.get("REGISTRY_TIMEOUT_SECONDS") or 15)
# How often the roster is re-read in the background. An agent that restarts is
# re-registered by LiteLLM under a new agent_id; the per-agent endpoints are
# bound once at startup and the per-agent tool cache is only refreshed on
# tools/list, so without this a restarted agent would keep answering 404 to the
# old id until the next listing (or the 404 retry below). Short enough that a
# restart is invisible within a minute.
REGISTRY_REFRESH_SECONDS = float(os.environ.get("REGISTRY_REFRESH_SECONDS") or 60)
# The deadline is asked of the agent itself, and an agent that is down must not
# hold up a listing. Five seconds is a card fetch on a tailnet, not a turn.
CARD_TIMEOUT_SECONDS = float(os.environ.get("CARD_TIMEOUT_SECONDS") or 5)

# The paragraph both callers read. It is a module constant rather than a
# docstring because it carries `TIMEOUT_SECONDS` and a docstring cannot be
# formatted at import without a decorator that exists only to do that.
DEADLINE = (
    f"One call waits up to {TIMEOUT_SECONDS:g} s for an answer, and the client's "
    "own tool-call timeout is often lower still. Agent-to-agent calls are meant "
    "for relatively short-lived work: a turn is a whole agent loop, so send a "
    "task that finishes inside that window. If the work will outlive the call, "
    "say so in the message and ask the agent to write its result down as it goes "
    "— a memo, a file — because a call that gives up does not stop the turn, and "
    "the result is only lost if nobody wrote it down. Reuse the same context_id "
    "on a later call to collect it in the same conversation."
)

MCP_HOST = os.environ.get("MCP_HOST") or "0.0.0.0"
MCP_PORT = int(os.environ.get("MCP_PORT") or 8090)

# LiteLLM's route answers this for a good turn; anything else is reported to the
# caller rather than being mistaken for an empty answer.
COMPLETED = "TASK_STATE_COMPLETED"

# The two generic tools are the documented escape hatch, and they are also the
# names a per-agent tool must never take. They are listed here rather than
# derived from the tool manager because the name resolution below runs outside
# a request (in tests, and when a per-agent call arrives before any tools/list),
# where the manager is not the authority on what a caller may already know.
GENERIC_TOOL_NAMES = frozenset({"list_agents", "ask_agent"})
# MCP clients are not required to accept a longer tool name, and the protocol's
# own guidance is 64 characters.
TOOL_NAME_MAX = 64


class AgentToolsMCP(FastMCP):
    """FastMCP, plus one tool per agent in the live registry.

    The per-agent set is computed inside `list_tools`, which the low-level
    server calls on **every** `tools/list` request (`_setup_handlers` binds the
    handler to this method). That is the zero-restart property: registering a
    new agent in LiteLLM makes its tool appear the next time a client lists
    tools, with no container recreate. `call_tool` resolves the same names the
    same way, so a tool the client saw a moment ago is callable even though it
    was never registered with the tool manager.

    Neither hook fetches the registry at import time, so an unreachable proxy
    costs the per-agent tools and nothing else: `list_agents` and `ask_agent`
    are registered with `@mcp.tool()` and are served regardless. The failure is
    logged once (per outage) rather than on every poll.

    If a future SDK stops routing `tools/list` through `list_tools`, the place
    to change is `AgentToolsMCP.list_tools` / `AgentToolsMCP.call_tool`; the
    alternative — registering tools at startup — would require a restart after
    every roster change.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Names computed by the last `list_tools`, so a call for a tool the
        # client just saw does not re-read the registry first. Purely a cache:
        # a miss refreshes it, and nothing here is authoritative.
        self._agent_tools: dict[str, dict[str, str]] = {}
        self._registry_failure_logged = False

    async def _refresh_agent_tools(self) -> dict[str, dict[str, str]]:
        try:
            agents = await registry()
        except Exception as exc:  # noqa: BLE001 - degradation is the point
            if not self._registry_failure_logged:
                logger.warning(
                    "agent registry unreachable (%s); offering only list_agents/ask_agent",
                    exc,
                )
                self._registry_failure_logged = True
            self._agent_tools = {}
            return self._agent_tools

        if self._registry_failure_logged:
            logger.info("agent registry reachable again; per-agent tools restored")
            self._registry_failure_logged = False
        self._agent_tools = {entry["name"]: entry for entry in per_agent_tools(agents)}
        return self._agent_tools

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        entries = await self._refresh_agent_tools()
        tools.extend(agent_tool(entry) for entry in entries.values())
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Any:
        entry = self._agent_tools.get(name)
        if entry is None and name not in GENERIC_TOOL_NAMES:
            # Either the client called a per-agent tool without listing first,
            # or the agent is new since the last listing. Ask the registry.
            entry = (await self._refresh_agent_tools()).get(name)
        if entry is None:
            # `list_agents`, `ask_agent`, and unknown names all go through
            # FastMCP unchanged — including its unknown-tool error.
            return await super().call_tool(name, arguments)

        return await call_agent(entry, arguments)


mcp = AgentToolsMCP(
    "a2a-agents",
    instructions=(
        "Hand work to the user's own A2A agents. They are separate agent "
        "processes on the user's machines (a NAS, a Mac Studio), reachable "
        "through the LiteLLM proxy, and they can take minutes to answer. Call "
        "list_agents to see who is registered before sending anything. These "
        f"calls are for relatively short-lived work: one waits up to "
        f"{TIMEOUT_SECONDS:g} s before giving up, the turn carries on without "
        "you if it does, and a long task is better asked to write its result "
        "down somewhere you can read it."
    ),
    host=MCP_HOST,
    port=MCP_PORT,
    # No MCP session state: each call is independent, which is what a hub
    # in front of it (mcphub) and a per-request client (Open WebUI) both want,
    # and nothing here is worth resuming across a reconnect.
    stateless_http=True,
    # The SDK's DNS-rebinding guard is a host allowlist, and an allowlist here
    # would have to name every container name and proxy hostname that ever
    # reaches this port — the same maintenance trap as two URLs that must agree.
    # The bind is the boundary instead: this is an internal Docker network, and
    # a Tailnet behind it.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


class UnknownAgent(Exception):
    """No agent matched, or more than one did. The message carries the roster."""


class AgentGone(Exception):
    """The proxy answered 404 "Agent not found" for the id we just sent.

    An agent that restarts re-registers under a new agent_id, so a binding
    cached in this process (a per-agent tool, or an endpoint built at startup)
    points at a row LiteLLM has replaced. The caller can refresh the registry,
    resolve the same name to the current id, and retry exactly once.
    """

    def __init__(self, agent_id: str, detail: str = "") -> None:
        super().__init__(detail or f"agent {agent_id} not found")
        self.agent_id = agent_id


def is_agent_not_found(status: int, body: str) -> bool:
    """Whether a proxy response is LiteLLM's "Agent '<id>' not found" 404.

    Measured body: `{"jsonrpc":"2.0","id":"1","error":{"code":-32000,
    "message":"Agent '<id>' not found"}}`. A bare 404 from some other route
    (a wrong path, a stopping proxy) is not this, and must not be mistaken for
    a stale id and retried.
    """
    if status != 404:
        return False
    text = (body or "").lower()
    return "agent" in text and "not found" in text


def flatten_docstring(fn):
    """Keep the source's indentation out of the model's prompt.

    FastMCP hands a tool's `__doc__` to the client verbatim, so a docstring
    written inside a function arrives with four spaces on every continuation
    line. Paragraphs are kept; the indent is not. Decorate *below* `@mcp.tool()`
    so the registration reads the flattened text.
    """
    paragraphs = (fn.__doc__ or "").split("\n\n")
    fn.__doc__ = "\n\n".join(" ".join(p.split()) for p in paragraphs if p.strip())
    return fn


# --------------------------------------------------------------------------- #
# The proxy's two endpoints
# --------------------------------------------------------------------------- #


def registry_url(route: str) -> str:
    """`…/a2a` → `…/v1/agents`: the registry is the route's sibling.

    Derived rather than configured, so that one address describes the proxy.
    Two variables that must agree is the loopback-bind shape again: one edited,
    one not, and the failure is a DNS error at call time.
    """
    base = (route or "").rstrip("/")
    for suffix in ("/a2a", "/a2a/"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return f"{base.rstrip('/')}/v1/agents"


def headers() -> dict[str, str]:
    """A virtual key on every call; the agent's own bearer is never held here."""
    result = {"Content-Type": "application/json"}
    if LITELLM_API_KEY:
        result["Authorization"] = f"Bearer {LITELLM_API_KEY}"
    return result


async def registry() -> list[dict[str, Any]]:
    """The live roster. Read per call: this is the discovery half of the tool."""
    async with httpx.AsyncClient(timeout=REGISTRY_TIMEOUT_SECONDS) as client:
        response = await client.get(registry_url(A2A_ROUTE), headers=headers())
    response.raise_for_status()

    payload = response.json()
    # `{"agents": [...]}` and a bare list have both been seen; read the roster
    # either way rather than guessing.
    agents = payload.get("agents", payload) if isinstance(payload, dict) else payload
    return [a for a in agents if isinstance(a, dict)]


async def send(agent_id: str, message: str, context_id: str | None = None) -> str:
    """One `SendMessage`, one answer.

    `contextId` is the agent's own session key: pass the same one again and the
    turn lands in the conversation it belongs to, because the agent retains a
    session per context and does not need the history re-sent (`spikes/S15.md`
    §7). Without one, this is a fresh conversation — which is the honest
    default for a tool call, where nothing identifies the caller's chat.
    """
    request = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "parts": [{"text": message}],
                "contextId": context_id or str(uuid.uuid4()),
            }
        },
    }

    url = f"{A2A_ROUTE}/{agent_id}"
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
        response = await client.post(url, json=request, headers=headers())

    # A 404 with "Agent ... not found" means the id is stale (the agent
    # restarted and re-registered under a new one). It is raised as its own
    # exception so callers can refresh, re-resolve and retry once.
    if is_agent_not_found(response.status_code, response.text):
        raise AgentGone(agent_id, response.text[:400])

    # LiteLLM relays the agent's own errors through this route, so a non-2xx is
    # usually the agent (an unauthenticated route, a bad method) rather than the
    # proxy. The body says which, and it is worth keeping.
    if response.status_code >= 400:
        raise RuntimeError(f"{response.status_code} from {url}: {response.text[:400]}")

    return answer(response.json())


async def resolve_again(wanted: str) -> dict[str, Any]:
    """Re-read the live roster and resolve `wanted` against it."""
    return resolve(await registry(), wanted)


def answer(payload: dict[str, Any]) -> str:
    """The turn's text, or the reason there isn't any.

    Two shapes arrive: a JSON-RPC result (`{"result": {"task": …}}`) and
    whatever LiteLLM wrapped it in on the way out. Both are walked rather than
    assumed. The measured response also carries a *second*, empty `answer`
    artifact (see `spikes/S15.md` §7), so the text is collected and filtered
    rather than read at a fixed index.
    """
    if payload.get("error"):
        error = payload["error"]
        message = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError(f"A2A error: {message}")

    result = payload.get("result", payload)
    task = result.get("task", result) if isinstance(result, dict) else {}
    status = task.get("status") or {}
    state = status.get("state")

    texts = [
        part["text"]
        for artifact in task.get("artifacts") or []
        for part in artifact.get("parts") or []
        if part.get("text")
    ]
    if not texts:
        # A turn that answered in a status message rather than an artifact.
        texts = [
            part["text"]
            for part in (status.get("message") or {}).get("parts") or []
            if part.get("text")
        ]

    if state and state != COMPLETED and not texts:
        # Naming the state is the point: `TASK_STATE_INPUT_REQUIRED` is a
        # different problem from `TASK_STATE_FAILED`.
        reason = status.get("error") or status.get("message") or state
        raise RuntimeError(f"the turn ended {state}: {reason}")

    return "\n".join(texts) if texts else ""


# --------------------------------------------------------------------------- #
# Naming: what people say vs what the registry spells
# --------------------------------------------------------------------------- #


def canonical(name: str) -> str:
    """`the nas agent` → `nas`.

    The request that motivated this tool is "please follow up with the nas
    agent", so the tool has to survive a model that passes the phrase rather
    than the registry's `nas-goose`. Articles and the word "agent" are how
    people say it and are never how an agent is named.
    """
    text = (name or "").strip().strip("\"'").lower()
    for article in ("the ", "a ", "an "):
        if text.startswith(article):
            text = text[len(article) :]
            break
    for suffix in (" agents", " agent", " host", " machine", " server"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text.strip()


def name_of(agent: dict[str, Any]) -> str:
    return str(agent.get("agent_name") or agent.get("agent_id") or "").strip()


def turn_ceiling(card: dict[str, Any]) -> float | None:
    """The agent's *own* turn ceiling, if its card advertises one.

    This process's deadline and the agent's are different numbers, and a caller
    that can only see one of them is guessing. An a2a-goose agent publishes its
    `promptSecs` as a `capabilities.extensions` entry (`docs/turn-deadline.md`)
    and LiteLLM carries the card into the row, so reading it back is what makes
    the roster useful for budgeting. An agent that advertises nothing — or a row
    whose card was rewritten — reads as `None` rather than as a guess.

    Read the row's copy first and stop there when it has one. LiteLLM stores a
    *normalised* card and drops `capabilities.extensions` (measured 2026-09-17:
    a registered a2a-goose row comes back with `capabilities` = `{"streaming":
    true}` while the agent's own card carries the extension), so today the row
    never has one — `own_turn_ceiling` is what actually finds it.
    """
    capabilities = card.get("capabilities") or {}
    if not isinstance(capabilities, dict):
        return None
    for extension in capabilities.get("extensions") or []:
        if not isinstance(extension, dict):
            continue
        params = extension.get("params") or {}
        seconds = params.get("promptSecs")
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
            return float(seconds)
    return None


async def own_turn_ceiling(card: dict[str, Any]) -> float | None:
    """The ceiling an agent advertises, read from the agent when the row has none.

    The proxy's copy cannot be trusted to carry it — see `turn_ceiling` — so the
    fallback is the agent's own card endpoint, which is the same card the proxy
    was handed and is served by the process that will actually run the turn.
    Fail-open in every direction: no url, a refused connection, a timeout, a
    body that is not JSON, or a card with no extension all read as "advertises
    nothing", which is what a caller assumed before any of this existed. One
    agent being down must not cost the roster its other entries.
    """
    documented = turn_ceiling(card)
    if documented is not None:
        return documented
    url = str(card.get("url") or "").strip()
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=CARD_TIMEOUT_SECONDS) as client:
            response = await client.get(f"{url.rstrip('/')}/.well-known/agent-card.json")
        response.raise_for_status()
        published = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return None
    return turn_ceiling(published if isinstance(published, dict) else {})


def roster(agents: list[dict[str, Any]]) -> str:
    """Who there is, for an error the model can act on.

    A tool that only says "not found" makes the model guess again; naming the
    candidates lets it correct itself in one step.
    """
    names = [name_of(agent) for agent in agents if name_of(agent)]
    return ", ".join(repr(name) for name in names) if names else "(no agents registered)"


def resolve(agents: list[dict[str, Any]], wanted: str) -> dict[str, Any]:
    """The agent the caller meant, or an error that lists who there is.

    Exact first, then a unique substring either way round, because the model
    that says `nas` means the only agent whose name contains it. Ambiguity is an
    error rather than a coin toss.
    """
    needle = canonical(wanted)
    if not needle:
        raise UnknownAgent(
            f"no agent was named. Registered agents: {roster(agents)}. "
            "Pass one of these names."
        )

    for agent in agents:
        if needle in (name_of(agent).lower(), str(agent.get("agent_id") or "").lower()):
            return agent

    hits = [
        agent
        for agent in agents
        if needle in name_of(agent).lower() or name_of(agent).lower() in needle
    ]
    if len(hits) == 1:
        return hits[0]

    if hits:
        raise UnknownAgent(
            f"{wanted!r} matches more than one agent: "
            f"{roster(hits)}. Use one of these names exactly."
        )
    raise UnknownAgent(
        f"no agent matches {wanted!r}. Registered agents: {roster(agents)}."
    )


def timeout_reply(name: str) -> str:
    """What a caller learns when *this* process gave up on a turn.

    A deadline is not a failure of the agent. Saying so — and saying what it
    would take to keep the result — is the difference between a model that
    retries the same doomed call and one that changes the ask.
    """
    return (
        f"Gave up waiting for {name} after {TIMEOUT_SECONDS:g} s. "
        "The turn was not cancelled by this: the agent is most likely still "
        "working, with nobody listening. If the task is a long one, send it "
        "again (same context_id to stay in the same conversation) and ask it "
        "to write its result down where you can read it, then collect that."
    )


# --------------------------------------------------------------------------- #
# One tool per agent: the names, and the tools built from them
# --------------------------------------------------------------------------- #


def _name_characters(text: str) -> str:
    """Lowercase, `[^a-z0-9_-]` → `_`, runs collapsed, ends trimmed."""
    name = "".join(
        character
        if ("a" <= character <= "z") or ("0" <= character <= "9") or character in "_-"
        else "_"
        for character in (text or "").lower()
    )
    while "__" in name:
        name = name.replace("__", "_")
    return name.strip("_-")


def sanitise_tool_name(text: str) -> str:
    """A registry name, as an MCP tool name.

    Lowercase; every character outside `[a-z0-9_-]` becomes `_`; runs of `_`
    collapse; a leading digit is prefixed (`agent_`) because a tool name that
    starts with one is not portable across MCP clients; the result is at most
    `TOOL_NAME_MAX` characters and never empty.

    Deterministic: the same agent name always produces the same tool name, so
    a client that saw `nas-goose` last week still calls `nas-goose` today.
    """
    name = _name_characters(text)
    if name[:1].isdigit():
        name = f"agent_{name}"
    name = name[:TOOL_NAME_MAX].rstrip("_-")
    return name or "agent"


def agent_tool_name(agent: dict[str, Any], *, disambiguate: bool = False) -> str:
    """The tool name for one agent.

    `disambiguate` appends the first eight characters of the agent's id. It is
    used when two agents sanitise to the same name, or when one would take a
    generic tool's name — the id is the stable thing the registry guarantees,
    and a name that silently pointed at the wrong machine would be worse than a
    long one.
    """
    base = sanitise_tool_name(name_of(agent) or str(agent.get("agent_id") or ""))
    if not disambiguate:
        return base

    # The raw slug, not `sanitise_tool_name`: a UUID's leading digit is not a
    # digit-led tool name here, it is an identifier, and `agent_` would waste
    # the eight characters that distinguish two rows.
    ident = _name_characters(str(agent.get("agent_id") or ""))[:8] or "agent"
    stem = base[: TOOL_NAME_MAX - len(ident) - 1].rstrip("_-")
    return f"{stem}_{ident}"[:TOOL_NAME_MAX]


# Collisions are a property of the roster, not of a request, so log each pair
# once rather than on every `tools/list` a client happens to send.
_logged_name_collisions: set[tuple[str, str]] = set()


def per_agent_tools(agents: list[dict[str, Any]]) -> list[dict[str, str]]:
    """`[{name, agent_id, agent_name}]`, one entry per registered agent.

    Collisions are resolved for the *whole group* rather than first-come: two
    agents with the same name both get their id suffix, so the mapping does not
    depend on the order the registry listed them in. A clashing pair is logged
    once.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for agent in agents:
        grouped.setdefault(agent_tool_name(agent), []).append(agent)

    entries: list[dict[str, str]] = []
    used: set[str] = set()
    for base, members in grouped.items():
        collides = len(members) > 1 or base in GENERIC_TOOL_NAMES
        for agent in members:
            name = agent_tool_name(agent, disambiguate=collides)
            if name != base:
                key = (base, name)
                if key not in _logged_name_collisions:
                    _logged_name_collisions.add(key)
                    logger.warning(
                        "agent tool name %r disambiguated from %r (agent_id %s)",
                        name,
                        base,
                        agent.get("agent_id"),
                    )

            # Even an id-suffixed name can theoretically repeat (two rows that
            # share a name and an id prefix); make it unique without losing
            # determinism for the normal case.
            candidate, bump = name, 2
            while candidate in used:
                suffix = f"_{bump}"
                candidate = name[: TOOL_NAME_MAX - len(suffix)].rstrip("_-") + suffix
                bump += 1
            used.add(candidate)

            entries.append(
                {
                    "name": candidate,
                    "agent_id": str(agent.get("agent_id") or ""),
                    "agent_name": name_of(agent) or str(agent.get("agent_id") or ""),
                }
            )
    return entries


def agent_tool(entry: dict[str, str]) -> MCPTool:
    """The MCP tool for one agent: one parameter, the agent already bound."""
    name, agent_name = entry["name"], entry["agent_name"]
    return MCPTool(
        name=name,
        description=(
            f"Send one message to the A2A agent {agent_name!r} and return its "
            "answer. The agent is already bound to this tool — call it with "
            "just the message.\n\n"
            "The agent is a separate process with its own conversation: it "
            "cannot see this chat, so give it everything it needs and send "
            "work it can carry out on its own.\n\n"
            f"{DEADLINE}\n\n"
            "Its answer is returned verbatim — quote or summarise it rather "
            "than inventing what it would say. To continue the agent's "
            "conversation with a context_id, use ask_agent instead."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": (
                        f"What to ask or tell {agent_name!r}, phrased so it "
                        "stands on its own: it is a separate agent with its "
                        "own conversation, and it cannot see this chat."
                    ),
                }
            },
            "required": ["message"],
        },
    )


async def call_agent(
    entry: dict[str, str], arguments: dict[str, Any]
) -> list[TextContent]:
    """One per-agent tool call: the agent id is already bound.

    Shared by the per-agent tools on `/mcp` and by each per-agent endpoint, so
    both surfaces delegate to the same `send()` path and produce the same reply
    — including the timeout text, which is a fact about the call rather than
    about the transport it arrived on.
    """
    message = str((arguments or {}).get("message") or "")
    try:
        try:
            text = await send(entry["agent_id"], message)
        except AgentGone:
            # The bound id is stale: the agent restarted and LiteLLM gave it a
            # new id. Re-read the roster, resolve the same name, and retry
            # once. Updating the entry in place is what makes the next call
            # (and, for an endpoint, the next turn on this route) use the new
            # id without a container restart.
            name = entry.get("agent_name") or entry["name"]
            fresh = await resolve_again(name)
            new_id = str(fresh.get("agent_id") or "")
            if not new_id:
                raise
            logger.info(
                "agent %s changed id %s -> %s; retrying once",
                name,
                entry["agent_id"],
                new_id,
            )
            entry["agent_id"] = new_id
            text = await send(new_id, message)
    except httpx.TimeoutException:
        return [TextContent(type="text", text=timeout_reply(entry["agent_name"]))]
    except AgentGone as exc:
        raise RuntimeError(
            f"the agent {entry['agent_name']!r} is not registered on the proxy: {exc}"
        ) from exc
    except UnknownAgent as exc:
        raise RuntimeError(str(exc)) from exc
    if not text.strip():
        text = f"{entry['agent_name']} finished the turn without an answer."
    return [TextContent(type="text", text=text)]


class AgentEndpointMCP(FastMCP):
    """A one-agent MCP app: exactly one tool, the agent bound by the route.

    The tool is the *same* `agent_tool` the single `/mcp` endpoint offers for
    that agent — same name, description and schema — so a client that has seen
    `nas-goose` through `/mcp` sees the identical tool at `/mcp/nas-goose`.
    `list_tools` does not consult the registry: the route was built from the
    roster at startup, and that binding is the whole point of the endpoint.
    """

    def __init__(self, entry: dict[str, str], **kwargs: Any) -> None:
        super().__init__(f"a2a-agent-{entry['name']}", **kwargs)
        self.entry = entry
        self.agent_tool_def = agent_tool(entry)

    async def list_tools(self) -> list[MCPTool]:
        return [self.agent_tool_def]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name != self.agent_tool_def.name:
            # An unknown name gets FastMCP's own unknown-tool error, exactly as
            # it would on the full server.
            return await super().call_tool(name, arguments)
        return await call_agent(self.entry, arguments)


async def startup_agent_entries() -> list[dict[str, str]]:
    """The roster the per-agent endpoints are built from, read once at startup.

    Unlike `/mcp`, whose per-agent tools are recomputed on every `tools/list`,
    these routes are fixed for the life of the process: an agent registered
    after this runs needs a restart to get its own endpoint. A registry that is
    unreachable at startup is not fatal — `/mcp` still serves the generic pair,
    there are simply no per-agent endpoints — and is logged once here.
    """
    try:
        agents = await registry()
    except Exception as exc:  # noqa: BLE001 - degradation is the point
        logger.warning(
            "agent registry unreachable at startup (%s); "
            "serving /mcp without per-agent endpoints",
            exc,
        )
        return []
    return per_agent_tools(agents)


ENDPOINT_PREFIX = "/mcp"


class EndpointDispatch:
    """Path-based dispatch: `/mcp` plus one exact path per agent.

    A Starlette `Mount` would introduce a trailing-slash redirect for every
    endpoint (`/mcp/nas-goose` without its slash does not match a mount, but
    `/mcp/nas-goose/` does), and a redirect in the middle of an MCP session is
    an avoidable way to lose a POST. This rewrites the path instead, so both
    spellings reach the same sub-app and the sub-app sees its own root.
    """

    def __init__(self, base_app: Any, agent_apps: dict[str, Any]) -> None:
        self.base_app = base_app
        self.agent_apps = agent_apps

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.base_app(scope, receive, send)
            return

        path = scope.get("path") or "/"
        if path.rstrip("/") == ENDPOINT_PREFIX:
            if path != ENDPOINT_PREFIX:
                scope = dict(scope, path=ENDPOINT_PREFIX)
            await self.base_app(scope, receive, send)
            return

        if path.startswith(f"{ENDPOINT_PREFIX}/"):
            key = path.rstrip("/")
            app = self.agent_apps.get(key)
            if app is not None:
                child = dict(scope, path="/", root_path=scope.get("root_path", "") + key)
                await app(child, receive, send)
                return
            await self.not_found(send, path)
            return

        # Not ours: let the base app answer (a 404, or any route a future
        # version adds next to /mcp).
        await self.base_app(scope, receive, send)

    async def not_found(self, send: Any, path: str) -> None:
        body = json.dumps(
            {
                "error": f"no MCP endpoint at {path}",
                "endpoints": [ENDPOINT_PREFIX, *sorted(self.agent_apps)],
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 404,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


async def refresh_entries(
    entries: list[dict[str, str]], base: AgentToolsMCP | None = None
) -> None:
    """Re-read the roster and refresh every bound agent id in place.

    The per-agent endpoints are routes fixed at startup, but each holds the
    same `entry` dict that was passed in, so updating the dict re-binds the
    id without touching the route. Fail-open: a proxy that is down keeps the
    current bindings rather than emptying them.
    """
    try:
        agents = await registry()
    except Exception as exc:  # noqa: BLE001 - keep serving the last good roster
        logger.warning("periodic registry refresh failed (%s); keeping bindings", exc)
        return
    fresh = {entry["name"]: entry for entry in per_agent_tools(agents)}
    for entry in entries:
        updated = fresh.get(entry["name"])
        if updated and updated["agent_id"] != entry["agent_id"]:
            logger.info(
                "agent %s re-registered: id %s -> %s",
                entry["name"],
                entry["agent_id"],
                updated["agent_id"],
            )
            entry.update(updated)
    if base is not None:
        base._agent_tools = {entry["name"]: entry for entry in per_agent_tools(agents)}


def build_app(
    entries: list[dict[str, str]], base_mcp: AgentToolsMCP | None = None
) -> Starlette:
    """The served ASGI app: `/mcp` unchanged, plus `/mcp/<agent>` per entry.

    One `FastMCP.streamable_http_app()` per agent gives each route its own
    session manager, and the top-level lifespan enters all of them (plus the
    base app's) for the life of the process. A client therefore gets a session
    — when it uses one at all — scoped to the path it connected to, and must
    keep using that path for the life of the session. In stateless mode, as
    here, there is no session id to carry and the rule costs nothing.
    """
    base_holder = base_mcp or mcp
    base = base_holder.streamable_http_app()

    agent_apps: dict[str, Any] = {}
    for entry in entries:
        endpoint = AgentEndpointMCP(
            entry,
            instructions=(
                f"This server exposes exactly one tool: {entry['name']!r}, which "
                f"sends a message to the A2A agent {entry['agent_name']!r}. "
                f"One call waits up to {TIMEOUT_SECONDS:g} s for an answer."
            ),
            host=MCP_HOST,
            port=MCP_PORT,
            streamable_http_path="/",
            stateless_http=True,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=False
            ),
        )
        agent_apps[f"{ENDPOINT_PREFIX}/{entry['name']}"] = endpoint.streamable_http_app()

    dispatch = EndpointDispatch(base, agent_apps)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        # Periodic registry refresh: keeps the startup-bound per-agent
        # endpoints and the per-agent tool cache pointing at each agent's
        # current agent_id, so a restarted agent's new id is picked up even if
        # nothing lists tools or hits a 404 first.
        async def periodic_refresh() -> None:
            while True:
                await asyncio.sleep(REGISTRY_REFRESH_SECONDS)
                await refresh_entries(entries, base_holder)

        refresh_task = asyncio.create_task(periodic_refresh())
        try:
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(base.router.lifespan_context(base))
                for endpoint_app in agent_apps.values():
                    await stack.enter_async_context(
                        endpoint_app.router.lifespan_context(endpoint_app)
                    )
                yield
        finally:
            refresh_task.cancel()
            try:
                await refresh_task
            except asyncio.CancelledError:
                pass

    app = Starlette(routes=[Mount("/", app=dispatch)], lifespan=lifespan)
    # Named for tests and for anyone reading a crash trace: which routes a
    # deployment actually got.
    app.agent_apps = agent_apps
    return app



# --------------------------------------------------------------------------- #
# The tools
# --------------------------------------------------------------------------- #


@mcp.tool()
@flatten_docstring
async def list_agents() -> str:
    """List the A2A agents that are registered and reachable right now.

    Call this first: it is the only way to know which agents exist. The roster
    is read live from the proxy on every call, so an agent that has just been
    started appears here immediately and one that has been shut down does not —
    do not assume an agent from earlier in the conversation is still there.
    """
    agents = await registry()
    if not agents:
        return "No agents are registered on the proxy right now."

    lines = [f"{len(agents)} agent(s) registered on the proxy:", ""]
    for agent in agents:
        card = agent.get("agent_card_params") or {}
        lines.append(f"- {name_of(agent)} (id {agent.get('agent_id')})")
        if card.get("url"):
            lines.append(f"    url: {card['url']}")
        if card.get("protocolVersion"):
            lines.append(f"    protocol: {card['protocolVersion']}")
        if card.get("description"):
            lines.append(f"    description: {card['description']}")
        ceiling = await own_turn_ceiling(card)
        if ceiling is not None:
            lines.append(
                f"    its own turn ceiling: {ceiling:g} s "
                "(what it allows one turn to take, not what it usually takes)"
            )
        skills = [
            str(skill.get("name") or skill.get("id") or "?")
            for skill in card.get("skills") or []
            if isinstance(skill, dict)
        ]
        if skills:
            lines.append(f"    skills: {', '.join(skills)}")

    lines += [
        "",
        "Hand one of them work with ask_agent(agent=..., message=...). "
        f"{DEADLINE}",
    ]
    return "\n".join(lines)


@mcp.tool(
    description=(
        "Send one message to a registered A2A agent and return its answer.\n\n"
        "The agent is a separate process with its own conversation: it cannot "
        "see this chat, so give it everything it needs and send work it can "
        "carry out on its own.\n\n"
        f"{DEADLINE}\n\n"
        "Its answer is returned verbatim — quote or summarise it rather than "
        "inventing what it would say."
    )
)
async def ask_agent(
    agent: Annotated[
        str,
        Field(
            description=(
                "The agent to send to, by the name `list_agents` reported "
                "(e.g. 'nas-goose'). A distinctive part of the name works too."
            )
        ),
    ],
    message: Annotated[
        str,
        Field(
            description=(
                "What to ask or tell the agent, phrased so it stands on its "
                "own: it is a separate agent with its own conversation, and it "
                "cannot see this chat. Include anything it needs to know."
            )
        ),
    ],
    context_id: Annotated[
        str | None,
        Field(
            description=(
                "Optional. Pass the same value on a later call to continue the "
                "agent's previous conversation; omit it to start a fresh one. "
                "This is also how a result that outlived an earlier call is "
                "collected."
            )
        ),
    ] = None,
) -> str:
    """Send one message to a registered A2A agent and return its answer.

    The description shown to the model is built above (it carries the deadline);
    this docstring is for people reading the source.
    """
    agents = await registry()
    chosen = resolve(agents, agent)  # raises UnknownAgent, which carries the roster

    try:
        try:
            text = await send(str(chosen.get("agent_id")), message, context_id)
        except AgentGone:
            # The roster was read a moment ago; if the agent restarted in
            # between, re-resolve the same name and retry once. The context id
            # is carried so the retry still lands in the same conversation.
            fresh = await resolve_again(agent)
            new_id = str(fresh.get("agent_id") or "")
            if not new_id or new_id == str(chosen.get("agent_id")):
                raise
            logger.info(
                "agent %s changed id %s -> %s; retrying once",
                name_of(fresh),
                chosen.get("agent_id"),
                new_id,
            )
            chosen = fresh
            text = await send(new_id, message, context_id)
    except httpx.TimeoutException:
        return timeout_reply(name_of(chosen))
    except AgentGone as exc:
        raise RuntimeError(
            f"the agent {name_of(chosen)!r} is not registered on the proxy: {exc}"
        ) from exc
    if not text.strip():
        return f"{name_of(chosen)} finished the turn without an answer."
    return text


def serve() -> None:
    """Serve `/mcp` and, once, one endpoint per agent registered at startup."""
    entries = asyncio.run(startup_agent_entries())
    if entries:
        logger.info(
            "per-agent endpoints: %s",
            ", ".join(f"{ENDPOINT_PREFIX}/{entry['name']}" for entry in entries),
        )

    import uvicorn

    uvicorn.run(build_app(entries), host=MCP_HOST, port=MCP_PORT, log_level="info")


if __name__ == "__main__":
    serve()
