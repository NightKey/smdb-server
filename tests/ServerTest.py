"""Tests for Server (and the deprecated HTMLServer wrapper).

Most tests use fakes and run instantly. The classes at the bottom start the
server on 127.0.0.1 with an OS-assigned port and talk to it over a real socket.

Tests marked ``@unittest.expectedFailure`` describe behaviour the code is
meant to have but currently doesn't. Remove the decorator once the bug is
fixed: an "unexpected success" tells you the fix works.

Adjust the import below if your package layout differs.
"""
import asyncio
import io
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from queue import Full, Queue
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, call, patch
from uuid import uuid4

from websockets import ConnectionClosedError, ConnectionClosedOK

from smdb_web_server import Server, Protocol, TEMPLATES, STATIC, get_rules, put_rules, post_rules, UrlData
from smdb_logger import Logger, LEVEL

SERVER_MODULE = sys.modules[Server.__module__]
OPTION_TEMPLATE = '<option value="{{VALUE}}"{{SELECTED}}>{{VALUE}}</option>'


# --------------------------------------------------------------------------- helpers

class FakeWebsocket:
    """Stands in for websockets' ServerConnection."""

    def __init__(self, messages=(), error: Optional[BaseException] = None, remote_address=("127.0.0.1", 40000)):
        self.messages = list(messages)
        self.error = error
        self.remote_address = remote_address
        self.send = AsyncMock(name="send")
        self.close = AsyncMock(name="close")
        self.wait_closed = AsyncMock(name="wait_closed")

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for message in self.messages:
            yield message
        if self.error is not None:
            raise self.error


class ClosingFakeWebsocket(FakeWebsocket):
    """Like a real connection: closing it ends the `async for` loop with ConnectionClosedOK."""

    def __init__(self):
        super().__init__()
        self._closed = asyncio.Event()
        self.close = AsyncMock(name="close", side_effect=self._close)

    async def _close(self, **kwargs) -> None:
        self._closed.set()
        await asyncio.sleep(0)  # let the task that is waiting for messages run

    async def _iterate(self):
        await self._closed.wait()
        raise ConnectionClosedOK(None, None)
        yield  # makes this an async generator


