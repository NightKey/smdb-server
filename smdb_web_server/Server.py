import asyncio
import time
from queue import Queue
from threading import Event, Thread, Lock
from typing import Callable, Dict, Optional, Any, List, Coroutine, Union, Literal, overload
from os import path
from uuid import uuid4
from warnings import deprecated

from websockets import ConnectionClosedOK, ConnectionClosedError
from websockets.asyncio.server import ServerConnection as WebsocketServerConnection

from smdb_logger import Logger, LEVEL

from smdb_web_server import HTTPRequestHandler, Protocol, UrlData, TEMPLATES, get_rules, put_rules, post_rules, STATIC, \
    async_wrapped, Base, wrapped, show_open_calls

CallbackHandler = Union[Callable[[UrlData], Union[str, None]], Callable[[UrlData], Coroutine[Any, Any, Union[str, None]]]]
GetCallbackHandler = Union[Callable[[UrlData], str], Callable[[UrlData], Coroutine[Any, Any, str]]]

class Server(Base):
    websocket_finished: Event = Event()
    websocket_connections_lock: Lock = Lock()
    websocket_connections: Dict[str, WebsocketServerConnection] = {}
    websocket_message_queue: Dict[str, Queue] = {}

    def __init__(
            self,
            host: str,
            port: int,
            root_path: str = ".",
            logger: Optional[Logger] = None,
            title: str = "HTML Server",
            disable_cache: bool = False,
            response_charset: str = "UTF-8",
            address_filter: Callable[[str], bool] = lambda _: True,
            forward_exception_message: bool = False,
            enable_websocket_server: bool = False,
            websocket_callback: Optional[Callable[[str, Union[str, bytes, None]], None]] = None
    ):
        super().__init__(
            logger=logger,
            cwd=root_path,
            charset=response_charset
        )
        self.host = host
        self.port = port
        self.server: Union[asyncio.Server, None] = None
        self.pageTitle = title
        self.close_event = Event()
        self.disable_cache = disable_cache
        self.address_filter = address_filter
        self.server_task: Union[asyncio.Task, None] = None
        self.forward_exception_message = forward_exception_message
        self.enable_websocket_server = enable_websocket_server and websocket_callback is not None
        self.websocket_callback = websocket_callback if self.enable_websocket_server else None
        if enable_websocket_server and enable_websocket_server and websocket_callback is None:
            self.try_log(message="Websockets are enabled but callback is None", level=LEVEL.ERROR)
        if not enable_websocket_server and websocket_callback is not None:
            self.try_log(message="Websockets are disabled but callback is not None", level=LEVEL.WARNING)
        self.websocket_finished.set()

    @wrapped
    def render_template_file(self, name: str, **kwargs) -> str:
        data: str = TEMPLATES[name.replace(".html", "")]
        if data.startswith("PATH"):
            _path = data.split("|")[-1]
            with open(path.join(self.cwd, _path), "r", encoding=self.charset.lower()) as fp:
                data = fp.read()
        for template, value in kwargs.items():
            if isinstance(value, str):
                data = data.replace("{{ " + template + " }}", value)
            elif isinstance(value, list):
                items = self.render_template_list(template, value)
                data = data.replace("{{[ " + template + " ]}}", items)
        return data

    @staticmethod
    def render_template_list(name: str, values: List[str]) -> str:
        original = TEMPLATES[name]
        ret = []
        any_selected = False
        for val in values:
            vals = val.split('|')
            if len(vals) > 1 and vals[1] == "True": any_selected = True
            tmp = original.replace("{{VALUE}}", vals[0])
            tmp = tmp.replace("{{SELECTED}}", " selected" if len(vals) > 1 and vals[1] == "True" else "")
            ret.append(tmp)
        if "option" in original:
            ret.insert(0, f"<option disabled{' selected' if not any_selected else ''} value></option>")
        return "\n".join(ret)

    def render_static_file(self, name: str) -> Union[str, bytes, None]:
        return self._render_static_file(name=name, STATIC=STATIC)

    @overload
    @staticmethod
    def add_url_rule(rule: str, callback: GetCallbackHandler, protocol: Literal[Protocol.Get], disable_cache: bool = False) -> None:...
    @overload
    @staticmethod
    def add_url_rule(rule: str, callback: CallbackHandler, protocol: Literal[Protocol.Put, Protocol.Post], disable_cache: bool = False) -> None:...
    @overload
    @staticmethod
    def add_url_rule(rule: str, callback: CallbackHandler, protocol: Optional[Protocol] = Protocol.Get, disable_cache: bool = False) -> None:...
    @staticmethod
    def add_url_rule(rule: str, callback: CallbackHandler, protocol: Optional[Protocol] = None, disable_cache: bool = False) -> None:
        if protocol is None:
            protocol = callback.protocol if hasattr(callback, "protocol") else Protocol.Get
        if protocol == Protocol.Get:
            get_rules[rule] = (callback, disable_cache)
        elif protocol == Protocol.Put:
            put_rules[rule] = (callback, disable_cache)
        elif protocol == Protocol.Post:
            post_rules[rule] = (callback, disable_cache)

    @classmethod
    def as_url_rule(cls, rule: Optional[str] = None, protocol: Optional[Protocol] = None, disable_cache: bool = False) -> Any:
        def decorator(callback: CallbackHandler):
            cls.add_url_rule(rule or callback.__name__, callback, protocol, disable_cache)
            return callback

        return decorator

    @async_wrapped
    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if self.close_event.is_set(): return
        addr = writer.get_extra_info('peername')
        if not self.address_filter(addr[0]):
            self.try_log(message=f"Connection from {addr[0]}:{addr[1]} refused")
            writer.close()
            return
        self.try_log(message=f'Accepted connection from {addr[0]}:{addr[1]}')
        handler = HTTPRequestHandler(
            reader=reader,
            writer=writer,
            source_address=addr[0],
            source_port=addr[1],
            page_title=self.pageTitle,
            cwd=self.cwd,
            charset=self.charset,
            logger=self.logger,
            disable_cache=self.disable_cache,
            forward_exception_message=self.forward_exception_message,
            add_connection_callback=self.add_connection
        )
        await handler.handle_request()

    @async_wrapped
    async def start(self):
        try:
            self.server = await asyncio.start_server(
                self.handle_client,
                self.host,
                self.port
            )
            self.try_log(message=f'Serving on {self.host}:{self.port}')
            async with self.server:
                await self.server.serve_forever()
        except asyncio.CancelledError:
            pass
        finally:
            self.server = None

    @async_wrapped
    async def add_connection(self, connection: WebsocketServerConnection):
        if not self.enable_websocket_server:
            self.try_log(message=f'Websocket server disabled but connection is retrieved')
            await connection.close(reason="Websocket server is disabled")
            return
        uuid = uuid4().hex
        self.websocket_connections_lock.acquire()
        self.try_log(message=f"New websocket connection with uuid {uuid}: {connection.remote_address[0]}:{connection.remote_address[1]}", level=LEVEL.DEBUG)
        self.websocket_connections[uuid] = connection
        self.websocket_message_queue[uuid] = Queue(15)
        self.websocket_connections_lock.release()
        asyncio.get_event_loop().create_task(connection.wait_closed())
        asyncio.get_event_loop().create_task(self.handle_connection(uuid))

    @async_wrapped
    async def handle_connection(self, uuid: str) -> None:
        connection = self.websocket_connections[uuid]
        self.try_log(message=f"Handler for {uuid} is started.")
        if self.websocket_callback is None:
            raise ValueError("websocket_callback is None but websockets are enabled!")
        try:
            async for message in connection:
                self.try_trace(message=f"Message from connection {uuid}: {message}")
                self.websocket_callback(uuid, message)
        except ConnectionClosedOK:
            self.try_log(message=f'Connection with uuid {uuid} closed cleanly.')
        except ConnectionClosedError as cce:
            self.try_log(message=f'Connection with uuid {uuid} closed with exception.', exception=cce, level=LEVEL.ERROR)
        finally:
            self.websocket_connections_lock.acquire()
            del self.websocket_connections[uuid]
            del self.websocket_message_queue[uuid]
            self.websocket_connections_lock.release()
            self.websocket_callback(uuid, None)

    def send_websocket_message(self, uuid: str, message: str) -> None:
        """
        Enqueues a message to the selected websocket.
        :param uuid: The UUID of the websocket
        :param message: The message to send
        :return:
        """
        self.try_trace(message=f'Send websocket message with uuid {uuid}: {message}')
        self.websocket_connections_lock.acquire()
        try:
            if uuid not in self.websocket_connections.keys():
                self.try_log(message=f'Message with uuid {uuid} not found.', level=LEVEL.WARNING)
                return
            self.websocket_message_queue[uuid].put(message, block=False)
        finally:
            self.websocket_connections_lock.release()

    async def __iterate_queus(self) -> None:
        self.try_trace(message="Iterating queues")
        self.websocket_connections_lock.acquire()
        uuid_queue_map = list(self.websocket_message_queue.items())
        self.websocket_connections_lock.release()
        for uuid, queue in uuid_queue_map:
            self.try_trace(message=f"{uuid} connection has {queue.qsize()} size queue.")
            try:
                connection: Optional[WebsocketServerConnection] = None
                if queue.qsize() > 0:
                    self.websocket_connections_lock.acquire()
                    try:
                        connection = self.websocket_connections[uuid]
                    except KeyError:
                        self.try_log(message=f'Connection with uuid {uuid} not found.', level=LEVEL.ERROR)
                        continue
                    finally:
                        self.websocket_connections_lock.release()
                while queue.qsize() > 0:
                    message = queue.get_nowait()
                    if connection is None or not await self.__send_websocket_message(uuid=uuid, connection=connection, message=message):
                        break
            except Exception as ex:
                self.try_log(message=f"Exception during handling of {uuid} connection's queue", exception=ex, level=LEVEL.ERROR)

    @async_wrapped
    async def __send_websocket_message(self, uuid: str, connection: WebsocketServerConnection, message: str) -> bool:
        self.try_trace(message=f'Send websocket message to uuid {uuid}: {message}')
        try:
            await connection.send(message)
            return True
        except ConnectionClosedOK:
            self.try_log(message=f'Connection with uuid {uuid} closed cleanly.')
            return False
        except ConnectionClosedError as ce:
            self.try_log(message=f'Connection with uuid {uuid} closed with exception.', exception=ce, level=LEVEL.ERROR)
            return False
        except Exception as ex:
            self.try_log(message=f'Exception while sending message {uuid}', exception=ex, level=LEVEL.ERROR)
            return False

    @async_wrapped
    async def websocket_watchdog(self) -> None:
        if self.websocket_callback is None:
            raise ValueError("websocket_callback is None but websockets are enabled!")
        self.websocket_finished.clear()
        try:
            while not self.close_event.is_set():
                if self.logger is not None:
                    self.logger.heartbeat(".")
                await self.__iterate_queus()
                await asyncio.sleep(0.1)
        finally:
            self.try_trace(message="Emptying websocket message queues")
            await self.__iterate_queus()
            self.try_trace(message="Closing all websocket connections")
            for uuid, connection in list(self.websocket_connections.items()):
                try:
                    await connection.close(reason="Server closed")
                except Exception as ex:
                    self.try_log(message=f"Exception during websocket close for uuid {uuid}", exception=ex, level=LEVEL.ERROR)
            self.websocket_finished.set()

    def stop(self):
        try:
            self.try_log(message="Stopping server")
            if self.server:
                self.close_event.set()
                self.websocket_finished.wait(timeout=5)
                self.server.close()
                self.server_task.cancel()
        except Exception as ex:
            self.try_log(message=f"Exception stopping server", exception=ex, level=LEVEL.ERROR)
        finally:
            show_open_calls(self.try_trace)

    @wrapped
    def serve_forever_threaded(self, templates: Dict[str, str], static: Dict[str, str], thread_name: str = "SMDB HTTP Server") -> Thread:
        """
        Starts the server on a different thread.
        :param templates: Dictionary of path and value to be returned
        :param static: Dictionary of path and value to be returned
        :param thread_name: Default: SMDB HTTP Server
        :return: The thread created by this call
        """
        thread = Thread(target=self.serve_forever, args=[templates, static])
        thread.name = thread_name
        thread.start()
        return thread

    @wrapped
    def serve_forever(self, templates: Dict[str, str], static: Dict[str, str]) -> None:
        """
        Starts the server and blocks the thread while it's running.
        :param templates: Dictionary of path and value to be returned
        :param static: Dictionary of path and value to be returned
        """
        for key, value in templates.items():
            TEMPLATES[key] = value
        for key, value in static.items():
            STATIC[key] = value
        loop = asyncio.new_event_loop()
        self.server_task = loop.create_task(self.start())
        if self.enable_websocket_server:
            self.try_log(message="Starting websocket server")
            loop.create_task(self.websocket_watchdog())
        while not self.server_task.done():
            loop.run_until_complete(asyncio.sleep(0.1))
        loop.close()

@deprecated("HTML Server is deprecated. Use Server instead.")
class HTMLServer(Server):
    """
    This is the original HTML only server. The websocket part is disabled by default.
    """
    def __init__(
            self,
            host: str,
            port: int,
            root_path: str = ".",
            logger: Optional[Logger] = None,
            title: str = "HTML Server",
            disable_cache: bool = False,
            response_charset: str = "UTF-8",
            address_filter: Callable[[str], bool] = lambda _: True,
            forward_exception_message: bool = False
    ):
        super().__init__(
            host=host,
            port=port,
            root_path=root_path,
            logger=logger,
            title=title,
            disable_cache=disable_cache,
            response_charset=response_charset,
            address_filter=address_filter,
            forward_exception_message=forward_exception_message,
            enable_websocket_server=False,
            websocket_callback=lambda _, __: None
        )