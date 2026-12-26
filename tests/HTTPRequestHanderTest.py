"""Tests for HTTPRequestHandler.

The handler is driven with a real ``asyncio.StreamReader`` fed with raw
request bytes and a fake writer that records what was written, so no sockets
are involved.

Tests marked ``@unittest.expectedFailure`` describe behaviour the code is
meant to have but currently doesn't. Remove the decorator once the bug is
fixed: an "unexpected success" tells you the fix works.

Adjust the import below if your package layout differs.
"""
import asyncio
import json
import sys
import unittest
from typing import Dict, Optional
from unittest.mock import AsyncMock, MagicMock, call, patch

from smdb_logger import LEVEL
from websockets import State

from smdb_web_server import (
    HTTPRequestHandler, WellKnown, KnownError, CloseException, RequestException,
    NotFoundException, TEMPLATES, STATIC, get_rules, put_rules, post_rules,
)

# The module that defines HTTPRequestHandler, used to patch names it imported
# (Server, ServerConnection, ServerProtocol).
HANDLER_MODULE = sys.modules[HTTPRequestHandler.__module__]


# --------------------------------------------------------------------------- helpers

class FakeWriter:
    """Records everything written; stands in for asyncio.StreamWriter."""

    def __init__(self) -> None:
        self.written = bytearray()
        self.closed = False
        self.transport = MagicMock(name="transport")

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    def close(self) -> None:
        self.closed = True

    def get_extra_info(self, name, default=None):
        return default


class Response:
    """Splits the raw bytes the handler wrote into status line, headers and body."""

    def __init__(self, raw: bytes) -> None:
        head, _, self.body = raw.partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        self.status_line = lines[0]
        self.headers: Dict[str, str] = {}
        for line in lines[1:]:
            key, _, value = line.partition(": ")
            self.headers[key] = value

    @property
    def status_code(self) -> str:
        """First token after the HTTP version, e.g. '200'. Empty if nothing was sent."""
        parts = self.status_line.split(" ")
        return parts[1] if len(parts) > 1 else ""

    @property
    def content_type(self) -> str:
        # The handler appends a stray ';' to the header, ignore it here.
        return self.headers.get("Content-Type", "").rstrip(";")

    @property
    def text(self) -> str:
        return self.body.decode()


