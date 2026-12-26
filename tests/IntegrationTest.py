"""End-to-end tests: a real Server is started on a local port and called from the outside.

Every test starts its own Server (serve_forever_threaded, port chosen by the OS)
and stops it again afterwards. The clients share no code with the server:

 * HTTP: the standard library's http.client, plus raw sockets for malformed requests
 * websocket: the synchronous client of the websockets package

Tests marked ``@unittest.expectedFailure`` describe behaviour the code is meant
to have but currently doesn't. Remove the decorator once the bug is fixed: an
"unexpected success" tells you the fix works.

Adjust the imports below if your package layout differs.
"""
import hashlib
import http.client
import io
import json
import os
import queue
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Callable
from unittest.mock import patch

from websockets import ConnectionClosed, ConnectionClosedOK
from websockets.sync.client import connect

from smdb_logger import Logger, LEVEL
from smdb_web_server import (
    Server, DirectoryWalker, KnownError, NotFoundException, Protocol,
    TEMPLATES, STATIC, get_rules, put_rules, post_rules,
)

CONNECTION_ERRORS = (http.client.RemoteDisconnected, ConnectionError)


# --------------------------------------------------------------------------- helpers

class Reply:
    def __init__(self, response: http.client.HTTPResponse, body: bytes) -> None:
        self.status = response.status
        self.headers = response.headers
        self.body = body

    def header(self, name: str):
        return self.headers.get(name)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")

    def json(self):
        return json.loads(self.body)


