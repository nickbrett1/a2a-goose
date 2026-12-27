"""Tests for the a2a-mcp server.

Run them in the image the server actually ships in — the dev box this repo is
worked on has no working Python packaging:

    cd /volumeUSB1/usbshare/docker/a2a-mcp
    sudo docker run --rm -v "$PWD":/w -w /w a2a-mcp:latest \
        python -m unittest -v test_server

They cover three things the design depends on: the proxy's two endpoints are
addressed correctly, a caller's loose name (`the nas agent`) resolves to the
registry's spelling, and a real turn's response — captured from the live agent,
including the second empty artifact that a fixed index would have read — is
parsed into the answer. The last class drives the whole path over HTTP against
a stub proxy, so the request that leaves here is asserted, not assumed.
"""

import asyncio
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from unittest.mock import AsyncMock

import httpx

import server

# Captured from the live chain (LiteLLM → a2a-lf), via spikes/S15.md §7.
# Note the second `answer` artifact: it has no `parts` key at all, and a parser
# that read `artifacts[0]` by position would be relying on luck.
COMPLETED_TURN = {
    "id": 1,
    "jsonrpc": "2.0",
    "result": {
        "task": {
            "id": "01a0b087-7a8e-7751-a195-415eafa8d931",
            "contextId": "bridge-probe-1",
            "status": {
                "state": "TASK_STATE_COMPLETED",
                "timestamp": "2026-09-17T18:01:07.015692080Z",
            },
            "artifacts": [
                {"artifactId": "answer", "name": "answer", "parts": [{"text": "alpha"}]},
                {"artifactId": "answer", "name": "answer"},
            ],
            "history": [
                {
                    "messageId": "m-1",
                    "contextId": "bridge-probe-1",
                    "role": "ROLE_USER",
                    "parts": [{"text": "Reply with the single word: alpha"}],
                }
            ],
        }
    },
}

AGENT = {
    "agent_id": "0a2d93c6-2b0e-471b-9507-a055b5cfe97d",
    "agent_name": "nas-goose",
    "litellm_params": {"api_key": "REDACTED_BY_LITELLM", "is_public": False},
    "agent_card_params": {
        "url": "http://100.82.223.13:10001",
        "name": "nas-goose",
        "description": "goose on the NAS",
        "protocolVersion": "1.0",
        "skills": [{"id": "ask", "name": "ask"}],
        # Measured, 2026-09-17: LiteLLM stores a *normalised* card, and a real
        # row's capabilities come back as {"streaming": true} — the
        # `extensions` entry the agent publishes is dropped. So the row is
        # modelled as it really arrives and the ceiling is asserted against
        # `card_url` below, the agent's own endpoint, which is the only place
        # the number survives.
        "capabilities": {"streaming": True},
    },
}

# What `nas-goose` serves at its own `/.well-known/agent-card.json`: the same
# card, with the part the proxy dropped still on it.
AGENT_CARD = {
    "name": "nas-goose",
    "url": "http://100.82.223.13:10001",
    "capabilities": {
        "streaming": True,
        "extensions": [
            {
                "uri": "https://github.com/nickbrett1/a2a-goose/blob/main/docs/turn-deadline.md",
                "required": False,
                "params": {"promptSecs": 900, "cancelSecs": 10},
            }
        ],
    },
}

MAC = {
    "agent_id": "11111111-2222-3333-4444-555555555555",
    "agent_name": "mac-studio",
    # Nothing is listening here, so a listing that reaches for this agent's card
    # is refused immediately rather than waiting out CARD_TIMEOUT_SECONDS.
    "agent_card_params": {"url": "http://127.0.0.1:1", "skills": []},
}


class Addressing(unittest.TestCase):
    """The route and the registry are siblings; only one is configured."""

    def test_the_registry_is_the_route_s_sibling(self):
        self.assertEqual(
            server.registry_url("http://litellm:4000/a2a"), "http://litellm:4000/v1/agents"
        )

    def test_a_trailing_slash_does_not_move_the_registry(self):
        self.assertEqual(
            server.registry_url("http://litellm:4000/a2a/"), "http://litellm:4000/v1/agents"
        )

    def test_the_configured_route_is_the_one_used(self):
        # `A2A_ROUTE` is read once at import; the tests below repoint it at a
        # stub, so this asserts the default a deployment gets is the container
        # name (what a container on the shared network can resolve).
        self.assertTrue(server.A2A_ROUTE.startswith("http://"), server.A2A_ROUTE)
        self.assertFalse(server.A2A_ROUTE.endswith("/a2a/"))

    def test_a_virtual_key_travels_on_every_call(self):
        original = server.LITELLM_API_KEY
        server.LITELLM_API_KEY = "sk-virtual"
        try:
            self.assertEqual(server.headers()["Authorization"], "Bearer sk-virtual")
        finally:
            server.LITELLM_API_KEY = original

    def test_no_key_means_no_header_rather_than_an_empty_bearer(self):
        original = server.LITELLM_API_KEY
        server.LITELLM_API_KEY = ""
        try:
            self.assertNotIn("Authorization", server.headers())
        finally:
            server.LITELLM_API_KEY = original


