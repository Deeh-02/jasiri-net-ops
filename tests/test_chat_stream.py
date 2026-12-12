"""POST /chat/stream (2026-12-12): the assistant's answer sent as it happens.
No database and no network — DeepSeek, its HTTP replies and the lookups are
fakes. Run from the repo root:
  venv/bin/python -m unittest tests.test_chat_stream -v
"""
import json
import unittest
from unittest import mock

from db import assistant_tools, deepseek
from routers import chat

ADMIN = {"id": 1, "role": "admin", "role_id": None, "name": "Owner"}
TECHNICIAN = {"id": 2, "role": "technician", "role_id": None, "name": "Tech"}


def tool_call(name, call_id="call_1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


def fake_stream(*pieces, tool_calls=None):
    """A stream_model stand-in that 'writes' the given pieces."""
    def stream_model(messages, on_text, **kw):
        for p in pieces:
            on_text(p)
        reply = {"role": "assistant", "content": "".join(pieces)}
        if tool_calls:
            reply["tool_calls"] = tool_calls
        return reply
    return mock.Mock(side_effect=stream_model)


class LiveAnswers(unittest.TestCase):
    def setUp(self):
        mock.patch.object(assistant_tools, "run_tool", return_value='{"down": ["ACK"]}').start()
        self.events = []

    def tearDown(self):
        mock.patch.stopall()

    def test_after_a_lookup_an_admin_sees_the_answer_as_it_is_written(self):
        ask = mock.Mock(return_value={"content": "", "tool_calls": [tool_call("get_site_status")]})
        stream = fake_stream("One site ", "is down: ", "ACK.")
        result = chat.run_conversation([{"role": "user", "content": "which sites are down?"}], ADMIN,
                                       ask_model=ask, on_event=self.events.append, stream_model=stream)
        self.assertEqual(ask.call_count, 1)          # the first round is never shown live
        self.assertEqual(stream.call_count, 1)
        self.assertEqual(self.events[0], {"type": "checking", "labels": [assistant_tools.label_for("get_site_status")]})
        self.assertEqual([e["text"] for e in self.events if e["type"] == "delta"], ["One site ", "is down: ", "ACK."])
        self.assertEqual(result["reply"], "One site is down: ACK.")
        self.assertEqual(result["checked"], [assistant_tools.label_for("get_site_status")])

    def test_an_answer_with_no_lookup_is_checked_first_and_sent_whole(self):
        ask = mock.Mock(return_value={"content": "Hello! What can I check for you?"})
        stream = fake_stream("should not be used")
        result = chat.run_conversation([{"role": "user", "content": "hi"}], ADMIN,
                                       ask_model=ask, on_event=self.events.append, stream_model=stream)
        stream.assert_not_called()
        self.assertFalse([e for e in self.events if e["type"] == "delta"])
        self.assertEqual(result["reply"], "Hello! What can I check for you?")

    def test_staff_answers_are_never_shown_before_the_wording_check(self):
        replies = iter([{"content": "", "tool_calls": [tool_call("get_how_to")]},
                        {"content": "Open Sites, then press Add."}])
        ask = mock.Mock(side_effect=lambda *a, **k: next(replies))
        stream = fake_stream("should not be used")
        with mock.patch.object(assistant_tools, "tools_for",
                               return_value=[{"function": {"name": "get_how_to"}}]):
            result = chat.run_conversation([{"role": "user", "content": "how do I add a site?"}], TECHNICIAN,
                                           ask_model=ask, on_event=self.events.append, stream_model=stream)
        stream.assert_not_called()
        self.assertEqual(result["reply"], "Open Sites, then press Add.")

    def test_text_shown_before_the_model_turns_to_more_lookups_is_cleared(self):
        replies = iter([{"content": "", "tool_calls": [tool_call("get_site_status")]}])
        ask = mock.Mock(side_effect=lambda *a, **k: next(replies))
        streams = iter([fake_stream("Let me also check ", tool_calls=[tool_call("get_network_status", "call_2")]),
                        fake_stream("All clear.")])
        stream = mock.Mock(side_effect=lambda *a, **k: next(streams)(*a, **k))
        result = chat.run_conversation([{"role": "user", "content": "anything wrong?"}], ADMIN,
                                       ask_model=ask, on_event=self.events.append, stream_model=stream)
        kinds = [e["type"] for e in self.events]
        self.assertEqual(kinds, ["checking", "delta", "reset", "checking", "delta"])
        self.assertEqual(result["reply"], "All clear.")


class FakeResponse:
    def __init__(self, lines, status_code=200):
        self.lines, self.status_code, self.closed = lines, status_code, False

    def iter_lines(self, decode_unicode=False):
        return iter(self.lines)

    def close(self):
        self.closed = True


def sse(delta):
    return "data: " + json.dumps({"choices": [{"delta": delta}]})


class DeepSeekStream(unittest.TestCase):
    def setUp(self):
        mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test"}).start()

    def tearDown(self):
        mock.patch.stopall()

    def test_text_is_passed_on_piece_by_piece_and_returned_whole(self):
        res = FakeResponse([sse({"role": "assistant"}), sse({"content": "Two "}), "", sse({"content": "sites."}),
                            "data: [DONE]"])
        pieces = []
        with mock.patch.object(deepseek.requests, "post", return_value=res) as post:
            reply = deepseek.chat_stream([{"role": "user", "content": "q"}], pieces.append)
        self.assertTrue(post.call_args.kwargs["stream"])
        self.assertTrue(post.call_args.kwargs["json"]["stream"])
        self.assertEqual(pieces, ["Two ", "sites."])
        self.assertEqual(reply, {"role": "assistant", "content": "Two sites."})
        self.assertTrue(res.closed)

    def test_a_lookup_arriving_in_pieces_is_put_back_together(self):
        res = FakeResponse([
            sse({"tool_calls": [{"index": 0, "id": "call_9", "function": {"name": "get_site_", "arguments": ""}}]}),
            sse({"tool_calls": [{"index": 0, "function": {"name": "status", "arguments": "{\"site\":"}}]}),
            sse({"tool_calls": [{"index": 0, "function": {"arguments": " \"ACK\"}"}}]}),
            "data: [DONE]"])
        with mock.patch.object(deepseek.requests, "post", return_value=res):
            reply = deepseek.chat_stream([{"role": "user", "content": "q"}], lambda p: None)
        self.assertEqual(reply["tool_calls"], [{"id": "call_9", "type": "function",
                                                "function": {"name": "get_site_status", "arguments": "{\"site\": \"ACK\"}"}}])

    def test_refusals_are_the_same_errors_as_chat(self):
        for status, kind in ((429, "rate_limited"), (401, "auth"), (400, "upstream")):
            with mock.patch.object(deepseek.requests, "post", return_value=FakeResponse([], status)), \
                    self.assertRaises(deepseek.DeepSeekError) as caught:
                deepseek.chat_stream([{"role": "user", "content": "q"}], lambda p: None)
            self.assertEqual(caught.exception.kind, kind)

    def test_a_garbled_line_is_a_bad_response(self):
        with mock.patch.object(deepseek.requests, "post", return_value=FakeResponse(["data: {not json"])), \
                self.assertRaises(deepseek.DeepSeekError) as caught:
            deepseek.chat_stream([{"role": "user", "content": "q"}], lambda p: None)
        self.assertEqual(caught.exception.kind, "bad_response")


class StreamRoute(unittest.TestCase):
    def lines(self, run):
        with mock.patch.object(chat, "run_conversation", side_effect=run):
            return [json.loads(line) for line in chat._stream_events([], ADMIN)]

    def test_events_then_the_checked_answer_last(self):
        def run(messages, user, on_event=None, stream_model=None):
            on_event({"type": "checking", "labels": ["site status"]})
            on_event({"type": "delta", "text": "Fine."})
            return {"reply": "Fine.", "checked": ["site status"]}
        self.assertEqual(self.lines(run), [{"type": "checking", "labels": ["site status"]},
                                           {"type": "delta", "text": "Fine."},
                                           {"type": "done", "reply": "Fine.", "checked": ["site status"]}])

    def test_a_deepseek_failure_becomes_an_error_line_with_the_usual_message(self):
        def run(*a, **k):
            raise deepseek.DeepSeekError("timeout")
        with self.assertLogs("routers.chat", level="WARNING"):
            got = self.lines(run)
        self.assertEqual(got, [{"type": "error", "status": 504, "detail": chat.ERRORS["timeout"][1]}])

    def test_a_quiet_spell_sends_pings(self):
        def run(*a, **k):
            import time
            time.sleep(0.25)
            return {"reply": "ok", "checked": []}
        with mock.patch.object(chat, "STREAM_PING_SECONDS", 0.1):
            got = self.lines(run)
        self.assertIn({"type": "ping"}, got)
        self.assertEqual(got[-1], {"type": "done", "reply": "ok", "checked": []})

    def test_the_stream_route_has_the_same_gate_as_chat(self):
        route = next(r for r in chat.router.routes if r.path == "/chat/stream")
        self.assertIn(chat.require_assistant, [d.call for d in route.dependant.dependencies])


if __name__ == "__main__":
    unittest.main()