class RunningServerTestCase(unittest.TestCase):
    """Starts a real Server in its own thread for every test and stops it afterwards."""

    server_options: dict = {}
    templates: dict = {}
    static: dict = {}
    root_path: str = "."
    use_websockets: bool = False

    def setUp(self) -> None:
        # Rules, templates and websocket bookkeeping are global / class level state.
        for table in (get_rules, put_rules, post_rules, TEMPLATES, STATIC,
                      Server.websocket_connections, Server.websocket_message_queue):
            patcher = patch.dict(table, {}, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.websocket_events: "queue.Queue" = queue.Queue()
        self.log_out, self.log_err = io.StringIO(), io.StringIO()
        logger = Logger(level=LEVEL.TRACE, out=self.log_out, err=self.log_err)
        self.server = Server(
            "127.0.0.1", 0,
            root_path=self.root_path,
            logger=logger,
            enable_websocket_server=self.use_websockets,
            websocket_callback=self.on_websocket if self.use_websockets else None,
            **self.server_options,
        )
        self.thread = self.server.serve_forever_threaded(
            dict(self.templates), dict(self.static), thread_name="integration-test-server")
        self.addCleanup(self.stop_server)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (self.server.server and self.server.server.sockets):
            time.sleep(0.01)
        self.assertTrue(self.server.server and self.server.server.sockets, "the server did not start")
        self.port = self.server.server.sockets[0].getsockname()[1]

    def stop_server(self) -> None:
        self.server.stop()
        self.thread.join(timeout=10)
        self.assertFalse(self.thread.is_alive(), "the server thread did not stop")

    def on_websocket(self, uuid: str, message) -> None:
        self.websocket_events.put((uuid, message))

    # ---- HTTP

    def request(self, method: str, path: str, body=None, headers=None, timeout: float = 5) -> Reply:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return Reply(response, response.read())
        finally:
            connection.close()

    def raw_exchange(self, payload: bytes, timeout: float = 5) -> bytes:
        """Sends bytes as they are and returns everything the server answers until it closes the connection."""
        received = b""
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as client:
            client.sendall(payload)
            try:
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    received += chunk
            except (socket.timeout, ConnectionResetError):
                pass
        return received

    @staticmethod
    def wait_until(condition: Callable[[], bool], timeout: float = 5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.01)
        return condition()


# --------------------------------------------------------------------------- GET

class TestGet(RunningServerTestCase):
    templates = {
        "index": "<h1>{{ title }}</h1><select>{{[ example_selector ]}}</select>",
        "example_selector": '<option value="{{VALUE}}"{{SELECTED}}>{{VALUE}}</option>',
    }
    static = {"style": "body { color: red; }", "app": "console.log(1);"}

    def test_a_registered_rule_is_served(self):
        Server.add_url_rule("/hello", lambda data: "<p>hello</p>")
        reply = self.request("GET", "/hello")
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.body, b"<p>hello</p>")
        self.assertTrue(reply.header("Content-Type").startswith("text/html"))
        self.assertEqual(reply.header("Content-Length"), "12")

    def test_an_async_handler_is_awaited(self):
        async def handler(data):
            return "from a coroutine"
        Server.add_url_rule("/async", handler)
        self.assertEqual(self.request("GET", "/async").text, "from a coroutine")

    def test_the_handler_receives_the_request_details(self):
        def echo(data):
            return {"path": data.path, "query": data.query, "fragment": data.fragment, "data": data.data.decode(),
                    "source": data.source_address, "header": data.headers.get("X-Test")}
        Server.add_url_rule("/echo", echo)
        reply = self.request("GET", "/echo?name=bob&token=abc==&flag#section", headers={"X-Test": "yes"})
        self.assertEqual(reply.json(), {
            "path": "/echo", "query": {"name": "bob", "token": "abc==", "flag": ""}, "fragment": "section",
            "data": "", "source": "127.0.0.1", "header": "yes"})

    def test_a_dict_is_sent_as_json(self):
        Server.add_url_rule("/api", lambda data: {"a": 1, "b": [1, 2]})
        reply = self.request("GET", "/api")
        self.assertTrue(reply.header("Content-Type").startswith("application/json"))
        self.assertEqual(reply.json(), {"a": 1, "b": [1, 2]})

    def test_non_ascii_text_is_sent_as_utf8(self):
        Server.add_url_rule("/utf", lambda data: "héllo ✓")
        reply = self.request("GET", "/utf")
        self.assertEqual(reply.body, "héllo ✓".encode("utf-8"))
        self.assertEqual(reply.header("Content-Length"), str(len(reply.body)))

    def test_the_decorator_registers_get_handlers(self):
        @Server.as_url_rule("/decorated")
        def decorated(data):
            return "decorated"
        self.assertEqual(self.request("GET", "/decorated").text, "decorated")
        self.assertEqual(decorated(None), "decorated")  # the decorator returns the function itself

    def test_a_rendered_template_is_served(self):
        Server.add_url_rule("/page", lambda data: self.server.render_template_file(
            "index", title="Hello", example_selector=["a", "b|True"]))
        text = self.request("GET", "/page").text
        self.assertIn("<h1>Hello</h1>", text)
        self.assertIn('<option value="b" selected>b</option>', text)
        self.assertNotIn("{{", text)

    def test_static_files_are_served_with_their_content_type(self):
        css = self.request("GET", "/static/style.css")
        js = self.request("GET", "/static/app.js")
        self.assertEqual((css.status, css.text), (200, "body { color: red; }"))
        self.assertTrue(css.header("Content-Type").startswith("text/css"))
        self.assertEqual((js.status, js.text), (200, "console.log(1);"))
        self.assertTrue(js.header("Content-Type").startswith("text/javascript"))

    def test_a_missing_static_file_is_a_404(self):
        self.assertEqual(self.request("GET", "/static/missing.css").status, 404)

    def test_an_unknown_path_is_a_404_page(self):
        reply = self.request("GET", "/nothing/here")
        self.assertEqual(reply.status, 404)
        self.assertIn("404 NOT FOUND", reply.text)

    def test_a_wildcard_rule_handles_every_other_path(self):
        Server.add_url_rule("*", lambda data: f"catch-all {data.path}")
        Server.add_url_rule("/exact", lambda data: "exact")
        self.assertEqual(self.request("GET", "/anything/else").text, "catch-all /anything/else")
        self.assertEqual(self.request("GET", "/exact").text, "exact")
        self.assertEqual(self.request("GET", "/static/missing.css").status, 404)  # static paths are not caught

    def test_a_known_error_sets_the_status_code(self):
        def fail(data):
            raise KnownError("Reason", 405)
        Server.add_url_rule("/fail", fail)
        self.assertEqual(self.request("GET", "/fail").status, 405)

    def test_a_not_found_exception_is_a_404(self):
        def missing(data):
            raise NotFoundException("not here")
        Server.add_url_rule("/missing", missing)
        self.assertEqual(self.request("GET", "/missing").status, 404)

    def test_an_unexpected_exception_is_a_500_without_details(self):
        def boom(data):
            raise RuntimeError("secret detail")
        Server.add_url_rule("/boom", boom)
        reply = self.request("GET", "/boom")
        self.assertEqual(reply.status, 500)
        self.assertNotIn("secret detail", reply.text)

    def test_the_server_keeps_working_after_a_failing_handler(self):
        def boom(data):
            raise RuntimeError("boom")
        Server.add_url_rule("/boom", boom)
        Server.add_url_rule("/ok", lambda data: "still fine")
        self.request("GET", "/boom")
        self.assertEqual(self.request("GET", "/ok").text, "still fine")

    def test_cache_headers_only_on_rules_that_ask_for_them(self):
        Server.add_url_rule("/cached", lambda data: "x")
        Server.add_url_rule("/fresh", lambda data: "x", disable_cache=True)
        self.assertIsNone(self.request("GET", "/cached").header("Cache-Control"))
        self.assertIn("no-store", self.request("GET", "/fresh").header("Cache-Control"))

    def test_many_clients_at_once(self):
        Server.add_url_rule("/n", lambda data: data.query["i"])
        results = {}

        def fetch(number: int) -> None:
            results[number] = self.request("GET", f"/n?i={number}").text

        threads = [threading.Thread(target=fetch, args=(number,)) for number in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(results, {number: str(number) for number in range(20)})


# --------------------------------------------------------------------------- PUT / POST

class TestPutAndPost(RunningServerTestCase):
    METHODS = (("PUT", Protocol.Put), ("POST", Protocol.Post))

    def test_the_body_reaches_the_handler_and_the_answer_comes_back(self):
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/echo", lambda data: data.data.decode("utf-8").upper(), protocol)
                reply = self.request(method, f"/{method}/echo", body="héllo".encode("utf-8"))
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.text, "HÉLLO")

    def test_a_json_body_can_be_parsed_by_the_handler(self):
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/json", lambda data: {"sum": sum(json.loads(data.data)["numbers"])}, protocol)
                reply = self.request(method, f"/{method}/json", body=json.dumps({"numbers": [1, 2, 3]}).encode(),
                                     headers={"Content-Type": "application/json"})
                self.assertEqual(reply.json(), {"sum": 6})

    def test_binary_bodies_arrive_unchanged(self):
        payload = bytes(range(256)) * 40
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/hash", lambda data: hashlib.sha256(data.data).hexdigest(), protocol)
                reply = self.request(method, f"/{method}/hash", body=payload)
                self.assertEqual(reply.text, hashlib.sha256(payload).hexdigest())

    def test_bodies_larger_than_one_network_read_arrive_completely(self):
        payload = os.urandom(600_000)
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/big", lambda data: f"{len(data.data)} {hashlib.sha256(data.data).hexdigest()}", protocol)
                reply = self.request(method, f"/{method}/big", body=payload, timeout=10)
                self.assertEqual(reply.text, f"{len(payload)} {hashlib.sha256(payload).hexdigest()}")

    def test_an_empty_body_is_fine(self):
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/empty", lambda data: f"got {len(data.data)} bytes", protocol)
                self.assertEqual(self.request(method, f"/{method}/empty", body=b"").text, "got 0 bytes")

    def test_a_handler_returning_nothing_gives_an_empty_success(self):
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/none", lambda data: None, protocol)
                reply = self.request(method, f"/{method}/none", body=b"data")
                self.assertIn(reply.status, (200, 204))
                self.assertEqual(reply.body, b"")

    def test_query_string_and_headers_are_available_too(self):
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/details", lambda data: {"query": data.query, "header": data.headers.get("X-Test")}, protocol)
                reply = self.request(method, f"/{method}/details?a=1", body=b"x", headers={"X-Test": "yes"})
                self.assertEqual(reply.json(), {"query": {"a": "1"}, "header": "yes"})

    def test_the_same_path_can_have_a_handler_per_method(self):
        Server.add_url_rule("/resource", lambda data: "got")
        Server.add_url_rule("/resource", lambda data: "put", Protocol.Put)
        Server.add_url_rule("/resource", lambda data: "posted", Protocol.Post)
        self.assertEqual(self.request("GET", "/resource").text, "got")
        self.assertEqual(self.request("PUT", "/resource", body=b"x").text, "put")
        self.assertEqual(self.request("POST", "/resource", body=b"x").text, "posted")

    def test_a_rule_of_one_method_does_not_answer_the_others(self):
        Server.add_url_rule("/only-post", lambda data: "posted", Protocol.Post)
        self.assertEqual(self.request("GET", "/only-post").status, 404)
        self.assertEqual(self.request("PUT", "/only-post", body=b"x").status, 404)
        self.assertEqual(self.request("POST", "/only-post", body=b"x").status, 200)

    def test_the_decorator_can_register_other_methods(self):
        @Server.as_url_rule("/decorated-put", Protocol.Put)
        def put_it(data):
            return "put it"

        @Server.as_url_rule("/decorated-post", Protocol.Post)
        def post_it(data):
            return "post it"
        self.assertEqual(self.request("PUT", "/decorated-put", body=b"x").text, "put it")
        self.assertEqual(self.request("POST", "/decorated-post", body=b"x").text, "post it")

    def test_unknown_paths_are_a_404(self):
        for method, _ in self.METHODS:
            with self.subTest(method=method):
                self.assertEqual(self.request(method, "/unknown", body=b"x").status, 404)

    def test_a_wildcard_rule_handles_other_paths(self):
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule("*", lambda data: f"wild {data.path}", protocol)
                self.assertEqual(self.request(method, "/anything", body=b"x").text, "wild /anything")

    def test_a_known_error_sets_the_status_code(self):
        def fail(data):
            raise KnownError("Reason", 409)
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/fail", fail, protocol)
                self.assertEqual(self.request(method, f"/{method}/fail", body=b"x").status, 409)

    def test_an_unexpected_exception_is_a_500(self):
        def boom(data):
            raise RuntimeError("boom")
        for method, protocol in self.METHODS:
            with self.subTest(method=method):
                Server.add_url_rule(f"/{method}/boom", boom, protocol)
                self.assertEqual(self.request(method, f"/{method}/boom", body=b"x").status, 500)