class Naming(unittest.TestCase):
    """A caller's phrase, not a registry key."""

    def test_the_request_that_motivated_this_resolves(self):
        # "please follow up with the nas agent" — the model may pass the phrase.
        self.assertEqual(server.canonical("the nas agent"), "nas")
        self.assertEqual(server.resolve([AGENT, MAC], "the nas agent")["agent_name"], "nas-goose")

    def test_case_and_quotes_do_not_matter(self):
        self.assertEqual(server.canonical('"NAS-Goose"'), "nas-goose")
        self.assertEqual(server.resolve([AGENT], "NAS-GOOSE")["agent_id"], AGENT["agent_id"])

    def test_a_distinctive_part_of_the_name_is_enough(self):
        self.assertEqual(server.resolve([AGENT, MAC], "nas")["agent_name"], "nas-goose")

    def test_the_agent_id_resolves_too(self):
        self.assertEqual(server.resolve([AGENT], AGENT["agent_id"])["agent_name"], "nas-goose")

    def test_an_unknown_name_lists_who_there_is(self):
        with self.assertRaises(server.UnknownAgent) as caught:
            server.resolve([AGENT, MAC], "windows-box")
        message = str(caught.exception)
        self.assertIn("nas-goose", message)
        self.assertIn("mac-studio", message)

    def test_an_ambiguous_name_is_an_error_rather_than_a_coin_toss(self):
        # `mac` could be either machine, and picking one of them would be a
        # silent wrong answer — the model gets both names back and chooses.
        mini = {"agent_id": "99999999-0000-0000-0000-000000000000", "agent_name": "mac-mini"}
        with self.assertRaises(server.UnknownAgent) as caught:
            server.resolve([MAC, mini], "mac")
        message = str(caught.exception)
        self.assertIn("more than one", message)
        self.assertIn("mac-studio", message)
        self.assertIn("mac-mini", message)

    def test_a_full_name_is_not_ambiguous_even_when_a_part_of_one_matches(self):
        # `studio` occurs in one name and none of the others: resolve, do not
        # hedge.
        self.assertEqual(server.resolve([AGENT, MAC], "studio")["agent_name"], "mac-studio")

    def test_an_empty_roster_says_so(self):
        with self.assertRaises(server.UnknownAgent) as caught:
            server.resolve([], "nas")
        self.assertIn("no agents registered", str(caught.exception))


class Answering(unittest.TestCase):
    """The response shapes a turn can arrive in."""

    def test_a_completed_turn_yields_its_text(self):
        self.assertEqual(server.answer(COMPLETED_TURN), "alpha")

    def test_the_empty_second_artifact_adds_nothing(self):
        # The measured response carries two `answer` artifacts and the second
        # has no `parts`; joining artifacts must not invent a blank line.
        task = COMPLETED_TURN["result"]["task"]
        self.assertEqual(len(task["artifacts"]), 2)
        self.assertEqual(server.answer(COMPLETED_TURN), "alpha")
        self.assertNotIn("\n", server.answer(COMPLETED_TURN))

    def test_an_error_body_is_raised_rather_than_returned_as_an_answer(self):
        with self.assertRaises(RuntimeError) as caught:
            server.answer({"error": {"message": "Agent 'x' not found"}})
        self.assertIn("Agent 'x' not found", str(caught.exception))

    def test_a_turn_that_did_not_complete_names_its_state(self):
        payload = {
            "result": {
                "task": {
                    "status": {
                        "state": "TASK_STATE_INPUT_REQUIRED",
                        "message": {"parts": [{"text": "which host?"}]},
                    }
                }
            }
        }
        # A status message *is* an answer: asked for input is not a failure.
        self.assertEqual(server.answer(payload), "which host?")

    def test_a_failed_turn_with_no_text_raises(self):
        payload = {"result": {"task": {"status": {"state": "TASK_STATE_FAILED"}}}}
        with self.assertRaises(RuntimeError) as caught:
            server.answer(payload)
        self.assertIn("TASK_STATE_FAILED", str(caught.exception))