def http(method: str, target: str, headers: Optional[Dict[str, str]] = None, body: bytes = b"") -> bytes:
    lines = [f"{method} {target} HTTP/1.1", "Host: localhost"]
    all_headers = dict(headers or {})
    if body:
        all_headers.setdefault("Content-Length", str(len(body)))
    lines += [f"{key}: {value}" for key, value in all_headers.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def make_exception(cls, message: str = "boom"):
    """Builds one of the library's exceptions whatever its constructor looks like."""
    try:
        return cls(message)
    except TypeError:
        return cls()


class HandlerTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # The rule tables are module-level globals, isolate every test.
        for table in (get_rules, put_rules, post_rules, TEMPLATES, STATIC):
            patcher = patch.dict(table, {}, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.handler: Optional[HTTPRequestHandler] = None
        self.writer: Optional[FakeWriter] = None

    def build_handler(self, raw: bytes = b"", **kwargs) -> HTTPRequestHandler:
        # Created inside the test coroutine so the StreamReader gets the running loop.
        reader = asyncio.StreamReader()
        reader.feed_data(raw)
        reader.feed_eof()
        self.writer = FakeWriter()
        self.handler = HTTPRequestHandler(
            reader=reader,
            writer=self.writer,
            page_title="Test Page",
            cwd=".",
            charset="UTF-8",
            source_address="127.0.0.1",
            source_port=5555,
            **kwargs,
        )
        return self.handler

    async def request(self, raw: bytes, **handler_kwargs) -> Response:
        handler = self.build_handler(raw, **handler_kwargs)
        await handler.handle_request()
        return Response(bytes(self.writer.written))

    def assertStatus(self, response: Response, code) -> None:
        self.assertEqual(response.status_line, f"{self.handler.version} {code}")


# --------------------------------------------------------------------------- GET

class TestGet(HandlerTestCase):
    async def test_registered_rule_returns_200_with_body(self):
        get_rules["/hello"] = (lambda data: "<p>hi</p>", False)
        response = await self.request(http("GET", "/hello"))
        self.assertStatus(response, WellKnown.Ok)
        self.assertEqual(response.text, "<p>hi</p>")
        self.assertEqual(response.content_type, "text/html;charset=UTF-8")

    async def test_callback_receives_parsed_request_data(self):
        captured = []
        get_rules["/hello"] = (lambda data: captured.append(data) or "ok", False)
        await self.request(http("GET", "/hello?name=bob&flag#top", {"X-Test": "1"}))
        data = captured[0]
        self.assertEqual(data.path, "/hello")
        self.assertEqual(data.query, {"name": "bob", "flag": ""})
        self.assertEqual(data.fragment, "top")
        self.assertEqual(data.data, b"")
        self.assertEqual(data.source_address, "127.0.0.1")
        self.assertEqual(data.source_port, 5555)
        self.assertEqual(data.headers["X-Test"], "1")
        self.assertEqual(data.headers["Host"], "localhost")

    async def test_async_callback_is_awaited(self):
        async def callback(data):
            await asyncio.sleep(0)
            return "async result"
        get_rules["/async"] = (callback, False)
        response = await self.request(http("GET", "/async"))
        self.assertStatus(response, WellKnown.Ok)
        self.assertEqual(response.text, "async result")

    async def test_content_length_counts_bytes_not_characters(self):
        get_rules["/utf"] = (lambda data: "héllo", False)
        response = await self.request(http("GET", "/utf"))
        self.assertEqual(response.headers["Content-Length"], str(len("héllo".encode("utf-8"))))
        self.assertEqual(response.body.decode("utf-8"), "héllo")

    async def test_dict_result_is_sent_as_json(self):
        get_rules["/api"] = (lambda data: {"a": 1}, False)
        response = await self.request(http("GET", "/api"))
        self.assertEqual(response.content_type, "application/json;charset=UTF-8")
        self.assertEqual(json.loads(response.body), {"a": 1})

    async def test_response_carries_server_timing(self):
        get_rules["/t"] = (lambda data: "x", False)
        response = await self.request(http("GET", "/t"))
        self.assertIn("full;dur=", response.headers["Server-Timing"])
        self.assertIn("process;dur=", response.headers["Server-Timing"])

    async def test_unknown_path_returns_default_404_page(self):
        response = await self.request(http("GET", "/nope"))
        self.assertStatus(response, WellKnown.NotFound)
        expected = HTTPRequestHandler.html_template.format(title="Test Page", content="404 NOT FOUND")
        self.assertEqual(response.text, expected)

    async def test_custom_404_template_is_used(self):
        TEMPLATES["404"] = "<h1>{title}: nothing here</h1>"
        response = await self.request(http("GET", "/nope"))
        self.assertStatus(response, WellKnown.NotFound)
        self.assertEqual(response.text, "<h1>Test Page: nothing here</h1>")

    async def test_wildcard_rule_handles_unknown_paths(self):
        get_rules["*"] = (lambda data: f"wild {data.path}", False)
        response = await self.request(http("GET", "/anything/at/all"))
        self.assertStatus(response, WellKnown.Ok)
        self.assertEqual(response.text, "wild /anything/at/all")

    async def test_exact_rule_wins_over_wildcard(self):
        get_rules["*"] = (lambda data: "wild", False)
        get_rules["/exact"] = (lambda data: "exact", False)
        response = await self.request(http("GET", "/exact"))
        self.assertEqual(response.text, "exact")

    async def test_wildcard_does_not_capture_static_or_favicon(self):
        get_rules["*"] = (lambda data: "wild", False)
        with patch.object(HTTPRequestHandler, "render_static_file", return_value=None):
            for target in ("/static/missing.css", "/favicon.ico"):
                with self.subTest(target=target):
                    response = await self.request(http("GET", target))
                    self.assertStatus(response, WellKnown.NotFound)

    async def test_known_error_sets_the_status_code(self):
        error = KnownError("Reason", 405)

        def callback(data):
            raise error
        get_rules["/fail"] = (callback, False)
        response = await self.request(http("GET", "/fail"))
        self.assertStatus(response, error.response)
        self.assertEqual(response.body, b"")

    async def test_not_found_exception_returns_404_page(self):
        def callback(data):
            raise make_exception(NotFoundException, "missing")
        get_rules["/gone"] = (callback, False)
        response = await self.request(http("GET", "/gone"))
        self.assertStatus(response, WellKnown.NotFound)
        self.assertIn("404 NOT FOUND", response.text)

    async def test_request_exception_returns_400(self):
        def callback(data):
            raise make_exception(RequestException, "bad input")
        get_rules["/bad"] = (callback, False)
        response = await self.request(http("GET", "/bad"))
        self.assertStatus(response, WellKnown.BadRequest)
        self.assertEqual(response.body, b"")

    async def test_request_exception_message_is_forwarded_only_when_enabled(self):
        def callback(data):
            raise make_exception(RequestException, "bad input")
        get_rules["/bad"] = (callback, False)
        hidden = await self.request(http("GET", "/bad"))
        shown = await self.request(http("GET", "/bad"), forward_exception_message=True)
        self.assertNotIn("bad input", hidden.text)
        self.assertIn("bad input", shown.text)

    async def test_unexpected_exception_returns_500_without_leaking_message(self):
        def callback(data):
            raise RuntimeError("secret detail")
        get_rules["/boom"] = (callback, False)
        response = await self.request(http("GET", "/boom"))
        self.assertStatus(response, WellKnown.InternalServerError)
        self.assertNotIn("secret detail", response.text)

    async def test_unexpected_exception_message_is_forwarded_when_enabled(self):
        def callback(data):
            raise RuntimeError("secret detail")
        get_rules["/boom"] = (callback, False)
        response = await self.request(http("GET", "/boom"), forward_exception_message=True)
        self.assertStatus(response, WellKnown.InternalServerError)
        self.assertIn("secret detail", response.text)

    async def test_close_exception_closes_connection_without_a_response(self):
        def callback(data):
            raise make_exception(CloseException)
        get_rules["/close"] = (callback, False)
        response = await self.request(http("GET", "/close"))
        self.assertTrue(self.writer.closed)
        self.assertTrue(self.handler.close_event.is_set())
        self.assertEqual(response.status_line, "")

    async def test_cache_headers_absent_by_default(self):
        get_rules["/c"] = (lambda data: "x", False)
        response = await self.request(http("GET", "/c"))
        self.assertNotIn("Cache-Control", response.headers)

    async def test_handler_wide_disable_cache_adds_no_store(self):
        get_rules["/c"] = (lambda data: "x", False)
        response = await self.request(http("GET", "/c"), disable_cache=True)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["Pragma"], "no-cache")

    async def test_per_rule_disable_cache_adds_no_store(self):
        get_rules["/c"] = (lambda data: "x", True)
        response = await self.request(http("GET", "/c"))
        self.assertIn("no-store", response.headers["Cache-Control"])


class TestStaticFiles(HandlerTestCase):
    async def test_static_text_file_is_served_with_its_content_type(self):
        cases = {
            "/static/style.css": "text/css;charset=UTF-8",
            "/static/app.js": "text/javascript;charset=UTF-8",
            "/static/page.html": "text/html;charset=UTF-8",
        }
        for target, content_type in cases.items():
            with self.subTest(target=target), \
                    patch.object(HTTPRequestHandler, "render_static_file", return_value="body") as render:
                response = await self.request(http("GET", target))
                self.assertStatus(response, WellKnown.Ok)
                self.assertEqual(response.content_type, content_type)
                self.assertEqual(response.text, "body")
                render.assert_called_once_with(target.split("/")[-1])

    async def test_only_last_path_segment_is_used_as_file_name(self):
        with patch.object(HTTPRequestHandler, "render_static_file", return_value="x") as render:
            await self.request(http("GET", "/static/deeply/nested/style.css"))
        render.assert_called_once_with("style.css")

    async def test_binary_static_file_is_sent_as_image(self):
        with patch.object(HTTPRequestHandler, "render_static_file", return_value=b"\x00\x01\x02"):
            response = await self.request(http("GET", "/favicon.ico"))
        self.assertStatus(response, WellKnown.Ok)
        self.assertEqual(response.content_type, "image/ico")
        self.assertEqual(response.headers["Content-Length"], "3")
        self.assertEqual(response.body, b"\x00\x01\x02")

    async def test_missing_static_file_returns_404(self):
        with patch.object(HTTPRequestHandler, "render_static_file", return_value=None):
            response = await self.request(http("GET", "/static/missing.css"))
        self.assertStatus(response, WellKnown.NotFound)

    async def test_static_rules_are_served_from_the_static_table(self):
        # Goes through Base._render_static_file with the real STATIC table.
        STATIC["style"] = "body { color: red; }"
        response = await self.request(http("GET", "/static/style.css"))
        self.assertStatus(response, WellKnown.Ok)
        self.assertEqual(response.text, "body { color: red; }")


# --------------------------------------------------------------------------- PUT / POST

class PutPostTestCase(HandlerTestCase):
    METHOD = ""

    def call(self, target: str = "/item", body: bytes = b"payload", **kwargs):
        return self.request(http(self.METHOD, target, body=body), **kwargs)


class TestPut(PutPostTestCase):
    METHOD = "PUT"

    async def test_callback_receives_the_request_body(self):
        captured = []
        put_rules["/item"] = (lambda data: captured.append(data.data), False)
        await self.call(body=b"hello")
        self.assertEqual(captured, [b"hello"])

    async def test_none_result_means_ok_no_response(self):
        put_rules["/item"] = (lambda data: None, False)
        response = await self.call()
        self.assertStatus(response, WellKnown.OkNoResponse)
        self.assertEqual(response.body, b"")

    async def test_string_result_is_returned_with_ok(self):
        # do_PUT never sets message_return to Ok for a non-None result, so a
        # successful handler answers 500. (do_POST does set it.)
        put_rules["/item"] = (lambda data: "saved", False)
        response = await self.call()
        self.assertStatus(response, WellKnown.Ok)
        self.assertEqual(response.text, "saved")

    async def test_async_callback_is_awaited(self):
        async def callback(data):
            return None
        put_rules["/item"] = (callback, False)
        response = await self.call()
        self.assertStatus(response, WellKnown.OkNoResponse)

    async def test_known_error_sets_the_status_code(self):
        error = KnownError("Reason", 409)

        def callback(data):
            raise error
        put_rules["/item"] = (callback, False)
        response = await self.call()
        self.assertStatus(response, error.response)

    async def test_request_exception_returns_400(self):
        def callback(data):
            raise make_exception(RequestException)
        put_rules["/item"] = (callback, False)
        response = await self.call()
        self.assertStatus(response, WellKnown.BadRequest)

    async def test_unexpected_exception_returns_500(self):
        def callback(data):
            raise RuntimeError("boom")
        put_rules["/item"] = (callback, False)
        response = await self.call()
        self.assertStatus(response, WellKnown.InternalServerError)

    async def test_exact_rule_is_used_even_when_a_wildcard_exists(self):
        put_rules["*"] = (lambda data: None, False)
        put_rules["/item"] = (lambda data: None, False)
        response = await self.call()
        self.assertStatus(response, WellKnown.OkNoResponse)

    async def test_unknown_path_without_rules_returns_404(self):
        # No rule and no wildcard: put_rules["*"] raises KeyError -> 500.
        response = await self.call("/unknown")
        self.assertStatus(response, WellKnown.NotFound)

    async def test_wildcard_rule_handles_unknown_paths(self):
        # The 404 condition is inverted: a wildcard rule *causes* a 404.
        put_rules["*"] = (lambda data: None, False)
        response = await self.call("/unknown")
        self.assertStatus(response, WellKnown.OkNoResponse)


class TestPost(PutPostTestCase):
    METHOD = "POST"

    async def test_callback_receives_the_request_body(self):
        captured = []
        post_rules["/item"] = (lambda data: captured.append(data.data) or "", False)
        await self.call(body=b"hello")
        self.assertEqual(captured, [b"hello"])

    async def test_string_result_is_returned_with_ok(self):
        post_rules["/item"] = (lambda data: data.data.decode().upper(), False)
        response = await self.call(body=b"echo")
        self.assertStatus(response, WellKnown.Ok)
        self.assertEqual(response.text, "ECHO")

    async def test_none_result_means_ok_no_response(self):
        # do_POST sets OkNoResponse and then overwrites it with Ok.
        post_rules["/item"] = (lambda data: None, False)
        response = await self.call()
        self.assertStatus(response, WellKnown.OkNoResponse)

    async def test_async_callback_is_awaited(self):
        async def callback(data):
            return "async"
        post_rules["/item"] = (callback, False)
        response = await self.call()
        self.assertEqual(response.text, "async")

    async def test_known_error_sets_the_status_code(self):
        error = KnownError("Reason", 422)

        def callback(data):
            raise error
        post_rules["/item"] = (callback, False)
        response = await self.call()
        self.assertStatus(response, error.response)

    async def test_request_exception_returns_400(self):
        def callback(data):
            raise make_exception(RequestException)
        post_rules["/item"] = (callback, False)
        response = await self.call()
        self.assertStatus(response, WellKnown.BadRequest)

    async def test_unexpected_exception_returns_500_and_forwards_message_when_enabled(self):
        def callback(data):
            raise RuntimeError("kaboom")
        post_rules["/item"] = (callback, False)
        hidden = await self.call()
        shown = await self.call(forward_exception_message=True)
        self.assertEqual(hidden.status_line, shown.status_line)
        self.assertNotIn("kaboom", hidden.text)
        self.assertIn("kaboom", shown.text)

    async def test_per_rule_disable_cache_is_honoured(self):
        post_rules["/item"] = (lambda data: "x", True)
        response = await self.call()
        self.assertIn("no-store", response.headers["Cache-Control"])

    async def test_unknown_path_without_rules_returns_404(self):
        response = await self.call("/unknown")
        self.assertStatus(response, WellKnown.NotFound)

    async def test_wildcard_rule_handles_unknown_paths(self):
        post_rules["*"] = (lambda data: "wild", False)
        response = await self.call("/unknown")
        self.assertEqual(response.text, "wild")


# --------------------------------------------------------------------------- request parsing

class TestRequestParsing(HandlerTestCase):
    async def test_body_is_read_using_content_length(self):
        captured = []
        post_rules["/echo"] = (lambda data: captured.append(data.data) or "", False)
        await self.request(http("POST", "/echo", body=b"0123456789"))
        self.assertEqual(captured, [b"0123456789"])

    async def test_request_without_body_has_empty_data(self):
        captured = []
        get_rules["/x"] = (lambda data: captured.append(data.data) or "", False)
        await self.request(http("GET", "/x"))
        self.assertEqual(captured, [b""])

    async def test_malformed_request_line_does_not_raise_and_gets_an_error_response(self):
        response = await self.request(b"GARBAGE\r\n\r\n")
        self.assertIn(response.status_code[:1], ("4", "5"))

    async def test_truncated_request_does_not_raise_and_gets_an_error_response(self):
        response = await self.request(b"GET / HTTP/1.1\r\nHost: local")
        self.assertIn(response.status_code[:1], ("4", "5"))

    async def test_parse_error_details_are_hidden_unless_forwarding_is_enabled(self):
        hidden = await self.request(b"GARBAGE\r\n\r\n")
        shown = await self.request(b"GARBAGE\r\n\r\n", forward_exception_message=True)
        self.assertEqual(hidden.body, b"")
        self.assertTrue(shown.text.startswith("<html>"))

    async def test_unsupported_method_gets_no_response(self):
        # Documents current behaviour: methods other than GET/PUT/POST are ignored.
        response = await self.request(http("DELETE", "/x"))
        self.assertEqual(response.status_line, "")


class TestGetQueryItems(HandlerTestCase):
    def query(self, text: str):
        return self.build_handler().get_query_items(text)

    async def test_key_value_pairs(self):
        self.assertEqual(self.query("a=1&b=2"), {"a": "1", "b": "2"})

    async def test_key_without_value_maps_to_empty_string(self):
        self.assertEqual(self.query("debug"), {"debug": ""})

    async def test_empty_value(self):
        self.assertEqual(self.query("a="), {"a": ""})

    async def test_later_duplicate_overrides_earlier(self):
        self.assertEqual(self.query("a=1&a=2"), {"a": "2"})

    async def test_value_containing_equals_sign_is_preserved(self):
        # Splitting on every '=' loses values such as base64 padding.
        self.assertEqual(self.query("token=abc=="), {"token": "abc=="})


# --------------------------------------------------------------------------- Forwarded header

class TestForwardedHeader(HandlerTestCase):
    async def test_forwarded_for_rejected_by_source_filter_gets_403_and_close(self):
        called = []
        get_rules["/x"] = (lambda data: called.append(1) or "ok", False)
        response = await self.request(
            http("GET", "/x", {"Forwarded": "for=10.0.0.5;proto=http"}),
            source_filter=lambda ip: ip != "10.0.0.5",
        )
        self.assertStatus(response, WellKnown.Forbidden)
        self.assertIn("not allowed", response.text)
        self.assertTrue(self.writer.closed)
        self.assertEqual(called, [])

    async def test_forwarded_for_accepted_by_source_filter_is_served(self):
        get_rules["/x"] = (lambda data: "ok", False)
        response = await self.request(
            http("GET", "/x", {"Forwarded": "for=10.0.0.6;proto=http"}),
            source_filter=lambda ip: ip == "10.0.0.6",
        )
        self.assertStatus(response, WellKnown.Ok)

    async def test_forwarded_header_without_for_is_served(self):
        get_rules["/x"] = (lambda data: "ok", False)
        response = await self.request(
            http("GET", "/x", {"Forwarded": "proto=https"}),
            source_filter=lambda ip: False,
        )
        self.assertStatus(response, WellKnown.Ok)

    async def test_default_filter_allows_everything(self):
        get_rules["/x"] = (lambda data: "ok", False)
        response = await self.request(http("GET", "/x", {"Forwarded": "for=203.0.113.9"}))
        self.assertStatus(response, WellKnown.Ok)


# --------------------------------------------------------------------------- send_message / cleanup

class TestSendMessage(HandlerTestCase):
    def send(self, payload, path: str = "/", **handler_kwargs) -> Response:
        handler = self.build_handler(**handler_kwargs)
        handler.path = path
        handler.send_message(WellKnown.Ok, payload, "full;dur=1")
        return Response(bytes(self.writer.written))

    async def test_text_defaults_to_html(self):
        response = self.send("<p>x</p>")
        self.assertStatus(response, WellKnown.Ok)
        self.assertEqual(response.content_type, "text/html;charset=UTF-8")
        self.assertEqual(response.headers["Content-Length"], "8")

    async def test_dict_is_serialised_as_json(self):
        response = self.send({"k": "v"})
        self.assertEqual(response.content_type, "application/json;charset=UTF-8")
        self.assertEqual(json.loads(response.body), {"k": "v"})

    async def test_bytes_are_sent_unchanged_as_image(self):
        response = self.send(b"\xff\xd8\xff")
        self.assertEqual(response.content_type, "image/ico")
        self.assertEqual(response.body, b"\xff\xd8\xff")

    async def test_css_and_js_paths_select_their_content_type(self):
        self.assertEqual(self.send("a{}", "/static/a.css").content_type, "text/css;charset=UTF-8")
        self.assertEqual(self.send("1;", "/static/a.js").content_type, "text/javascript;charset=UTF-8")

    async def test_timing_value_is_included(self):
        self.assertEqual(self.send("x").headers["Server-Timing"], "full;dur=1")

    async def test_headers_are_separated_from_body_by_blank_line(self):
        self.send("body")
        self.assertIn(b"\r\n\r\nbody", bytes(self.writer.written))

    async def test_nothing_is_written_after_the_connection_was_closed(self):
        handler = self.build_handler()
        await handler.cleanup()
        handler.send_message(WellKnown.Ok, "late")
        self.assertEqual(bytes(self.writer.written), b"")


class TestCleanup(HandlerTestCase):
    async def test_cleanup_closes_writer_and_sets_close_event(self):
        handler = self.build_handler()
        self.assertFalse(handler.close_event.is_set())
        await handler.cleanup()
        self.assertTrue(handler.close_event.is_set())
        self.assertTrue(self.writer.closed)

    async def test_connection_is_closed_after_a_normal_response(self):
        get_rules["/x"] = (lambda data: "ok", False)
        await self.request(http("GET", "/x"))
        self.assertTrue(self.writer.closed)


# --------------------------------------------------------------------------- websocket hand-over

UPGRADE_HEADERS = {
    "Upgrade": "websocket",
    "Connection": "Upgrade",
    "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
    "Sec-WebSocket-Version": "13",
}


class TestWebsocketHandover(HandlerTestCase):
    def patched_websockets(self):
        """Patches HandoverServer / ServerConnection / ServerProtocol inside the handler module."""
        self.fake_server = MagicMock(name="ws_server")
        self.fake_connection = MagicMock(name="ws_connection")
        self.server_cls = MagicMock(name="HandoverServer", return_value=self.fake_server)
        self.connection_cls = MagicMock(name="ServerConnection", return_value=self.fake_connection)
        self.protocol_cls = MagicMock(name="ServerProtocol")
        stack = [
            patch.object(HANDLER_MODULE, "HandoverServer", self.server_cls),
            patch.object(HANDLER_MODULE, "ServerConnection", self.connection_cls),
            patch.object(HANDLER_MODULE, "ServerProtocol", self.protocol_cls),
        ]
        for patcher in stack:
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def make_connection(state=State.OPEN) -> MagicMock:
        connection = MagicMock(name="connection")
        connection.state = state
        connection.handshake = AsyncMock(name="handshake")
        connection.close = AsyncMock(name="close")
        connection.start_keepalive = MagicMock(name="start_keepalive")
        return connection

    @staticmethod
    def logged_levels(try_log) -> list:
        return [entry.kwargs.get("level") for entry in try_log.call_args_list]

    async def test_upgrade_request_is_handed_to_websockets(self):
        self.patched_websockets()
        raw = http("GET", "/ws", UPGRADE_HEADERS)
        response = await self.request(raw)
        self.server_cls.assert_called_once_with(handler=self.handler.handle_new_connection)
        self.connection_cls.assert_called_once_with(self.protocol_cls.return_value, self.fake_server, close_timeout=10)
        self.writer.transport.set_protocol.assert_called_once_with(self.fake_connection)
        self.fake_connection.connection_made.assert_called_once_with(self.writer.transport)
        # the request that was already consumed is replayed byte for byte
        self.fake_connection.data_received.assert_called_once_with(raw)
        # the HTTP handler itself writes nothing; the websocket handler answers with the 101
        self.assertEqual(response.status_line, "")
        self.assertFalse(self.writer.closed)

    async def test_the_transport_is_taken_over_before_the_request_is_replayed(self):
        self.patched_websockets()
        raw = http("GET", "/ws", UPGRADE_HEADERS)
        handler = self.build_handler(raw)
        events = []
        self.writer.transport.set_protocol.side_effect = lambda connection: events.append("set_protocol")
        self.fake_connection.connection_made.side_effect = lambda transport: events.append("connection_made")
        self.fake_connection.data_received.side_effect = lambda data: events.append("data_received")
        await handler.handle_request()
        self.assertEqual(["set_protocol", "connection_made", "data_received"], events)

    async def test_upgrade_value_is_matched_case_insensitively(self):
        self.patched_websockets()
        await self.request(http("GET", "/ws", {**UPGRADE_HEADERS, "Upgrade": "WebSocket"}))
        self.fake_connection.connection_made.assert_called_once()

    async def test_http_rules_are_not_consulted_for_upgrades(self):
        self.patched_websockets()
        called = []
        get_rules["/ws"] = (lambda data: called.append(1) or "http", False)
        await self.request(http("GET", "/ws", UPGRADE_HEADERS))
        self.assertEqual(called, [])

    async def test_other_upgrade_protocols_are_served_as_plain_http(self):
        self.patched_websockets()
        get_rules["/x"] = (lambda data: "plain", False)
        response = await self.request(http("GET", "/x", {"Upgrade": "h2c"}))
        self.assertEqual(response.text, "plain")
        self.server_cls.assert_not_called()
        self.writer.transport.set_protocol.assert_not_called()

    async def test_plain_requests_never_touch_the_websocket_machinery(self):
        self.patched_websockets()
        get_rules["/x"] = (lambda data: "plain", False)
        await self.request(http("GET", "/x"))
        self.server_cls.assert_not_called()
        self.connection_cls.assert_not_called()

    # ---- handle_new_connection: websockets calls it for every connection, before the opening handshake

    async def test_the_handler_performs_the_handshake_before_registering_the_connection(self):
        events = []
        connection = self.make_connection()
        connection.handshake.side_effect = lambda: events.append("handshake")
        connection.start_keepalive.side_effect = lambda: events.append("start_keepalive")
        callback = AsyncMock(side_effect=lambda c: events.append("registered"))
        handler = self.build_handler(add_connection_callback=callback)
        await handler.handle_new_connection(connection)
        self.assertEqual(["handshake", "start_keepalive", "registered"], events)
        connection.handshake.assert_awaited_once_with()

    async def test_new_connections_are_forwarded_to_the_callback(self):
        callback = AsyncMock()
        handler = self.build_handler(add_connection_callback=callback)
        connection = self.make_connection()
        await handler.handle_new_connection(connection)
        callback.assert_awaited_once_with(connection)

    async def test_a_successful_handshake_leaves_the_connection_open(self):
        handler = self.build_handler(add_connection_callback=AsyncMock())
        connection = self.make_connection()
        await handler.handle_new_connection(connection)
        connection.close.assert_not_awaited()

    async def test_a_failed_handshake_closes_the_connection_and_is_logged(self):
        connection = self.make_connection()
        connection.handshake.side_effect = RuntimeError("bad request")
        callback = AsyncMock()
        handler = self.build_handler(add_connection_callback=callback)
        with patch.object(handler, "try_log") as try_log:
            await handler.handle_new_connection(connection)
        connection.close.assert_awaited_once()
        callback.assert_not_awaited()
        connection.start_keepalive.assert_not_called()
        self.assertIn(LEVEL.ERROR, self.logged_levels(try_log))

    async def test_a_handshake_that_takes_too_long_is_abandoned(self):
        connection = self.make_connection()
        connection.handshake.side_effect = asyncio.Event().wait  # never completes
        callback = AsyncMock()
        handler = self.build_handler(add_connection_callback=callback)
        real_timeout = asyncio.timeout
        with patch.object(HANDLER_MODULE.asyncio, "timeout", lambda delay: real_timeout(0.05)):
            await asyncio.wait_for(handler.handle_new_connection(connection), timeout=2)
        connection.close.assert_awaited_once()
        callback.assert_not_awaited()

    async def test_the_handshake_is_given_ten_seconds(self):
        seen = []
        real_timeout = asyncio.timeout

        def recording_timeout(delay):
            seen.append(delay)
            return real_timeout(delay)

        handler = self.build_handler()
        with patch.object(HANDLER_MODULE.asyncio, "timeout", recording_timeout):
            await handler.handle_new_connection(self.make_connection())
        self.assertEqual([10], seen)

    async def test_a_rejected_handshake_closes_the_connection(self):
        # The handshake can finish without opening the connection, for example when the request was refused.
        for state in (State.CONNECTING, State.CLOSING, State.CLOSED):
            with self.subTest(state=state):
                connection = self.make_connection(state=state)
                callback = AsyncMock()
                handler = self.build_handler(add_connection_callback=callback)
                await handler.handle_new_connection(connection)
                connection.close.assert_awaited_once()
                callback.assert_not_awaited()
                connection.start_keepalive.assert_not_called()

    async def test_default_connection_callback_can_be_awaited(self):
        handler = self.build_handler()
        await handler.handle_new_connection(self.make_connection())


class TestHandoverServer(unittest.IsolatedAsyncioTestCase):
    """The websockets Server used for connections the HTTP server has already accepted."""

    @staticmethod
    def make(**kwargs):
        return HANDLER_MODULE.HandoverServer(handler=AsyncMock(), **kwargs)

    async def test_it_reports_serving_by_default(self):
        self.assertTrue(self.make().is_serving())

    async def test_it_asks_the_given_function_whether_it_is_serving(self):
        serving = [True]
        server = self.make(is_serving=lambda: serving[0])
        self.assertTrue(server.is_serving())
        serving[0] = False
        self.assertFalse(server.is_serving())


def run():
    unittest.main()

if __name__ == "__main__":
    run()