class ServerTestCase(unittest.IsolatedAsyncioTestCase):
    @property
    def use_websockets(self) -> bool:
        return False

    def websocket_callback(self, _, __) -> None:
        pass

    def setUp(self) -> None:
        # Rule tables, templates and the websocket bookkeeping are module- or
        # class-level state shared by every Server, so isolate each test.
        for state in (get_rules, put_rules, post_rules, TEMPLATES, STATIC,
                      Server.websocket_connections, Server.websocket_message_queue):
            patcher = patch.dict(state, {}, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Fresh lock: a test that crashes while holding the class-level lock
        # must not deadlock the tests after it.
        patcher = patch.object(Server, "websocket_connections_lock", threading.Lock())
        patcher.start()
        self.addCleanup(patcher.stop)
        # Fresh event: stop() waits for it, so one that a test leaves cleared (a watchdog that
        # never finished) must not make stop() wait in the tests after it. Server() sets it.
        patcher = patch.object(Server, "websocket_finished", threading.Event())
        patcher.start()
        self.addCleanup(patcher.stop)
        # Log into buffers instead of the console. Everything the server logs
        # can be read back with self.log_out.getvalue() / self.log_err.getvalue().
        self.log_out, self.log_err = io.StringIO(), io.StringIO()
        self.logger = Logger(level=LEVEL.TRACE, out=self.log_out, err=self.log_err)
        self.server = Server("127.0.0.1", 0, logger=self.logger, enable_websocket_server=self.use_websockets, websocket_callback=self.websocket_callback) if self.use_websockets else Server("127.0.0.1", 0, logger=self.logger)


# --------------------------------------------------------------------------- construction

class TestConstruction(ServerTestCase):
    async def test_stores_configuration(self):
        server = Server("0.0.0.0", 8080, root_path="/srv", logger=self.logger, title="My Site",
                        disable_cache=True, response_charset="ISO-8859-1", forward_exception_message=True)
        self.assertEqual((server.host, server.port), ("0.0.0.0", 8080))
        self.assertEqual(server.pageTitle, "My Site")
        self.assertTrue(server.disable_cache)
        self.assertTrue(server.forward_exception_message)
        self.assertEqual(server.cwd, "/srv")
        self.assertEqual(server.charset, "ISO-8859-1")
        self.assertIs(server.logger, self.logger)

    async def test_defaults(self):
        server = Server("127.0.0.1", 8080)
        self.assertEqual(server.pageTitle, "HTML Server")
        self.assertFalse(server.disable_cache)
        self.assertFalse(server.forward_exception_message)
        self.assertFalse(server.enable_websocket_server)
        self.assertFalse(server.close_event.is_set())
        self.assertIsNone(server.server)
        self.assertIsNone(server.server_task)
        self.assertTrue(server.address_filter("203.0.113.1"))

    async def test_default_websocket_callback_is_none(self):
        self.assertIsNone(self.server.websocket_callback)

    @staticmethod
    def logged_levels(try_log) -> list:
        return [entry.kwargs.get("level") for entry in try_log.call_args_list]

    async def test_websockets_with_a_callback_are_enabled(self):
        callback = MagicMock()
        with patch.object(Server, "try_log") as try_log:
            server = Server("127.0.0.1", 0, enable_websocket_server=True, websocket_callback=callback)
        self.assertTrue(server.enable_websocket_server)
        self.assertIs(server.websocket_callback, callback)
        self.assertNotIn(LEVEL.ERROR, self.logged_levels(try_log))
        self.assertNotIn(LEVEL.WARNING, self.logged_levels(try_log))

    async def test_enabling_websockets_without_a_callback_disables_them_and_logs_an_error(self):
        with patch.object(Server, "try_log") as try_log:
            server = Server("127.0.0.1", 0, enable_websocket_server=True)
        self.assertFalse(server.enable_websocket_server)
        self.assertIsNone(server.websocket_callback)
        self.assertIn(LEVEL.ERROR, self.logged_levels(try_log))

    async def test_a_callback_without_enabling_websockets_is_dropped_and_logs_a_warning(self):
        with patch.object(Server, "try_log") as try_log:
            server = Server("127.0.0.1", 0, websocket_callback=MagicMock())
        self.assertFalse(server.enable_websocket_server)
        self.assertIsNone(server.websocket_callback)
        self.assertIn(LEVEL.WARNING, self.logged_levels(try_log))

    async def test_html_server_is_deprecated(self):
        html_server_cls = getattr(SERVER_MODULE, "HTMLServer")
        with self.assertWarns(DeprecationWarning):
            html_server_cls("127.0.0.1", 0)

    async def test_html_server_disables_websockets(self):
        html_server_cls = getattr(SERVER_MODULE, "HTMLServer")
        with self.assertWarns(DeprecationWarning):
            server = html_server_cls("127.0.0.1", 0, title="Old")
        self.assertFalse(server.enable_websocket_server)
        self.assertEqual(server.pageTitle, "Old")
        self.assertIsInstance(server, Server)


# --------------------------------------------------------------------------- URL rules

class TestUrlRules(ServerTestCase):

    @Protocol.Post
    def post_none_handler(self, data: UrlData) -> None:
        return None

    async def test_default_protocol_is_get(self):
        callback = lambda data: "x"
        Server.add_url_rule("/a", callback)
        self.assertEqual(get_rules["/a"], (callback, False))
        self.assertEqual(put_rules, {})
        self.assertEqual(post_rules, {})

    async def test_put_and_post_rules_go_to_their_own_tables(self):
        put_cb, post_cb = lambda data: None, lambda data: None
        Server.add_url_rule("/p", put_cb, Protocol.Put)
        Server.add_url_rule("/q", post_cb, Protocol.Post)
        self.assertEqual(put_rules["/p"], (put_cb, False))
        self.assertEqual(post_rules["/q"], (post_cb, False))
        self.assertEqual(get_rules, {})

    async def test_protocol_decorator_works(self):
        Server.add_url_rule("/qd", self.post_none_handler)
        self.assertEqual(post_rules["/qd"], (self.post_none_handler, False))
        self.assertEqual(get_rules, {})
        self.assertEqual(put_rules, {})

    async def test_the_protocol_decorators_return_the_function_unchanged(self):
        def handler(data):
            return "x"
        for protocol in (Protocol.Get, Protocol.Put, Protocol.Post):
            with self.subTest(protocol=protocol):
                self.assertIs(protocol(handler), handler)
                self.assertIs(handler.protocol, protocol)

    async def test_decorated_handlers_go_to_the_table_of_their_protocol(self):
        @Protocol.Get
        def get_handler(data):
            return "get"

        @Protocol.Put
        def put_handler(data):
            return "put"

        @Protocol.Post
        def post_handler(data):
            return "post"
        for rule, handler in (("/g", get_handler), ("/p", put_handler), ("/q", post_handler)):
            Server.add_url_rule(rule, handler)
        self.assertEqual(get_rules, {"/g": (get_handler, False)})
        self.assertEqual(put_rules, {"/p": (put_handler, False)})
        self.assertEqual(post_rules, {"/q": (post_handler, False)})

    async def test_an_explicit_protocol_wins_over_the_decorator(self):
        Server.add_url_rule("/qd", self.post_none_handler, Protocol.Put)
        self.assertEqual(put_rules["/qd"], (self.post_none_handler, False))
        self.assertEqual(post_rules, {})

    async def test_the_url_rule_decorator_uses_the_protocol_of_a_decorated_handler(self):
        @Server.as_url_rule("/stacked")
        @Protocol.Post
        def stacked(data):
            return "x"
        self.assertEqual(post_rules["/stacked"], (stacked, False))
        self.assertEqual(get_rules, {})

    async def test_disable_cache_flag_is_stored_with_the_callback(self):
        callback = lambda data: "x"
        Server.add_url_rule("/a", callback, disable_cache=True)
        self.assertEqual(get_rules["/a"], (callback, True))

    async def test_rules_can_be_added_through_an_instance(self):
        callback = lambda data: "x"
        self.server.add_url_rule("/inst", callback)
        self.assertIn("/inst", get_rules)

    async def test_adding_a_rule_again_replaces_the_old_one(self):
        first, second = lambda data: "1", lambda data: "2"
        Server.add_url_rule("/a", first)
        Server.add_url_rule("/a", second)
        self.assertEqual(get_rules["/a"][0], second)

    async def test_decorator_registers_under_the_given_rule(self):
        def handler(data):
            return "x"
        Server.as_url_rule("/decorated", Protocol.Post, True)(handler)
        self.assertEqual(post_rules["/decorated"], (handler, True))

    async def test_decorator_without_rule_uses_the_function_name(self):
        # Documents current behaviour: the key is "handler", with no leading "/".
        def handler(data):
            return "x"
        Server.as_url_rule()(handler)
        self.assertIn("handler", get_rules)

    async def test_decorator_returns_the_original_function(self):
        def handler(data):
            return "x"
        decorated = Server.as_url_rule("/decorated")(handler)
        self.assertIs(decorated, handler)


# --------------------------------------------------------------------------- templates

class TestRenderTemplateList(ServerTestCase):
    def render(self, values, template=OPTION_TEMPLATE):
        TEMPLATES["selector"] = template
        return Server.render_template_list("selector", values)

    async def test_renders_options_with_disabled_placeholder_first(self):
        self.assertEqual(self.render(["a", "b"]), "\n".join([
            "<option disabled selected value></option>",
            '<option value="a">a</option>',
            '<option value="b">b</option>',
        ]))

    async def test_value_marked_true_is_selected_and_placeholder_is_not(self):
        self.assertEqual(self.render(["a", "b|True", "c|False"]), "\n".join([
            "<option disabled value></option>",
            '<option value="a">a</option>',
            '<option value="b" selected>b</option>',
            '<option value="c">c</option>',
        ]))

    async def test_only_exact_true_selects(self):
        output = self.render(["a|true", "b|yes"])
        self.assertNotIn(" selected>a", output)
        self.assertNotIn(" selected>b", output)
        self.assertIn("<option disabled selected value></option>", output)

    async def test_empty_list_gives_just_the_placeholder(self):
        self.assertEqual(self.render([]), "<option disabled selected value></option>")

    async def test_non_option_templates_get_no_placeholder(self):
        self.assertEqual(self.render(["a", "b|True"], "<li>{{VALUE}}{{SELECTED}}</li>"),
                         "<li>a</li>\n<li>b selected</li>")

    async def test_non_option_template_with_empty_list_is_empty(self):
        self.assertEqual(self.render([], "<li>{{VALUE}}</li>"), "")


class TestRenderTemplateFile(ServerTestCase):
    async def test_replaces_string_placeholders(self):
        TEMPLATES["index"] = "<h1>{{ title }}</h1><p>{{ body }}</p>"
        self.assertEqual(self.server.render_template_file("index", title="Hi", body="there"),
                         "<h1>Hi</h1><p>there</p>")

    async def test_html_extension_in_the_name_is_ignored(self):
        TEMPLATES["index"] = "<h1>{{ title }}</h1>"
        self.assertEqual(self.server.render_template_file("index.html", title="Hi"), "<h1>Hi</h1>")

    async def test_list_placeholders_are_rendered_with_the_list_template(self):
        TEMPLATES["selector"] = OPTION_TEMPLATE
        TEMPLATES["page"] = "<select>{{[ selector ]}}</select>"
        output = self.server.render_template_file("page", selector=["a|True", "b"])
        self.assertIn('<option value="a" selected>a</option>', output)
        self.assertIn('<option value="b">b</option>', output)
        self.assertNotIn("{{[", output)

    async def test_values_of_other_types_are_ignored(self):
        TEMPLATES["page"] = "<p>{{ n }}</p>"
        self.assertEqual(self.server.render_template_file("page", n=5), "<p>{{ n }}</p>")

    async def test_unused_placeholders_are_left_alone(self):
        TEMPLATES["page"] = "<p>{{ a }} {{ b }}</p>"
        self.assertEqual(self.server.render_template_file("page", a="x"), "<p>x {{ b }}</p>")

    async def test_path_templates_are_read_from_disk_relative_to_root(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "page.html").write_text("<p>{{ greeting }}</p>", encoding="utf-8")
            server = Server("127.0.0.1", 0, root_path=root, logger=self.logger)
            TEMPLATES["page"] = "PATH|page.html"
            self.assertEqual(server.render_template_file("page", greeting="héllo"), "<p>héllo</p>")


class TestRenderStaticFile(ServerTestCase):
    async def test_delegates_to_base_with_the_static_table(self):
        with patch.object(self.server, "_render_static_file", return_value="body{}") as render:
            self.assertEqual(self.server.render_static_file("style.css"), "body{}")
        render.assert_called_once_with(name="style.css", STATIC=STATIC)


# --------------------------------------------------------------------------- handle_client

class TestHandleClient(ServerTestCase):
    @staticmethod
    def connection(ip="192.168.1.10", port=4242):
        reader, writer = MagicMock(name="reader"), MagicMock(name="writer")
        writer.get_extra_info.return_value = (ip, port)
        return reader, writer

    async def test_accepted_client_gets_a_request_handler(self):
        server = Server("127.0.0.1", 0, root_path="/srv", logger=self.logger, title="T", disable_cache=True,
                        response_charset="UTF-8", forward_exception_message=True)
        reader, writer = self.connection()
        with patch.object(SERVER_MODULE, "HTTPRequestHandler") as handler_cls:
            handler_cls.return_value.handle_request = AsyncMock()
            await server.handle_client(reader, writer)
        kwargs = handler_cls.call_args.kwargs
        self.assertIs(kwargs["reader"], reader)
        self.assertIs(kwargs["writer"], writer)
        self.assertEqual(kwargs["source_address"], "192.168.1.10")
        self.assertEqual(kwargs["source_port"], 4242)
        self.assertEqual(kwargs["page_title"], "T")
        self.assertEqual(kwargs["cwd"], "/srv")
        self.assertEqual(kwargs["charset"], "UTF-8")
        self.assertTrue(kwargs["disable_cache"])
        self.assertTrue(kwargs["forward_exception_message"])
        self.assertIs(kwargs["logger"], self.logger)
        handler_cls.return_value.handle_request.assert_awaited_once()
        writer.close.assert_not_called()

    async def test_client_rejected_by_address_filter_is_closed_without_handler(self):
        server = Server("127.0.0.1", 0, logger=self.logger, address_filter=lambda ip: ip.startswith("10."))
        reader, writer = self.connection(ip="192.168.1.10")
        with patch.object(SERVER_MODULE, "HTTPRequestHandler") as handler_cls:
            await server.handle_client(reader, writer)
        writer.close.assert_called_once()
        handler_cls.assert_not_called()

    async def test_address_filter_receives_only_the_ip(self):
        seen = []
        server = Server("127.0.0.1", 0, logger=self.logger, address_filter=lambda ip: seen.append(ip) or False)
        await server.handle_client(*self.connection(ip="10.1.2.3", port=999))
        self.assertEqual(seen, ["10.1.2.3"])

    async def test_nothing_happens_once_the_server_is_closing(self):
        self.server.close_event.set()
        reader, writer = self.connection()
        with patch.object(SERVER_MODULE, "HTTPRequestHandler") as handler_cls:
            await self.server.handle_client(reader, writer)
        handler_cls.assert_not_called()
        writer.get_extra_info.assert_not_called()

    async def test_websocket_connections_are_wired_to_add_connection(self):
        # Always passed, even with websockets disabled: add_connection itself
        # then closes the connection (see TestHandleConnection).
        with patch.object(SERVER_MODULE, "HTTPRequestHandler") as handler_cls:
            handler_cls.return_value.handle_request = AsyncMock()
            await self.server.handle_client(*self.connection())
        self.assertEqual(handler_cls.call_args.kwargs.get("add_connection_callback"), self.server.add_connection)


# --------------------------------------------------------------------------- websocket connections

class TestHandleConnection(ServerTestCase):
    @property
    def use_websockets(self) -> bool:
        return True

    def register(self, websocket: FakeWebsocket) -> str:
        # add_connection registers a connection together with its message queue,
        # and handle_connection removes both when the connection ends.
        uuid = uuid4().hex
        Server.websocket_connections[uuid] = websocket
        Server.websocket_message_queue[uuid] = Queue(15)
        return uuid

    async def test_messages_are_passed_to_the_callback_in_order(self):
        callback = MagicMock()
        server = Server("127.0.0.1", 0, logger=self.logger, enable_websocket_server=True, websocket_callback=callback)
        uuid = self.register(FakeWebsocket(["one", "two", b"three"]))
        await server.handle_connection(uuid)
        self.assertEqual([call(uuid, "one"), call(uuid, "two"), call(uuid, b"three"), call(uuid, None)], callback.call_args_list)

    async def test_connection_is_removed_when_the_peer_finishes(self):
        uuid = self.register(FakeWebsocket(["x"]))
        await self.server.handle_connection(uuid)
        self.assertNotIn(uuid, Server.websocket_connections)

    async def test_clean_close_is_handled_and_connection_removed(self):
        callback = MagicMock()
        server = Server("127.0.0.1", 0, logger=self.logger, enable_websocket_server=True, websocket_callback=callback)
        uuid = self.register(FakeWebsocket(["last"], error=ConnectionClosedOK(None, None)))
        await server.handle_connection(uuid)
        self.assertEqual(2, callback.call_count)  # 1st for hi, 2nd for None
        self.assertEqual("last", callback.call_args_list[0].args[1])
        self.assertEqual(uuid, callback.call_args_list[0].args[0])
        self.assertIsNone(callback.call_args_list[1].args[1])
        self.assertEqual(uuid, callback.call_args_list[1].args[0])
        self.assertNotIn(uuid, Server.websocket_connections)

    async def test_error_close_is_handled_and_connection_removed(self):
        uuid = self.register(FakeWebsocket(["x"], error=ConnectionClosedError(None, None)))
        await self.server.handle_connection(uuid)
        self.assertNotIn(uuid, Server.websocket_connections)

    async def test_connection_is_removed_even_if_the_callback_raises(self):
        def callback(uuid, message):
            raise RuntimeError("callback failed")
        server = Server("127.0.0.1", 0, logger=self.logger, enable_websocket_server=True, websocket_callback=callback)
        uuid = self.register(FakeWebsocket(["x"]))
        try:
            await server.handle_connection(uuid)
        except RuntimeError:
            pass
        self.assertNotIn(uuid, Server.websocket_connections)

    async def test_connection_lock_is_released_afterwards(self):
        uuid = self.register(FakeWebsocket(["x"]))
        await self.server.handle_connection(uuid)
        self.assertFalse(Server.websocket_connections_lock.locked())

    async def test_message_queue_is_removed_when_the_connection_ends(self):
        uuid = self.register(FakeWebsocket(["x"]))
        other = self.register(FakeWebsocket())
        await self.server.handle_connection(uuid)
        self.assertNotIn(uuid, Server.websocket_message_queue)
        self.assertIn(other, Server.websocket_message_queue)

    async def test_other_connections_are_left_alone(self):
        keep = self.register(FakeWebsocket(["x"]))
        done = self.register(FakeWebsocket([]))
        await self.server.handle_connection(done)
        self.assertIn(keep, Server.websocket_connections)

    async def test_add_connection_registers_and_serves_the_connection(self):
        callback = MagicMock()
        server = Server("127.0.0.1", 0, logger=self.logger, enable_websocket_server=True, websocket_callback=callback)
        websocket = FakeWebsocket(["hi"])
        await server.add_connection(websocket)
        for _ in range(100):
            if callback.call_count >= 2:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(2, callback.call_count)  # 1st for "hi", 2nd for None
        self.assertEqual("hi", callback.call_args_list[0].args[1])
        self.assertIsNone(callback.call_args_list[1].args[1])

    async def test_add_connection_registers_the_connection_with_an_empty_queue(self):
        server = Server("127.0.0.1", 0, logger=self.logger, enable_websocket_server=True, websocket_callback=MagicMock())
        websocket = ClosingFakeWebsocket()
        await server.add_connection(websocket)
        (uuid,) = Server.websocket_connections
        self.assertIs(Server.websocket_connections[uuid], websocket)
        queue = Server.websocket_message_queue[uuid]
        self.assertEqual((queue.maxsize, queue.qsize()), (15, 0))
        await websocket.close()  # lets handle_connection finish, so no task is left pending

    async def test_a_connection_added_by_add_connection_is_cleaned_up_when_it_ends(self):
        # The connection never had a message sent to it, which used to make
        # handle_connection fail on `del self.websocket_message_queue[uuid]`.
        callback = MagicMock()
        server = Server("127.0.0.1", 0, logger=self.logger, enable_websocket_server=True, websocket_callback=callback)
        websocket = ClosingFakeWebsocket()
        await server.add_connection(websocket)
        (uuid,) = Server.websocket_connections
        await websocket.close()
        for _ in range(100):
            if callback.called:
                break
            await asyncio.sleep(0.01)
        self.assertEqual([call(uuid, None)], callback.call_args_list)
        self.assertEqual(Server.websocket_connections, {})
        self.assertEqual(Server.websocket_message_queue, {})
        self.assertFalse(Server.websocket_connections_lock.locked())


class TestWebsocketsDisabled(ServerTestCase):
    # use_websockets is False: the server has no callback and websockets are off.

    async def test_add_connection_closes_the_connection_and_does_not_track_it(self):
        websocket = FakeWebsocket(["hi"])
        await self.server.add_connection(websocket)
        websocket.close.assert_awaited_once_with(reason="Websocket server is disabled")
        self.assertEqual(Server.websocket_connections, {})

    async def test_handle_connection_refuses_to_run_without_a_callback(self):
        uuid = uuid4().hex
        Server.websocket_connections[uuid] = FakeWebsocket(["hi"])
        with self.assertRaises(ValueError):
            await self.server.handle_connection(uuid)

    async def test_watchdog_refuses_to_run_without_a_callback(self):
        with self.assertRaises(ValueError):
            await self.server.websocket_watchdog()
        self.assertTrue(Server.websocket_finished.is_set(), "the watchdog refused to start, so nothing is unfinished")


class TestSendWebsocketMessage(ServerTestCase):
    @property
    def use_websockets(self) -> bool:
        return True

    async def connect(self) -> str:
        """Registers a connection the way the server does: with add_connection."""
        websocket = ClosingFakeWebsocket()
        await self.server.add_connection(websocket)
        self.addAsyncCleanup(websocket.close)  # ends its handle_connection task
        return next(uuid for uuid, known in Server.websocket_connections.items() if known is websocket)

    @staticmethod
    def drain(queue: Queue) -> list:
        items = []
        while not queue.empty():
            items.append(queue.get_nowait())
        return items

    async def test_message_for_a_known_connection_is_queued(self):
        uuid = await self.connect()
        self.server.send_websocket_message(uuid, "hello")
        self.assertEqual(self.drain(Server.websocket_message_queue[uuid]), ["hello"])

    async def test_message_for_an_unknown_connection_is_dropped(self):
        self.server.send_websocket_message(uuid4().hex, "hello")
        self.assertEqual(Server.websocket_message_queue, {})

    async def test_messages_for_one_connection_keep_their_order(self):
        uuid = await self.connect()
        for message in ("a", "b", "c"):
            self.server.send_websocket_message(uuid, message)
        self.assertEqual(self.drain(Server.websocket_message_queue[uuid]), ["a", "b", "c"])

    async def test_every_connection_has_its_own_queue(self):
        first, second = await self.connect(), await self.connect()
        self.server.send_websocket_message(first, "for first")
        self.server.send_websocket_message(second, "for second")
        self.assertEqual(self.drain(Server.websocket_message_queue[first]), ["for first"])
        self.assertEqual(self.drain(Server.websocket_message_queue[second]), ["for second"])

    async def test_all_messages_of_a_connection_go_into_the_same_queue(self):
        uuid = await self.connect()
        queue = Server.websocket_message_queue[uuid]
        self.server.send_websocket_message(uuid, "one")
        self.server.send_websocket_message(uuid, "two")
        self.assertIs(Server.websocket_message_queue[uuid], queue)

    async def test_a_second_message_does_not_wait_for_the_first_to_be_sent(self):
        uuid = await self.connect()
        sender = threading.Thread(
            target=lambda: [self.server.send_websocket_message(uuid, m) for m in ("one", "two")], daemon=True)
        sender.start()
        await asyncio.to_thread(sender.join, 2)
        self.assertFalse(sender.is_alive(), "send_websocket_message blocked")

    async def test_a_connection_can_have_fifteen_messages_pending(self):
        uuid = await self.connect()
        for number in range(15):
            self.server.send_websocket_message(uuid, str(number))
        queue = Server.websocket_message_queue[uuid]
        self.assertEqual(queue.maxsize, 15)
        self.assertEqual(queue.qsize(), 15)

    async def test_the_sixteenth_pending_message_is_rejected_instead_of_blocking(self):
        uuid = await self.connect()
        for number in range(15):
            self.server.send_websocket_message(uuid, str(number))
        with self.assertRaises(Full):
            self.server.send_websocket_message(uuid, "overflow")
        # nothing was lost or reordered
        self.assertEqual(self.drain(Server.websocket_message_queue[uuid]), [str(n) for n in range(15)])

    async def test_there_is_room_again_once_a_message_was_taken_from_the_queue(self):
        uuid = await self.connect()
        for number in range(15):
            self.server.send_websocket_message(uuid, str(number))
        Server.websocket_message_queue[uuid].get_nowait()  # what the watchdog does after sending one
        self.server.send_websocket_message(uuid, "fits now")  # must not raise

    async def test_a_full_queue_does_not_affect_other_connections(self):
        full, other = await self.connect(), await self.connect()
        for number in range(15):
            self.server.send_websocket_message(full, str(number))
        self.server.send_websocket_message(other, "fine")  # must not raise

    async def test_the_connections_lock_is_always_released(self):
        uuid = await self.connect()
        self.server.send_websocket_message(uuid, "hello")
        self.assertFalse(Server.websocket_connections_lock.locked(), "after a normal send")
        self.server.send_websocket_message(uuid4().hex, "hello")
        self.assertFalse(Server.websocket_connections_lock.locked(), "after a message for an unknown connection")
        for number in range(14):
            self.server.send_websocket_message(uuid, str(number))
        with self.assertRaises(Full):
            self.server.send_websocket_message(uuid, "overflow")
        self.assertFalse(Server.websocket_connections_lock.locked(), "after queue.Full")

    async def test_message_for_a_connection_that_ends_while_the_call_waits_is_dropped_quietly(self):
        uuid = uuid4().hex
        Server.websocket_connections[uuid] = FakeWebsocket()
        Server.websocket_message_queue[uuid] = Queue(15)
        errors = []

        def send():
            try:
                self.server.send_websocket_message(uuid, "too late")
            except BaseException as error:
                errors.append(error)

        Server.websocket_connections_lock.acquire()  # handle_connection is removing the connection
        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        await asyncio.to_thread(sender.join, 0.3)
        self.assertTrue(sender.is_alive(), "expected the call to wait for the lock")
        del Server.websocket_connections[uuid]
        del Server.websocket_message_queue[uuid]
        Server.websocket_connections_lock.release()
        await asyncio.to_thread(sender.join, 2)
        self.assertFalse(sender.is_alive(), "the call never finished")
        self.assertEqual(errors, [])


class TestWebsocketWatchdog(ServerTestCase):
    # The watchdog raises ValueError without a websocket callback, so these
    # tests need a server with websockets enabled.
    @property
    def use_websockets(self) -> bool:
        return True

    def setUp(self) -> None:
        self.callback = MagicMock(name="websocket_callback")
        super().setUp()

    def websocket_callback(self, uuid, message) -> None:
        self.callback(uuid, message)

    async def run_one_iteration(self, server: Optional[Server] = None) -> None:
        """Runs the watchdog loop once: the patched sleep stops it."""
        server = server or self.server

        async def stop_after_first_sleep(_delay):
            server.close_event.set()

        with patch.object(SERVER_MODULE.asyncio, "sleep", stop_after_first_sleep):
            await asyncio.wait_for(server.websocket_watchdog(), timeout=5)

    async def test_heartbeat_is_logged_every_iteration(self):
        # Patched on the class: Logger.heartbeat is read-only on instances.
        with patch.object(Logger, "heartbeat") as heartbeat:
            await self.run_one_iteration()
        heartbeat.assert_called_with(".")

    async def test_works_without_a_logger(self):
        server = Server("127.0.0.1", 0, enable_websocket_server=True, websocket_callback=lambda _, __: None)
        await self.run_one_iteration(server)

    async def test_nothing_is_sent_when_the_queue_is_empty(self):
        websocket = FakeWebsocket()
        Server.websocket_connections[uuid4().hex] = websocket
        await self.run_one_iteration()
        websocket.send.assert_not_awaited()

    async def test_the_finished_flag_is_cleared_while_the_watchdog_runs_and_set_afterwards(self):
        seen = []

        async def stop_after_first_sleep(_delay):
            seen.append(Server.websocket_finished.is_set())
            self.server.close_event.set()

        self.assertTrue(Server.websocket_finished.is_set())
        with patch.object(SERVER_MODULE.asyncio, "sleep", stop_after_first_sleep):
            await asyncio.wait_for(self.server.websocket_watchdog(), timeout=5)
        self.assertEqual([False], seen)
        self.assertTrue(Server.websocket_finished.is_set())

    async def test_cancelling_the_watchdog_still_flushes_and_closes_and_sets_the_finished_flag(self):
        uuid, websocket = self.connect()
        task = asyncio.create_task(self.server.websocket_watchdog())
        for _ in range(3):
            await asyncio.sleep(0)  # it has started and waits for its next round
        self.assertFalse(Server.websocket_finished.is_set())
        self.server.send_websocket_message(uuid, "last words")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        websocket.send.assert_awaited_once_with("last words")
        websocket.close.assert_awaited_once_with(reason="Server closed")
        self.assertTrue(Server.websocket_finished.is_set())

    async def test_the_finished_flag_is_set_even_if_closing_a_connection_fails(self):
        uuid, websocket = self.connect()
        websocket.close.side_effect = RuntimeError("could not close")
        with patch.object(self.server, "try_log") as try_log:
            await self.run_one_iteration()  # must not raise
        self.assertTrue(Server.websocket_finished.is_set())
        self.assertIn(LEVEL.ERROR, self.logged_levels(try_log))

    async def test_one_connection_failing_to_close_does_not_stop_the_others_from_closing(self):
        (first, first_ws), (second, second_ws) = self.connect(), self.connect()
        first_ws.close.side_effect = RuntimeError("could not close")
        with patch.object(self.server, "try_log") as try_log:
            await self.run_one_iteration()
        second_ws.close.assert_awaited_once_with(reason="Server closed")
        self.assertIn(LEVEL.ERROR, self.logged_levels(try_log))
        self.assertTrue(Server.websocket_finished.is_set())

    async def test_all_connections_are_closed_on_shutdown(self):
        sockets = {uuid4().hex: FakeWebsocket(), uuid4().hex: FakeWebsocket()}
        Server.websocket_connections.update(sockets)
        await self.run_one_iteration()
        for websocket in sockets.values():
            websocket.close.assert_awaited_once_with(reason="Server closed")

    async def test_does_not_start_when_the_server_is_already_closed(self):
        self.server.close_event.set()
        websocket = FakeWebsocket()
        Server.websocket_connections[uuid4().hex] = websocket
        await asyncio.wait_for(self.server.websocket_watchdog(), timeout=5)
        websocket.close.assert_awaited_once()

    async def test_locks_are_released_after_an_idle_iteration(self):
        await self.run_one_iteration()
        self.assertFalse(Server.websocket_connections_lock.locked())

    def connect(self) -> tuple:
        # add_connection registers a connection together with its message queue.
        uuid, websocket = uuid4().hex, FakeWebsocket()
        Server.websocket_connections[uuid] = websocket
        Server.websocket_message_queue[uuid] = Queue(15)
        return uuid, websocket

    async def test_queued_message_is_sent_to_its_connection(self):
        uuid, websocket = self.connect()
        self.server.send_websocket_message(uuid, "hello")
        await self.run_one_iteration()
        websocket.send.assert_awaited_once_with("hello")

    async def test_queue_is_empty_once_its_messages_are_sent(self):
        uuid, websocket = self.connect()
        self.server.send_websocket_message(uuid, "hello")
        await self.run_one_iteration()
        self.assertTrue(Server.websocket_message_queue[uuid].empty())

    async def test_messages_are_sent_in_the_order_they_were_queued(self):
        uuid, websocket = self.connect()
        for message in ("a", "b", "c"):
            self.server.send_websocket_message(uuid, message)
        await self.run_one_iteration()
        self.assertEqual([call("a"), call("b"), call("c")], websocket.send.await_args_list)

    async def test_messages_go_to_their_own_connection(self):
        (first, first_ws), (second, second_ws) = self.connect(), self.connect()
        self.server.send_websocket_message(first, "for first")
        self.server.send_websocket_message(second, "for second")
        await self.run_one_iteration()
        first_ws.send.assert_awaited_once_with("for first")
        second_ws.send.assert_awaited_once_with("for second")

    async def test_pending_messages_are_sent_before_connections_close_on_shutdown(self):
        uuid, websocket = self.connect()
        self.server.send_websocket_message(uuid, "goodbye")
        events = []
        websocket.send.side_effect = lambda message: events.append(("send", message))
        websocket.close.side_effect = lambda **kwargs: events.append(("close", kwargs["reason"]))
        self.server.close_event.set()  # skip the loop body, go straight to the shutdown branch
        await asyncio.wait_for(self.server.websocket_watchdog(), timeout=5)
        self.assertEqual([("send", "goodbye"), ("close", "Server closed")], events)

    @staticmethod
    def logged_levels(try_log) -> list:
        return [entry.kwargs.get("level") for entry in try_log.call_args_list]

    async def test_message_queued_for_a_connection_that_is_gone_is_dropped_and_logged(self):
        queue = Queue(15)
        queue.put("too late")
        Server.websocket_message_queue[uuid4().hex] = queue  # no connection with this uuid
        with patch.object(self.server, "try_log") as try_log:
            await self.run_one_iteration()
        self.assertIn(LEVEL.ERROR, self.logged_levels(try_log))

    async def test_connections_lock_is_released_when_sending_fails(self):
        uuid, websocket = self.connect()
        websocket.send.side_effect = RuntimeError("something went wrong")
        self.server.send_websocket_message(uuid, "hello")
        await self.run_one_iteration()
        self.assertFalse(Server.websocket_connections_lock.locked())

    async def test_a_failing_send_is_logged_and_the_next_message_is_still_sent(self):
        uuid, websocket = self.connect()
        websocket.send.side_effect = [RuntimeError("something went wrong"), None]
        self.server.send_websocket_message(uuid, "first")
        self.server.send_websocket_message(uuid, "second")
        with patch.object(self.server, "try_log") as try_log:
            await self.run_one_iteration()
        self.assertEqual([call("first"), call("second")], websocket.send.await_args_list)
        self.assertIn(LEVEL.ERROR, self.logged_levels(try_log))

    async def test_a_connection_closing_during_sending_does_not_stop_messages_to_other_connections(self):
        for error in (ConnectionClosedOK(None, None), ConnectionClosedError(None, None)):
            with self.subTest(error=type(error).__name__):
                (closing, closing_ws), (other, other_ws) = self.connect(), self.connect()
                closing_ws.send.side_effect = error
                self.server.send_websocket_message(closing, "to the closing one")
                self.server.send_websocket_message(other, "to the other one")
                await self.run_one_iteration()
                other_ws.send.assert_awaited_once_with("to the other one")
                self.server.close_event.clear()  # run_one_iteration ends the loop by setting it

    async def test_messages_for_a_connection_that_closed_are_discarded_not_retried(self):
        uuid, websocket = self.connect()
        websocket.send.side_effect = ConnectionClosedOK(None, None)
        for message in ("a", "b"):
            self.server.send_websocket_message(uuid, message)
        with patch.object(self.server, "try_log") as try_log:
            await self.run_one_iteration()
        self.assertEqual(websocket.send.await_count, 2)
        self.assertTrue(Server.websocket_message_queue[uuid].empty())
        self.assertNotIn(LEVEL.ERROR, self.logged_levels(try_log))  # a closed connection is not an error

    async def test_watchdog_tolerates_queues_being_added_while_it_sends(self):
        # send_websocket_message can add a queue for a new connection from another
        # thread while the watchdog awaits inside its loop.
        uuid, websocket = self.connect()
        websocket.send.side_effect = lambda message: Server.websocket_message_queue.update({uuid4().hex: Queue(15)})
        self.server.send_websocket_message(uuid, "hello")
        await self.run_one_iteration()

    async def test_shutdown_closes_every_connection_and_lets_the_handlers_report_it(self):
        outcome = {}

        def scenario_in_a_thread():
            async def scenario():
                told = []
                server = Server("127.0.0.1", 0, enable_websocket_server=True,
                                websocket_callback=lambda uuid, message: told.append((uuid, message)))
                sockets, handlers = {}, []
                for _ in range(2):
                    uuid, websocket = uuid4().hex, ClosingFakeWebsocket()
                    sockets[uuid] = websocket
                    Server.websocket_connections[uuid] = websocket
                    Server.websocket_message_queue[uuid] = Queue(15)
                    handlers.append(asyncio.create_task(server.handle_connection(uuid)))
                await asyncio.sleep(0)  # let the handlers start waiting for messages
                server.close_event.set()
                await server.websocket_watchdog()
                await asyncio.gather(*handlers)
                outcome.update(told=told, sockets=sockets)

            try:
                asyncio.run(scenario())
            except BaseException as error:  # reported by the test below
                outcome["error"] = error

        thread = threading.Thread(target=scenario_in_a_thread, daemon=True)
        thread.start()
        await asyncio.to_thread(thread.join, 2)
        self.assertFalse(thread.is_alive(), "shutdown deadlocked")
        self.assertNotIn("error", outcome)
        for websocket in outcome["sockets"].values():
            websocket.close.assert_awaited_once_with(reason="Server closed")
        self.assertCountEqual([(uuid, None) for uuid in outcome["sockets"]], outcome["told"])
        self.assertEqual(Server.websocket_connections, {})
        self.assertEqual(Server.websocket_message_queue, {})

    async def test_shutdown_still_closes_every_connection_when_flushing_a_message_fails(self):
        (first, first_ws), (second, second_ws) = self.connect(), self.connect()
        first_ws.send.side_effect = ConnectionClosedOK(None, None)
        self.server.send_websocket_message(first, "last words")
        self.server.close_event.set()  # skip the loop body, go straight to the shutdown branch
        try:
            await asyncio.wait_for(self.server.websocket_watchdog(), timeout=5)
        except Exception:
            pass
        second_ws.close.assert_awaited_once_with(reason="Server closed")
        self.assertFalse(Server.websocket_connections_lock.locked())

    @staticmethod
    async def run_guarded(scenario, timeout: float = 2):
        """Runs `async def scenario(outcome)` in a thread with its own event loop.

        A deadlock blocks that thread, so it is reported (finished is False)
        instead of hanging the test. Returns (outcome, finished)."""
        outcome = {}

        def in_a_thread():
            try:
                asyncio.run(scenario(outcome))
            except BaseException as error:
                outcome["error"] = error

        thread = threading.Thread(target=in_a_thread, daemon=True)
        thread.start()
        await asyncio.to_thread(thread.join, timeout)
        return outcome, not thread.is_alive()

    async def test_the_callback_can_send_while_the_watchdog_is_sending(self):
        async def scenario(outcome):
            server = None

            def callback(uuid, message):
                if message == "incoming":
                    server.send_websocket_message(uuid, "reply")

            server = Server("127.0.0.1", 0, enable_websocket_server=True, websocket_callback=callback)
            sending = asyncio.Event()

            class SlowSendWebsocket(FakeWebsocket):
                def __init__(self):
                    super().__init__()

                    async def slow_send(message):
                        sending.set()
                        await asyncio.sleep(0)  # send yields to the event loop

                    self.send = AsyncMock(side_effect=slow_send)

                async def _iterate(self):
                    await sending.wait()
                    yield "incoming"

            uuid = uuid4().hex
            Server.websocket_connections[uuid] = SlowSendWebsocket()
            Server.websocket_message_queue[uuid] = Queue(15)
            server.send_websocket_message(uuid, "first")
            watchdog = asyncio.create_task(server.websocket_watchdog())
            await server.handle_connection(uuid)
            server.close_event.set()
            await watchdog

        outcome, finished = await self.run_guarded(scenario)
        self.assertTrue(finished, "deadlocked")
        self.assertNotIn("error", outcome)

    async def test_a_connection_ending_while_the_watchdog_is_sending_does_not_deadlock(self):
        async def scenario(outcome):
            server = Server("127.0.0.1", 0, enable_websocket_server=True, websocket_callback=lambda _, __: None)
            leaving, sender = ClosingFakeWebsocket(), FakeWebsocket()

            async def slow_send(message):
                leaving._closed.set()  # the other client disconnects right now
                await asyncio.sleep(0)  # and send yields to the event loop

            sender.send = AsyncMock(side_effect=slow_send)
            ids = {}
            for name, websocket in (("leaving", leaving), ("sender", sender)):
                ids[name] = uuid4().hex
                Server.websocket_connections[ids[name]] = websocket
                Server.websocket_message_queue[ids[name]] = Queue(15)
            leaving_handler = asyncio.create_task(server.handle_connection(ids["leaving"]))
            await asyncio.sleep(0)  # the handler starts waiting for messages
            server.send_websocket_message(ids["sender"], "hello")
            watchdog = asyncio.create_task(server.websocket_watchdog())
            await leaving_handler
            server.close_event.set()
            await watchdog

        outcome, finished = await self.run_guarded(scenario)
        self.assertTrue(finished, "deadlocked")
        self.assertNotIn("error", outcome)


# --------------------------------------------------------------------------- stop

class TestStop(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(SERVER_MODULE, "show_open_calls")
        self.show_open_calls = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_running_server_is_closed_and_its_task_cancelled(self):
        self.server.server = MagicMock(name="asyncio_server")
        self.server.server_task = MagicMock(name="task")
        self.server.stop()
        self.assertTrue(self.server.close_event.is_set())
        self.server.server.close.assert_called_once()
        self.server.server_task.cancel.assert_called_once()

    async def test_stopping_a_server_that_never_started_does_nothing(self):
        self.server.stop()
        self.assertFalse(self.server.close_event.is_set())

    async def test_open_calls_are_always_reported_to_the_trace_log(self):
        self.server.stop()
        self.show_open_calls.assert_called_once_with(self.server.try_trace)

    async def test_errors_while_stopping_are_swallowed(self):
        self.server.server = MagicMock()
        self.server.server.close.side_effect = RuntimeError("socket gone")
        self.server.server_task = MagicMock()
        self.server.stop()  # must not raise
        self.show_open_calls.assert_called_once()

    async def test_stop_works_without_a_logger(self):
        Server("127.0.0.1", 0).stop()

    async def test_stop_waits_for_the_websockets_before_closing_the_server(self):
        self.server.server = MagicMock(name="asyncio_server")
        self.server.server_task = MagicMock(name="task")
        Server.websocket_finished.clear()  # the watchdog is still flushing and closing the websockets
        stopper = threading.Thread(target=self.server.stop, daemon=True)
        stopper.start()
        await asyncio.to_thread(stopper.join, 0.35)
        self.assertTrue(stopper.is_alive(), "stop() did not wait")
        self.assertTrue(self.server.close_event.is_set(), "the watchdog was not asked to finish")
        self.server.server.close.assert_not_called()
        self.server.server_task.cancel.assert_not_called()

        Server.websocket_finished.set()  # the watchdog is done
        await asyncio.to_thread(stopper.join, 2)
        self.assertFalse(stopper.is_alive(), "stop() did not continue")
        self.server.server.close.assert_called_once()
        self.server.server_task.cancel.assert_called_once()

    async def test_stop_waits_at_most_five_seconds_for_the_websockets(self):
        self.server.server = MagicMock(name="asyncio_server")
        self.server.server_task = MagicMock(name="task")
        never_finished = MagicMock(name="websocket_finished")
        never_finished.wait.return_value = False  # what Event.wait(timeout) returns when it times out
        with patch.object(Server, "websocket_finished", never_finished):
            self.server.stop()
        never_finished.wait.assert_called_once_with(timeout=5)
        self.server.server.close.assert_called_once()
        self.server.server_task.cancel.assert_called_once()

    async def test_stop_does_not_wait_when_no_websocket_watchdog_is_running(self):
        self.server.server = MagicMock(name="asyncio_server")
        self.server.server_task = MagicMock(name="task")
        stopper = threading.Thread(target=self.server.stop, daemon=True)
        stopper.start()
        await asyncio.to_thread(stopper.join, 1)
        self.assertFalse(stopper.is_alive())
        self.server.server.close.assert_called_once()


# --------------------------------------------------------------------------- real sockets

async def read_http_response(reader: asyncio.StreamReader):
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    lines = head.decode().split("\r\n")
    headers = dict(line.split(": ", 1) for line in lines[1:] if line)
    body = await asyncio.wait_for(reader.readexactly(int(headers["Content-Length"])), timeout=5)
    return lines[0], headers, body


class TestServingOverSockets(ServerTestCase):
    """Starts the real server on an OS-assigned port.

    The request handler never closes its side of a connection after
    responding (see test_HTTPRequestHandler), and asyncio's Server waits for
    all connections on shutdown. So these tests track the accepted writers
    and close them before stopping, otherwise stop() would hang.
    """

    async def start(self, **kwargs) -> int:
        server = Server("127.0.0.1", 0, logger=self.logger, **kwargs)
        self.server = server
        self.client_writers = []
        original = server.handle_client

        async def tracking_handle_client(reader, writer):
            self.client_writers.append(writer)
            await original(reader, writer)

        server.handle_client = tracking_handle_client
        server.server_task = asyncio.create_task(server.start())
        self.addAsyncCleanup(self.shutdown)
        for _ in range(200):
            if server.server is not None and server.server.sockets:
                return server.server.sockets[0].getsockname()[1]
            await asyncio.sleep(0.01)
        self.fail("server did not start listening")

    async def shutdown(self) -> None:
        for writer in self.client_writers:
            writer.close()
        await asyncio.sleep(0.05)  # let the transports finish closing
        self.server.stop()
        await asyncio.wait_for(self.server.server_task, timeout=5)

    async def get(self, port: int, target: str):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(f"GET {target} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            await writer.drain()
            return await read_http_response(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_serves_a_registered_rule(self):
        Server.add_url_rule("/ping", lambda data: "pong")
        port = await self.start()
        status, headers, body = await self.get(port, "/ping")
        self.assertIn("200", status)
        self.assertEqual(body, b"pong")

    async def test_serves_the_404_page_for_unknown_paths(self):
        port = await self.start()
        status, _, body = await self.get(port, "/missing")
        self.assertIn("404", status)
        self.assertIn(b"404 NOT FOUND", body)

    async def test_query_string_reaches_the_callback(self):
        Server.add_url_rule("/greet", lambda data: f"hello {data.query['name']}")
        port = await self.start()
        _, _, body = await self.get(port, "/greet?name=world")
        self.assertEqual(body, b"hello world")

    async def test_rendered_template_is_served(self):
        TEMPLATES["index"] = "<h1>{{ title }}</h1>"
        Server.add_url_rule("/", lambda data: self.server.render_template_file("index", title="Welcome"))
        port = await self.start()
        _, _, body = await self.get(port, "/")
        self.assertEqual(body, b"<h1>Welcome</h1>")

    async def test_several_clients_can_be_served(self):
        Server.add_url_rule("/n", lambda data: data.query["i"])
        port = await self.start()
        results = await asyncio.gather(*(self.get(port, f"/n?i={i}") for i in range(5)))
        self.assertEqual([body for _, _, body in results], [str(i).encode() for i in range(5)])

    async def test_clients_rejected_by_the_address_filter_are_disconnected(self):
        Server.add_url_rule("/ping", lambda data: "pong")
        port = await self.start(address_filter=lambda ip: False)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            self.assertEqual(await asyncio.wait_for(reader.read(), timeout=5), b"")
        finally:
            writer.close()

    async def test_stop_ends_the_serving_task_and_clears_the_server(self):
        port = await self.start()
        self.assertIsNotNone(self.server.server)
        self.server.stop()
        await asyncio.wait_for(self.server.server_task, timeout=5)
        self.assertIsNone(self.server.server)
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)


class TestServeForeverThreaded(unittest.TestCase):
    def setUp(self) -> None:
        for state in (get_rules, put_rules, post_rules, TEMPLATES, STATIC,
                      Server.websocket_connections, Server.websocket_message_queue):
            patcher = patch.dict(state, {}, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, replacement in (("websocket_connections_lock", threading.Lock()), ("websocket_finished", threading.Event())):
            patcher = patch.object(Server, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

        # serve_forever creates its own event loop inside the server thread.
        # Record it so the tests can check it gets closed and, when the server
        # leaves it open, close it here. Otherwise Python prints
        # "ResourceWarning: unclosed event loop" when the loop is collected.
        self.loops = []
        real_new_event_loop = asyncio.new_event_loop

        def recording_new_event_loop():
            loop = real_new_event_loop()
            self.loops.append(loop)
            return loop

        patcher = patch.object(asyncio, "new_event_loop", recording_new_event_loop)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.close_loops)
        self.accepted = []

    def close_loops(self) -> None:
        for loop in self.loops:
            if not loop.is_running() and not loop.is_closed():
                loop.close()

    def start_server(self, **options):
        logger = Logger(level=LEVEL.TRACE, out=io.StringIO(), err=io.StringIO())
        server = Server("127.0.0.1", 0, logger=logger, **options)
        Server.add_url_rule("/ping", lambda data: "pong")

        # See TestServingOverSockets: accepted connections are closed by hand
        # before stopping, because the handler leaves them open.
        original = server.handle_client

        async def tracking_handle_client(reader, writer):
            self.accepted.append((asyncio.get_running_loop(), writer))
            await original(reader, writer)

        server.handle_client = tracking_handle_client
        thread = server.serve_forever_threaded({"index": "<h1>hi</h1>"}, {"app.css": "body{}"}, thread_name="test-http")
        self.addCleanup(self.stop_server, server, thread)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (server.server and server.server.sockets):
            time.sleep(0.01)
        self.assertTrue(server.server and server.server.sockets, "server did not start")
        return server, thread, server.server.sockets[0].getsockname()[1]

    @staticmethod
    def stop_in_a_thread(server, timeout: float = 10) -> bool:
        """Calls server.stop() from a helper thread and says whether it returned in time.

        stop() waits for the websocket shutdown, so one that never returns has to fail the test instead of hanging it."""
        stopper = threading.Thread(target=server.stop, daemon=True)
        stopper.start()
        stopper.join(timeout)
        return not stopper.is_alive()

    def stop_server(self, server, thread) -> None:
        if not thread.is_alive():
            return
        for loop, writer in self.accepted:
            loop.call_soon_threadsafe(writer.close)
        time.sleep(0.5)
        self.stop_in_a_thread(server)
        thread.join(timeout=10)

    def test_serves_in_a_background_thread_and_stops(self):
        server, thread, port = self.start_server()
        self.assertIsInstance(thread, threading.Thread)
        self.assertEqual(thread.name, "test-http")

        # templates and static files are published to the shared tables
        self.assertEqual(TEMPLATES["index"], "<h1>hi</h1>")
        self.assertEqual(STATIC["app.css"], "body{}")

        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(b"GET /ping HTTP/1.1\r\nHost: localhost\r\n\r\n")
            received = b""
            while not received.endswith(b"pong"):
                chunk = client.recv(4096)
                if not chunk:
                    break
                received += chunk
        self.assertTrue(received.endswith(b"pong"), received)

        self.stop_server(server, thread)
        self.assertFalse(thread.is_alive(), "server thread did not stop")

    def test_stop_flushes_and_closes_the_websockets_before_it_returns(self):
        server, thread, _ = self.start_server(enable_websocket_server=True, websocket_callback=lambda _, __: None)
        events = []
        websocket, uuid = FakeWebsocket(), uuid4().hex
        websocket.send.side_effect = lambda message: events.append(("send", message))
        websocket.close.side_effect = lambda **kwargs: events.append(("close", kwargs["reason"]))
        Server.websocket_connections[uuid] = websocket
        Server.websocket_message_queue[uuid] = Queue(15)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and Server.websocket_finished.is_set():
            time.sleep(0.01)
        self.assertFalse(Server.websocket_finished.is_set(), "the websocket watchdog did not start")

        server.send_websocket_message(uuid, "last words")
        self.assertTrue(self.stop_in_a_thread(server), "stop() never returned")

        # stop() only returns once the websockets are closed
        self.assertEqual([("send", "last words"), ("close", "Server closed")], events)
        self.assertTrue(Server.websocket_finished.is_set())
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive(), "server thread did not stop")

    def test_event_loop_is_closed_once_serving_ends(self):
        # Otherwise Python reports "ResourceWarning: unclosed event loop".
        server, thread, _ = self.start_server()
        self.stop_server(server, thread)
        self.assertFalse(thread.is_alive(), "server thread did not stop")
        self.assertEqual(len(self.loops), 1)
        self.assertTrue(self.loops[0].is_closed())


def run():
    unittest.main()

if __name__ == "__main__":
    run()