class Tools(unittest.TestCase):
    """What a model is actually offered."""

    def setUp(self):
        # `tools/list` now reads the roster, so an empty, local stub keeps this
        # class about the two generic tools rather than about DNS.
        self._registry = mock.patch.object(server, "registry", AsyncMock(return_value=[]))
        self._registry.start()
        self.addCleanup(self._registry.stop)
        self.tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}

    def test_both_tools_are_exposed(self):
        self.assertEqual(set(self.tools), {"list_agents", "ask_agent"})

    def test_ask_agent_asks_for_the_agent_and_the_message_only(self):
        schema = self.tools["ask_agent"].inputSchema
        self.assertEqual(set(schema["required"]), {"agent", "message"})
        self.assertIn("context_id", schema["properties"])
        self.assertNotIn("context_id", schema.get("required") or [])

    def test_the_descriptions_say_when_to_call_them(self):
        self.assertIn("registered", self.tools["list_agents"].description.lower())
        self.assertIn("answer", self.tools["ask_agent"].description.lower())

    def test_the_client_gets_instructions_about_patience(self):
        # A caller that gives up in seconds will never see a turn finish.
        instructions = server.mcp.instructions or ""
        self.assertIn("minutes", instructions)

    def test_the_deadline_is_advertised_where_a_model_will_read_it(self):
        # The timeout is a fact about the call, so it belongs in the tool the
        # caller is about to use and not only in a README. `list_agents` says it
        # in its *answer* — its docstring is about the roster — so that half is
        # asserted below, in ThroughTheWire.
        deadline = f"{server.TIMEOUT_SECONDS:g} s"
        self.assertIn(deadline, self.tools["ask_agent"].description)
        self.assertIn("short-lived", self.tools["ask_agent"].description)
        self.assertIn(deadline, server.mcp.instructions or "")

    def test_a_docstring_arrives_without_its_python_indentation(self):
        # FastMCP passes the docstring through verbatim, so without flattening
        # the model reads four spaces on every continuation line.
        description = self.tools["list_agents"].description
        self.assertNotIn("\n    ", description)
        self.assertIn("\n\n", description)