# --------------------------------------------------------------------------- requests the server doesn't serve

class TestUnusualRequests(RunningServerTestCase):
    def test_unsupported_methods_get_no_response_and_the_server_keeps_working(self):
        # Documents current behaviour: the connection is closed without an answer.
        Server.add_url_rule("/x", lambda data: "ok")
        for method in ("DELETE", "PATCH", "OPTIONS", "HEAD"):
            with self.subTest(method=method):
                with self.assertRaises(CONNECTION_ERRORS):
                    self.request(method, "/x")
        self.assertEqual(self.request("GET", "/x").text, "ok")

    def test_a_malformed_request_line_gets_a_500_and_the_server_keeps_working(self):
        Server.add_url_rule("/x", lambda data: "ok")
        answer = self.raw_exchange(b"GARBAGE\r\n\r\n")
        self.assertIn(b"500", answer.split(b"\r\n")[0])
        self.assertEqual(self.request("GET", "/x").text, "ok")

    def test_a_malformed_header_gets_a_500_and_the_server_keeps_working(self):
        Server.add_url_rule("/x", lambda data: "ok")
        answer = self.raw_exchange(b"GET /x HTTP/1.1\r\nthis is not a header\r\n\r\n")
        self.assertIn(b"500", answer.split(b"\r\n")[0])
        self.assertEqual(self.request("GET", "/x").text, "ok")

    def test_clients_that_connect_and_hang_up_do_not_break_the_server(self):
        Server.add_url_rule("/x", lambda data: "ok")
        for payload in (b"", b"GET /x HTTP/1.1\r\nHost: loc"):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as client:
                client.sendall(payload)
        self.assertEqual(self.request("GET", "/x").text, "ok")

    def test_a_plain_http_request_to_the_websocket_path_is_just_http(self):
        Server.add_url_rule("/ws", lambda data: "plain http")
        self.assertEqual(self.request("GET", "/ws").text, "plain http")