def agent(name, agent_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"):
    return {"agent_id": agent_id, "agent_name": name, "agent_card_params": {}}


class PerAgentTools(unittest.TestCase):
    """One tool per agent in the roster, computed from the live registry.

    The registry and the A2A call are both mocked: these tests are about the
    names a client is offered and the agent id a call is bound to, not about
    the network.
    """

    def setUp(self):
        # Each test starts from a cold cache, as a fresh process would.
        server.mcp._agent_tools = {}
        server.mcp._registry_failure_logged = False

    def use_roster(self, agents):
        patcher = mock.patch.object(
            server, "registry", AsyncMock(return_value=agents)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tools(self):
        return {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}

    def test_one_tool_per_registry_agent_alongside_the_generic_pair(self):
        self.use_roster([AGENT, MAC, agent("tiny-goose")])
        tools = self.tools()

        self.assertEqual(
            set(tools) - server.GENERIC_TOOL_NAMES,
            {"nas-goose", "mac-studio", "tiny-goose"},
        )
        # The generic tools are still there, under their exact names.
        self.assertIn("list_agents", tools)
        self.assertIn("ask_agent", tools)

    def test_the_nas_and_tiny_names_are_what_the_deployment_expects(self):
        # The two agents the ryzen deployment runs, by name, with no surprises.
        self.assertEqual(server.sanitise_tool_name("nas-goose"), "nas-goose")
        self.assertEqual(server.sanitise_tool_name("tiny-goose"), "tiny-goose")

    def test_names_are_sanitised_for_hyphens_dots_and_spaces(self):
        self.assertEqual(server.sanitise_tool_name("tiny.goose"), "tiny_goose")
        self.assertEqual(server.sanitise_tool_name("mac studio"), "mac_studio")
        self.assertEqual(server.sanitise_tool_name("NAS  Goose!"), "nas_goose")
        self.assertEqual(server.sanitise_tool_name("..."), "agent")

    def test_a_leading_digit_is_prefixed_and_long_names_are_truncated(self):
        self.assertEqual(server.sanitise_tool_name("2fast"), "agent_2fast")
        long_name = "x" * 100
        self.assertEqual(len(server.sanitise_tool_name(long_name)), 64)
        self.assertEqual(server.sanitise_tool_name(long_name), "x" * 64)

    def test_a_tool_never_collides_with_the_generic_pair(self):
        self.use_roster(
            [
                agent("list_agents", "11111111-0000-0000-0000-000000000000"),
                agent("ask_agent", "22222222-0000-0000-0000-000000000000"),
            ]
        )
        tools = self.tools()

        self.assertIn("list_agents", tools)
        self.assertIn("ask_agent", tools)
        self.assertEqual(tools["ask_agent"].inputSchema["required"], ["agent", "message"])
        # Both agents get the id suffix rather than one of them stealing the
        # generic tool's name.
        self.assertEqual(set(tools), {"list_agents", "ask_agent", "list_agents_11111111", "ask_agent_22222222"})

    def test_two_agents_with_the_same_name_are_both_disambiguated(self):
        self.use_roster(
            [
                agent("goose", "11111111-0000-0000-0000-000000000000"),
                agent("goose", "22222222-0000-0000-0000-000000000000"),
            ]
        )
        names = set(self.tools()) - server.GENERIC_TOOL_NAMES
        # Neither is plain `goose`: the mapping must not depend on which row
        # the registry listed first.
        self.assertEqual(names, {"goose_11111111", "goose_22222222"})

    def test_a_per_agent_tool_sends_to_its_bound_agent_id(self):
        self.use_roster([AGENT, agent("tiny-goose", "ffffffff-0000-0000-0000-000000000000")])
        self.tools()

        sent = []

        async def fake_send(agent_id, message, context_id=None):
            sent.append({"agent_id": agent_id, "message": message, "context_id": context_id})
            return "alpha"

        with mock.patch.object(server, "send", fake_send):
            reply = asyncio.run(server.mcp.call_tool("tiny-goose", {"message": "say alpha"}))

        self.assertEqual(reply[0].text, "alpha")
        self.assertEqual(len(sent), 1)
        # The bound id, not the name the caller typed and not another agent's.
        self.assertEqual(sent[0]["agent_id"], "ffffffff-0000-0000-0000-000000000000")
        self.assertEqual(sent[0]["message"], "say alpha")

    def test_a_per_agent_tool_is_called_without_listing_first(self):
        # A client may skip tools/list (mcphub does not, but the protocol
        # permits it): the call still refreshes the roster and binds the id.
        self.use_roster([AGENT])
        sent = []

        async def fake_send(agent_id, message, context_id=None):
            sent.append(agent_id)
            return "alpha"

        with mock.patch.object(server, "send", fake_send):
            asyncio.run(server.mcp.call_tool("nas-goose", {"message": "hi"}))

        self.assertEqual(sent, [AGENT["agent_id"]])

    def test_the_per_agent_description_names_its_agent_and_message(self):
        self.use_roster([AGENT])
        tool = self.tools()["nas-goose"]
        self.assertIn("nas-goose", tool.description)
        self.assertIn("message", tool.description.lower())
        self.assertEqual(tool.inputSchema["required"], ["message"])
        self.assertEqual(set(tool.inputSchema["properties"]), {"message"})

    def test_the_generic_tools_still_delegate_through_the_same_path(self):
        # The generic pair is not shadowed: ask_agent still resolves by name.
        self.use_roster([AGENT])
        self.tools()
        sent = []

        async def fake_send(agent_id, message, context_id=None):
            sent.append(agent_id)
            return "alpha"

        with mock.patch.object(server, "send", fake_send):
            reply = asyncio.run(
                server.mcp.call_tool("ask_agent", {"agent": "nas", "message": "hi"})
            )

        # FastMCP's own tools return `(content, structured)`; the per-agent
        # override returns content directly. Both are what the low-level
        # handler accepts, and both carry the answer as the first text block.
        content = reply[0] if isinstance(reply, tuple) else reply
        self.assertEqual(content[0].text, "alpha")
        self.assertEqual(sent, [AGENT["agent_id"]])


class RegistryFailure(unittest.TestCase):
    """An unreachable proxy costs the per-agent tools and nothing else."""

    def setUp(self):
        server.mcp._agent_tools = {}
        server.mcp._registry_failure_logged = False

    def test_the_server_still_serves_the_two_generic_tools(self):
        with mock.patch.object(
            server, "registry", AsyncMock(side_effect=RuntimeError("no route"))
        ):
            tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}

        self.assertEqual(set(tools), {"list_agents", "ask_agent"})

    def test_the_failure_is_logged_once_not_on_every_listing(self):
        with mock.patch.object(
            server, "registry", AsyncMock(side_effect=RuntimeError("no route"))
        ), self.assertLogs(server.logger, level="WARNING") as logs:
            asyncio.run(server.mcp.list_tools())
            asyncio.run(server.mcp.list_tools())
            asyncio.run(server.mcp.list_tools())

        warnings = [line for line in logs.output if "unreachable" in line]
        self.assertEqual(len(warnings), 1, logs.output)

    def test_recovery_restores_the_per_agent_tools(self):
        with mock.patch.object(
            server, "registry", AsyncMock(side_effect=RuntimeError("no route"))
        ):
            asyncio.run(server.mcp.list_tools())

        with mock.patch.object(server, "registry", AsyncMock(return_value=[AGENT])):
            tools = {tool.name for tool in asyncio.run(server.mcp.list_tools())}

        self.assertIn("nas-goose", tools)


class ProxyStub(BaseHTTPRequestHandler):
    """A stand-in for LiteLLM: the two endpoints this server uses, nothing else.

    It also stands in for an *agent* — `card` is what `/.well-known/agent-card.json`
    answers with — because the deadline is fetched from the agent itself, and a
    stub that cannot be reached is how the fail-open path is tested.
    """

    agents: list = []
    received: list = []
    # What an agent's own card endpoint serves. `None` means "nothing answers".
    card: dict | None = None
    # Seconds to sit on a POST before answering, so a test can make the
    # server's own deadline the thing that fires.
    delay: float = 0.0
    # Agent ids LiteLLM has replaced; a POST to one gets its measured 404.
    gone_ids: set = set()

    def log_message(self, *args):  # keep the test output readable
        pass

    def do_GET(self):
        if self.path == "/.well-known/agent-card.json":
            if ProxyStub.card is None:
                self.send_error(404)
                return
            self._json(ProxyStub.card)
            return
        if self.path != "/v1/agents":
            self.send_error(404)
            return
        self._json(self.agents)

    def _json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        ProxyStub.received.append(
            {"path": self.path, "request": request, "headers": dict(self.headers)}
        )
        if ProxyStub.delay:
            time.sleep(ProxyStub.delay)
        gone = self.path.rsplit("/", 1)[-1]
        if gone in ProxyStub.gone_ids:
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request.get("id"),
                    "error": {
                        "code": -32000,
                        "message": f"Agent '{gone}' not found",
                    },
                }
            ).encode()
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = json.dumps(COMPLETED_TURN).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ThroughTheWire(unittest.TestCase):
    """The whole path: registry → resolve → SendMessage → answer."""

    @classmethod
    def setUpClass(cls):
        ProxyStub.agents = [AGENT, MAC]
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), ProxyStub)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

        # The agent the row names is this stub, so "ask the agent for its own
        # card" is a request the test can actually make — and the row's copy is
        # the stripped one LiteLLM really stores.
        cls.address = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        AGENT["agent_card_params"]["url"] = cls.address
        ProxyStub.card = AGENT_CARD

        cls.original_route = server.A2A_ROUTE
        cls.original_key = server.LITELLM_API_KEY
        server.A2A_ROUTE = f"{cls.address}/a2a"
        server.LITELLM_API_KEY = "sk-virtual"

    @classmethod
    def tearDownClass(cls):
        server.A2A_ROUTE = cls.original_route
        server.LITELLM_API_KEY = cls.original_key
        ProxyStub.card = None
        cls.httpd.shutdown()

    def setUp(self):
        ProxyStub.received.clear()
        ProxyStub.delay = 0.0
        ProxyStub.card = AGENT_CARD
        ProxyStub.gone_ids = set()

    def test_listing_reports_the_roster_it_read(self):
        listing = asyncio.run(server.list_agents())
        self.assertIn("nas-goose", listing)
        self.assertIn("mac-studio", listing)
        self.assertIn("2 agent(s)", listing)
        # The model reads this answer, so the deadline travels with it.
        self.assertIn(f"{server.TIMEOUT_SECONDS:g} s", listing)
        self.assertIn("short-lived", listing)

    def test_listing_reports_the_agent_s_own_turn_ceiling(self):
        # The card's number and this process's are different, and a caller that
        # can only see one of them is guessing. The row cannot supply it, so the
        # listing has to ask the agent.
        listing = asyncio.run(server.list_agents())
        self.assertIn("turn ceiling: 900 s", listing)
        self.assertIsNone(server.turn_ceiling(AGENT["agent_card_params"]))

    def test_an_agent_that_does_not_answer_has_no_ceiling(self):
        # Nothing answers either agent's card endpoint here. A listing must
        # still list them, and must not invent a number for them.
        ProxyStub.card = None
        listing = asyncio.run(server.list_agents())
        self.assertIn("mac-studio", listing)
        self.assertIn("nas-goose", listing)
        self.assertNotIn("turn ceiling:", listing)

    def test_a_card_that_is_not_json_reads_as_advertising_nothing(self):
        self.assertIsNone(asyncio.run(server.own_turn_ceiling({"url": "not a url"})))
        self.assertIsNone(asyncio.run(server.own_turn_ceiling({})))

    def test_an_agent_that_advertises_nothing_reads_as_unknown(self):
        self.assertIsNone(server.turn_ceiling(MAC["agent_card_params"]))
        self.assertIsNone(server.turn_ceiling({}))

    def test_a_junk_extension_is_not_mistaken_for_a_ceiling(self):
        card = {"capabilities": {"extensions": [{"params": {"promptSecs": "soon"}}, "x"]}}
        self.assertIsNone(server.turn_ceiling(card))

    def test_asking_lands_on_the_route_with_a_1_0_send_message(self):
        reply = asyncio.run(server.ask_agent(agent="the nas agent", message="say alpha"))
        self.assertEqual(reply, "alpha")

        sent = ProxyStub.received[-1]
        self.assertEqual(sent["path"], f"/a2a/{AGENT['agent_id']}")
        self.assertEqual(sent["request"]["method"], "SendMessage")
        message = sent["request"]["params"]["message"]
        self.assertEqual(message["role"], "ROLE_USER")
        self.assertEqual(message["parts"], [{"text": "say alpha"}])
        # A fresh session when the caller offers no context: not someone
        # else's conversation.
        self.assertTrue(message["contextId"])
        self.assertEqual(sent["headers"]["Authorization"], "Bearer sk-virtual")

    def test_a_context_id_is_carried_through_for_a_follow_up(self):
        asyncio.run(
            server.ask_agent(agent="nas-goose", message="and now?", context_id="chat-42")
        )
        message = ProxyStub.received[-1]["request"]["params"]["message"]
        self.assertEqual(message["contextId"], "chat-42")

    def test_a_timeout_is_not_reported_as_an_agent_failure(self):
        # The measured failure mode behind this item: a caller gives up
        # (`MCP error -32001`) while the turn is still running. The tool has to
        # say that, and say what to do about it, rather than let a model read it
        # as "the agent failed, try again".
        before = server.TIMEOUT_SECONDS
        server.TIMEOUT_SECONDS = 0.05
        ProxyStub.delay = 1.0
        try:
            reply = asyncio.run(server.ask_agent(agent="nas-goose", message="slow one"))
        finally:
            server.TIMEOUT_SECONDS = before
        self.assertIn("Gave up waiting for nas-goose after 0.05 s", reply)
        self.assertIn("not cancelled", reply)
        self.assertIn("write its result down", reply)

    def test_a_404_agent_not_found_raises_agent_gone(self):
        ProxyStub.gone_ids = {"11111111-0000-0000-0000-000000000000"}
        with self.assertRaises(server.AgentGone):
            asyncio.run(server.send("11111111-0000-0000-0000-000000000000", "hi"))

    def test_ask_agent_follows_a_restarted_agent_to_its_new_id(self):
        old = dict(AGENT, agent_id="old-id")
        new = dict(AGENT, agent_id="new-id")
        ProxyStub.gone_ids = {"old-id"}
        with mock.patch.object(
            server, "registry", AsyncMock(side_effect=[[old], [new]])
        ):
            reply = asyncio.run(server.ask_agent(agent="nas-goose", message="say alpha"))
        self.assertEqual(reply, "alpha")
        paths = [call["path"] for call in ProxyStub.received]
        self.assertEqual(paths, ["/a2a/old-id", "/a2a/new-id"])

    def test_an_unknown_agent_never_reaches_the_proxy(self):
        with self.assertRaises(server.UnknownAgent):
            asyncio.run(server.ask_agent(agent="windows-box", message="hello"))
        self.assertEqual([call for call in ProxyStub.received if call["path"].startswith("/a2a/")], [])


if __name__ == "__main__":
    unittest.main()


class PerAgentEndpoints(unittest.TestCase):
    """One streamable-HTTP MCP endpoint per agent, path-based.

    `/mcp` is unchanged; each agent registered at startup also gets
    `/mcp/<sanitised-name>`, whose app offers exactly that agent's tool. The
    requests below are real JSON-RPC POSTs over the composed ASGI app, so the
    routing, the per-app session manager and the bound agent id are all
    exercised rather than assumed.
    """

    def app(self, entries):
        # A fresh FastMCP per test: each app owns a session manager, and a
        # manager may only be run once. The module-level `mcp` is left to the
        # tests above, which never start a lifespan.
        base = server.AgentToolsMCP(
            "a2a-agents",
            host=server.MCP_HOST,
            port=server.MCP_PORT,
            stateless_http=True,
            transport_security=server.TransportSecuritySettings(
                enable_dns_rebinding_protection=False
            ),
        )
        # The generic pair is registered by the decorators on the module-level
        # `mcp`; this instance serves the same tool objects. Only the session
        # manager differs, and that is the point: it may only be run once.
        base._tool_manager = server.mcp._tool_manager
        return server.build_app(entries, base_mcp=base)

    def with_app(self, entries, roster):
        """Build the app; `run(scenario)` drives it inside its lifespan."""
        registry = mock.patch.object(server, "registry", AsyncMock(return_value=roster))
        registry.start()
        self.addCleanup(registry.stop)

        app = self.app(entries)

        async def run(scenario):
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://a2a-mcp",
                ) as client:
                    return await scenario(client)

        return app, run

    async def rpc(self, client, path, method, params=None, request_id=1):
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        response = await client.post(path, json=payload, headers=headers)
        body = None
        for line in response.text.splitlines():
            if line.startswith("data: "):
                body = json.loads(line[6:])
        return response, body

    def test_one_route_per_registry_agent_and_none_for_generic_names(self):
        roster = [
            AGENT,
            MAC,
            agent("tiny-goose"),
            agent("tiny.goose", "33333333-0000-0000-0000-000000000000"),
            agent("list_agents", "44444444-0000-0000-0000-000000000000"),
            agent("ask_agent", "55555555-0000-0000-0000-000000000000"),
        ]
        entries = server.per_agent_tools(roster)
        app = self.app(entries)

        self.assertEqual(
            set(app.agent_apps),
            {
                "/mcp/nas-goose",
                "/mcp/mac-studio",
                "/mcp/tiny-goose",
                "/mcp/tiny_goose",
                # A generic tool's name is never taken by an agent endpoint,
                # exactly as on /mcp: the group is disambiguated by agent id.
                "/mcp/list_agents_44444444",
                "/mcp/ask_agent_55555555",
            },
        )
        # The deployment's two expected paths, spelled as a client will type
        # them.
        self.assertIn("/mcp/nas-goose", app.agent_apps)
        self.assertIn("/mcp/tiny-goose", app.agent_apps)
        self.assertNotIn("/mcp/list_agents", app.agent_apps)
        self.assertNotIn("/mcp/ask_agent", app.agent_apps)

    def test_an_agent_endpoint_exposes_exactly_one_tool(self):
        roster = [AGENT, agent("tiny-goose", "ffffffff-0000-0000-0000-000000000000")]
        entries = server.per_agent_tools(roster)
        expected = {entry["name"]: entry for entry in entries}["tiny-goose"]
        app, run = self.with_app(entries, roster)

        async def scenario(client):
            response, body = await self.rpc(client, "/mcp/tiny-goose", "tools/list")
            self.assertEqual(response.status_code, 200)
            return body["result"]["tools"]

        tools = asyncio.run(run(scenario))
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "tiny-goose")
        # Same name, description and schema as the per-agent tool on /mcp.
        on_mcp = agent_tool_payload(expected)
        self.assertEqual(tools[0]["name"], on_mcp["name"])
        self.assertEqual(tools[0]["description"], on_mcp["description"])
        self.assertEqual(tools[0]["inputSchema"], on_mcp["inputSchema"])
        self.assertEqual(tools[0]["inputSchema"]["required"], ["message"])

    def test_the_single_endpoint_still_lists_the_full_set(self):
        roster = [AGENT, MAC, agent("tiny-goose")]
        entries = server.per_agent_tools(roster)
        app, run = self.with_app(entries, roster)

        async def scenario(client):
            response, body = await self.rpc(client, "/mcp", "tools/list")
            self.assertEqual(response.status_code, 200)
            return {tool["name"] for tool in body["result"]["tools"]}

        self.assertEqual(
            asyncio.run(run(scenario)),
            {"list_agents", "ask_agent", "nas-goose", "mac-studio", "tiny-goose"},
        )

    def test_an_unknown_agent_path_is_a_clear_404(self):
        entries = server.per_agent_tools([AGENT])
        app, run = self.with_app(entries, [AGENT])

        async def scenario(client):
            responses = [
                await client.post("/mcp/windows-box", json={}),
                await client.post("/mcp/nas-goose/extra", json={}),
            ]
            return responses

        first, nested = asyncio.run(run(scenario))
        self.assertEqual(first.status_code, 404)
        self.assertEqual(nested.status_code, 404)
        body = first.json()
        self.assertIn("/mcp/windows-box", body["error"])
        self.assertIn("/mcp/nas-goose", body["endpoints"])

    def test_a_trailing_slash_reaches_the_same_endpoint(self):
        roster = [AGENT]
        entries = server.per_agent_tools(roster)
        app, run = self.with_app(entries, roster)

        async def scenario(client):
            response, body = await self.rpc(client, "/mcp/nas-goose/", "tools/list")
            return response.status_code, [tool["name"] for tool in body["result"]["tools"]]

        self.assertEqual(asyncio.run(run(scenario)), (200, ["nas-goose"]))

    def test_the_endpoint_s_tool_call_sends_to_its_bound_agent_id(self):
        roster = [AGENT, agent("tiny-goose", "ffffffff-0000-0000-0000-000000000000")]
        entries = server.per_agent_tools(roster)
        app, run = self.with_app(entries, roster)
        sent = []

        async def fake_send(agent_id, message, context_id=None):
            sent.append({"agent_id": agent_id, "message": message})
            return "alpha"

        async def scenario(client):
            response, body = await self.rpc(
                client,
                "/mcp/tiny-goose",
                "tools/call",
                {"name": "tiny-goose", "arguments": {"message": "say alpha"}},
            )
            self.assertEqual(response.status_code, 200)
            return body

        with mock.patch.object(server, "send", fake_send):
            body = asyncio.run(run(scenario))

        self.assertEqual(body["result"]["content"][0]["text"], "alpha")
        self.assertEqual(
            sent,
            [{"agent_id": "ffffffff-0000-0000-0000-000000000000", "message": "say alpha"}],
        )

    def test_an_unknown_tool_on_an_endpoint_is_an_error_not_an_answer(self):
        # The endpoint offers one tool; asking for another must not silently
        # dispatch it to the bound agent.
        roster = [AGENT]
        entries = server.per_agent_tools(roster)
        app, run = self.with_app(entries, roster)
        sent = []

        async def fake_send(agent_id, message, context_id=None):
            sent.append(agent_id)
            return "alpha"

        async def scenario(client):
            response, body = await self.rpc(
                client, "/mcp/nas-goose", "tools/call",
                {"name": "ask_agent", "arguments": {"message": "hi"}},
            )
            return response.status_code, body

        with mock.patch.object(server, "send", fake_send):
            status, body = asyncio.run(run(scenario))

        self.assertEqual(sent, [])
        self.assertEqual(status, 200)  # an in-band tool error, not a transport 500
        self.assertTrue(body["result"]["isError"])
        self.assertIn("Unknown tool", body["result"]["content"][0]["text"])