# --------------------------------------------------------------------------- server options

class TestTitle(RunningServerTestCase):
    server_options = {"title": "Integration Title"}

    def test_the_title_is_used_on_the_built_in_pages(self):
        self.assertIn("Integration Title", self.request("GET", "/missing").text)


class TestForwardedExceptionMessages(RunningServerTestCase):
    server_options = {"forward_exception_message": True}

    def test_the_message_of_an_unexpected_exception_is_sent_to_the_client(self):
        def boom(data):
            raise RuntimeError("secret detail")
        Server.add_url_rule("/boom", boom)
        reply = self.request("GET", "/boom")
        self.assertEqual(reply.status, 500)
        self.assertIn("secret detail", reply.text)


class TestCacheDisabledEverywhere(RunningServerTestCase):
    server_options = {"disable_cache": True}

    def test_every_response_asks_the_browser_not_to_cache(self):
        Server.add_url_rule("/x", lambda data: "x")
        self.assertIn("no-store", self.request("GET", "/x").header("Cache-Control"))
        self.assertIn("no-store", self.request("GET", "/missing").header("Cache-Control"))


class TestResponseCharset(RunningServerTestCase):
    server_options = {"response_charset": "ISO-8859-1"}

    def test_text_is_encoded_with_the_configured_charset(self):
        Server.add_url_rule("/cafe", lambda data: "café")
        reply = self.request("GET", "/cafe")
        self.assertEqual(reply.body, "café".encode("ISO-8859-1"))
        self.assertIn("ISO-8859-1", reply.header("Content-Type"))