def agent_tool_payload(entry):
    """The JSON a client sees for the per-agent tool, as `agent_tool` defines it."""
    tool = server.agent_tool(entry)
    return {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.inputSchema,
    }


class StartupWithoutRegistry(unittest.TestCase):
    """An unreachable registry costs the per-agent endpoints and nothing else."""

    def test_no_endpoints_are_built_and_the_generic_pair_still_serves(self):
        with mock.patch.object(
            server, "registry", AsyncMock(side_effect=RuntimeError("no route"))
        ), self.assertLogs(server.logger, level="WARNING") as logs:
            entries = asyncio.run(server.startup_agent_entries())

        self.assertEqual(entries, [])
        self.assertEqual(len([line for line in logs.output if "unreachable" in line]), 1)

        base = server.AgentToolsMCP(
            "a2a-agents",
            host=server.MCP_HOST,
            port=server.MCP_PORT,
            stateless_http=True,
            transport_security=server.TransportSecuritySettings(
                enable_dns_rebinding_protection=False
            ),
        )
        base._tool_manager = server.mcp._tool_manager
        app = server.build_app(entries, base_mcp=base)
        self.assertEqual(app.agent_apps, {})

        async def run():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://a2a-mcp",
                ) as client:
                    response = await client.post(
                        "/mcp",
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                    )
                    body = None
                    for line in response.text.splitlines():
                        if line.startswith("data: "):
                            body = json.loads(line[6:])
                    return response.status_code, {t["name"] for t in body["result"]["tools"]}

        with mock.patch.object(
            server, "registry", AsyncMock(side_effect=RuntimeError("no route"))
        ):
            status, names = asyncio.run(run())

        self.assertEqual(status, 200)
        self.assertEqual(names, {"list_agents", "ask_agent"})


class StaleAgentId(unittest.TestCase):
    """A restarted agent gets a new agent_id; cached bindings must follow it."""

    def test_only_the_measured_404_body_reads_as_agent_gone(self):
        self.assertTrue(
            server.is_agent_not_found(
                404,
                '{"jsonrpc":"2.0","error":{"message":"Agent \'x\' not found"}}',
            )
        )
        self.assertFalse(server.is_agent_not_found(404, "no MCP endpoint"))
        self.assertFalse(server.is_agent_not_found(500, "Agent 'x' not found"))

    def test_a_per_agent_call_refreshes_reresolves_and_retries_once(self):
        entry = {"name": "nas-goose", "agent_id": "old-id", "agent_name": "nas-goose"}
        sent = []

        async def flaky_send(agent_id, message, context_id=None):
            sent.append(agent_id)
            if agent_id == "old-id":
                raise server.AgentGone("old-id")
            return "alpha"

        new = dict(AGENT, agent_id="new-id")
        with mock.patch.object(server, "send", flaky_send), mock.patch.object(
            server, "registry", AsyncMock(return_value=[new])
        ):
            reply = asyncio.run(server.call_agent(entry, {"message": "hi"}))

        self.assertEqual(reply[0].text, "alpha")
        self.assertEqual(sent, ["old-id", "new-id"])
        # The cache is re-bound in place, so the next call does not 404 again.
        self.assertEqual(entry["agent_id"], "new-id")

    def test_a_per_agent_call_retries_only_once(self):
        entry = {"name": "nas-goose", "agent_id": "id-1", "agent_name": "nas-goose"}
        sent = []

        async def always_gone(agent_id, message, context_id=None):
            sent.append(agent_id)
            raise server.AgentGone(agent_id)

        with mock.patch.object(server, "send", always_gone), mock.patch.object(
            server, "registry", AsyncMock(return_value=[dict(AGENT, agent_id="id-2")])
        ):
            with self.assertRaises(RuntimeError):
                asyncio.run(server.call_agent(entry, {"message": "hi"}))

        self.assertEqual(sent, ["id-1", "id-2"])

    def test_periodic_refresh_updates_bound_entries_in_place(self):
        entry = {"name": "nas-goose", "agent_id": "old-id", "agent_name": "nas-goose"}
        new = dict(AGENT, agent_id="new-id")
        with mock.patch.object(server, "registry", AsyncMock(return_value=[new])):
            asyncio.run(server.refresh_entries([entry]))
        self.assertEqual(entry["agent_id"], "new-id")

    def test_periodic_refresh_keeps_bindings_when_the_proxy_is_down(self):
        entry = {"name": "nas-goose", "agent_id": "old-id", "agent_name": "nas-goose"}
        with mock.patch.object(
            server, "registry", AsyncMock(side_effect=RuntimeError("no route"))
        ):
            asyncio.run(server.refresh_entries([entry]))
        self.assertEqual(entry["agent_id"], "old-id")