class TestAddressFilterRejectingEveryone(RunningServerTestCase):
    server_options = {"address_filter": lambda ip: False}

    def test_connections_are_closed_without_an_answer(self):
        Server.add_url_rule("/x", lambda data: "ok")
        with self.assertRaises(CONNECTION_ERRORS):
            self.request("GET", "/x")


class TestAddressFilterAllowingLocalhost(RunningServerTestCase):
    server_options = {"address_filter": lambda ip: ip == "127.0.0.1"}

    def test_accepted_addresses_are_served(self):
        Server.add_url_rule("/x", lambda data: "ok")
        self.assertEqual(self.request("GET", "/x").text, "ok")


class TestSetUpFromDirectories(RunningServerTestCase):
    """Templates and static files loaded from disk with DirectoryWalker."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "templates").mkdir()
        (root / "static").mkdir()
        (root / "templates" / "index.html").write_text("<h1>{{ title }}</h1>", encoding="utf-8")
        (root / "static" / "style.css").write_text("body { margin: 0; }", encoding="utf-8")
        (root / "static" / "app.js").write_text("console.log('app');", encoding="utf-8")
        walker = DirectoryWalker(str(root))
        self.root_path = str(root)
        self.templates = walker.load_path(str(root / "templates"))
        self.static = walker.load_path(str(root / "static"))
        super().setUp()

    def test_a_template_file_is_rendered(self):
        Server.add_url_rule("/", lambda data: self.server.render_template_file("index", title="From disk"))
        self.assertEqual(self.request("GET", "/").text, "<h1>From disk</h1>")

    def test_static_files_are_served_from_disk(self):
        css = self.request("GET", "/static/style.css")
        js = self.request("GET", "/static/app.js")
        self.assertEqual((css.status, css.text), (200, "body { margin: 0; }"))
        self.assertTrue(css.header("Content-Type").startswith("text/css"))
        self.assertEqual((js.status, js.text), (200, "console.log('app');"))


# --------------------------------------------------------------------------- websocket

class WebsocketTestCase(RunningServerTestCase):
    use_websockets = True

    def url(self, path: str = "/ws") -> str:
        return f"ws://127.0.0.1:{self.port}{path}"

    def connect(self, path: str = "/ws"):
        """Opens a websocket and checks that the server keeps it open."""
        client = connect(self.url(path), open_timeout=5, close_timeout=5, proxy=None)
        self.addCleanup(client.close)
        try:
            client.recv(timeout=0.2)  # the server sends nothing on its own: this has to time out
        except TimeoutError:
            pass
        except ConnectionClosed as error:
            self.fail(f"the server closed the websocket right after the handshake ({error}). websockets closes a "
                      f"connection as soon as its handler returns: does handle_new_connection wait for "
                      f"connection.wait_closed()?")
        else:
            self.fail("the server sent a message nobody asked for")
        return client

    def next_event(self, timeout: float = 5):
        try:
            return self.websocket_events.get(timeout=timeout)
        except queue.Empty:
            self.fail(f"the websocket callback was not called within {timeout} seconds")

    def introduce(self, client, text: str = "hello") -> str:
        """Sends a message and returns the uuid the server gave the connection."""
        client.send(text)
        uuid, message = self.next_event()
        self.assertEqual(message, text)
        return uuid


class TestWebsocket(WebsocketTestCase):
    def test_a_client_can_connect_through_the_http_port_and_send_text(self):
        client = self.connect()
        client.send("hello server")
        uuid, message = self.next_event()
        self.assertEqual(message, "hello server")
        self.assertEqual(len(uuid), 32)

    def test_binary_messages_arrive_as_bytes(self):
        client = self.connect()
        client.send(b"\x00\x01\x02")
        self.assertEqual(self.next_event()[1], b"\x00\x01\x02")

    def test_the_server_can_send_messages_to_a_connected_client(self):
        client = self.connect()
        uuid = self.introduce(client)
        self.server.send_websocket_message(uuid, "hello client")
        self.assertEqual(client.recv(timeout=5), "hello client")

    def test_messages_arrive_in_the_order_they_were_sent(self):
        client = self.connect()
        uuid = self.introduce(client)
        for number in range(10):
            self.server.send_websocket_message(uuid, f"message {number}")
        self.assertEqual([client.recv(timeout=5) for _ in range(10)], [f"message {n}" for n in range(10)])

    def test_every_client_gets_only_its_own_messages(self):
        first, second = self.connect(), self.connect()
        first_uuid, second_uuid = self.introduce(first, "I am first"), self.introduce(second, "I am second")
        self.assertNotEqual(first_uuid, second_uuid)
        self.server.send_websocket_message(first_uuid, "for first")
        self.server.send_websocket_message(second_uuid, "for second")
        self.assertEqual(first.recv(timeout=5), "for first")
        self.assertEqual(second.recv(timeout=5), "for second")
        for client in (first, second):
            with self.assertRaises(TimeoutError):
                client.recv(timeout=0.3)

    def test_messages_to_an_unknown_connection_are_dropped(self):
        client = self.connect()
        self.introduce(client)
        self.server.send_websocket_message("0" * 32, "nobody home")  # must not raise
        with self.assertRaises(TimeoutError):
            client.recv(timeout=0.3)

    def test_closing_the_client_is_reported_to_the_callback_and_cleaned_up(self):
        client = self.connect()
        uuid = self.introduce(client)
        self.assertIn(uuid, Server.websocket_connections)
        client.close()
        self.assertEqual(self.next_event(), (uuid, None))
        self.assertTrue(self.wait_until(lambda: uuid not in Server.websocket_connections))
        self.assertNotIn(uuid, Server.websocket_message_queue)

    def test_a_closed_connection_no_longer_accepts_messages(self):
        client = self.connect()
        uuid = self.introduce(client)
        client.close()
        self.assertEqual(self.next_event(), (uuid, None))
        self.assertTrue(self.wait_until(lambda: uuid not in Server.websocket_connections))
        self.server.send_websocket_message(uuid, "too late")  # dropped with a warning, must not raise

    def test_http_requests_keep_working_while_a_websocket_is_open(self):
        Server.add_url_rule("/x", lambda data: "http works")
        client = self.connect()
        uuid = self.introduce(client)
        self.assertEqual(self.request("GET", "/x").text, "http works")
        self.server.send_websocket_message(uuid, "ws works")
        self.assertEqual(client.recv(timeout=5), "ws works")

    def test_the_upgrade_is_not_handled_by_the_http_rules(self):
        Server.add_url_rule("/ws", lambda data: "plain http")
        client = self.connect("/ws")
        self.introduce(client)
        self.assertEqual(self.request("GET", "/ws").text, "plain http")

    def test_several_clients_at_once(self):
        clients = [self.connect() for _ in range(5)]
        uuids = [self.introduce(client, f"client {number}") for number, client in enumerate(clients)]
        self.assertEqual(len(set(uuids)), 5)
        for number, uuid in enumerate(uuids):
            self.server.send_websocket_message(uuid, f"to {number}")
        self.assertEqual([client.recv(timeout=5) for client in clients], [f"to {n}" for n in range(5)])

    def test_stopping_the_server_sends_pending_messages_and_closes_the_connections(self):
        client = self.connect()
        uuid = self.introduce(client)
        self.server.send_websocket_message(uuid, "last words")
        self.server.stop()
        self.assertEqual(client.recv(timeout=5), "last words")
        with self.assertRaises(ConnectionClosedOK) as closed:
            client.recv(timeout=5)
        self.assertEqual(closed.exception.rcvd.reason, "Server closed")
        self.assertEqual(self.next_event(), (uuid, None))


class TestWebsocketEcho(WebsocketTestCase):
    def on_websocket(self, uuid, message):
        super().on_websocket(uuid, message)
        if message is not None:
            self.server.send_websocket_message(uuid, f"echo: {message}")

    def test_a_reply_sent_from_inside_the_callback_reaches_the_client(self):
        client = self.connect()
        client.send("ping")
        self.assertEqual(client.recv(timeout=5), "echo: ping")
        client.send("pong")
        self.assertEqual(client.recv(timeout=5), "echo: pong")

    def test_a_burst_of_messages_is_answered_in_order(self):
        client = self.connect()
        for number in range(10):
            client.send(f"m{number}")
        self.assertEqual([client.recv(timeout=5) for _ in range(10)], [f"echo: m{n}" for n in range(10)])


class TestWebsocketDisabled(RunningServerTestCase):
    def test_a_websocket_upgrade_is_closed_with_a_reason(self):
        client = connect(f"ws://127.0.0.1:{self.port}/ws", open_timeout=5, close_timeout=5, proxy=None)
        self.addCleanup(client.close)
        with self.assertRaises(ConnectionClosed) as closed:
            client.recv(timeout=5)
        self.assertEqual(closed.exception.rcvd.reason, "Websocket server is disabled")

    def test_http_keeps_working(self):
        Server.add_url_rule("/x", lambda data: "ok")
        self.assertEqual(self.request("GET", "/x").text, "ok")


if __name__ == "__main__":
    unittest.main()