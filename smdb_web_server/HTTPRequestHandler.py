import asyncio
import inspect
from json import dumps
from threading import Event
from typing import Dict, Union, Any, Callable, List, Coroutine

from smdb_logger import Logger, LEVEL
from websockets import ServerProtocol, State
from websockets.asyncio.server import ServerConnection

from . import Timer, ResponseCode, UrlData, CloseException, WellKnown, KnownError, TEMPLATES, STATIC, get_rules, put_rules, post_rules, async_wrapped, Base, wrapped, show_open_calls, RequestException, NotFoundException, HandoverServer

async def empty(_) -> None:
    pass

class HTTPRequestHandler(Base):
    html_template: str = "<html><head><link rel='stylesheet' href='/static/style.css' /><title>{title}</title></head><body>{content}</body></html>"
    http_header: str = "{version_info} {response_code}\r\nContent-Length: {length}\r\nContent-Type: {content_type}{cache_control};\r\nServer-Timing: {timing}\r\n\r\n"
    cache_disabled_addition: str = "\r\nCache-Control: no-store, must-revalidate\r\nPragma: no-cache\r\nExpires: 0"

    def __init__(
            self,
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
            page_title: str,
            cwd: str,
            charset: str,
            source_address: str,
            source_port: int,
            logger: Union[Logger, None] = None,
            disable_cache: bool = False,
            source_filter: Callable[[str], bool] = lambda _: True,
            forward_exception_message: bool = False,
            add_connection_callback: Callable[[ServerConnection], Coroutine[Any, Any, None]] = empty
    ) -> None:
        super().__init__(
            logger=logger,
            cwd=cwd,
            charset=charset
        )
        self.reader = reader
        self.writer = writer
        self.page_title: str = page_title
        self.path: str = ""
        self.data: Union[UrlData, None] = None
        self.version: str = "HTTP/1.0"
        self.close_event = Event()
        self.disable_cache = disable_cache
        self.source_address = source_address
        self.source_port = source_port
        self.source_filter = source_filter
        self.forward_exception_message = forward_exception_message
        self.add_connection_callback = add_connection_callback

    @async_wrapped
    async def handle_new_connection(self, connection: ServerConnection) -> None:
        try:
            async with asyncio.timeout(10):
                await connection.handshake()
        except Exception as e:
            self.try_log(message="Websocket handshake failed", exception=e, level=LEVEL.ERROR)
            await connection.close()
            return
        if connection.state is not State.OPEN:
            await connection.close()
            return
        connection.start_keepalive()
        await self.add_connection_callback(connection)

    @async_wrapped
    async def create_server(self) -> asyncio.Server:
        raise RuntimeError("This Server only handles connections handed over by the HTTP server")

    @async_wrapped
    async def handle_request(self):
        writer_handed_over = False
        try:
            tmp = await self.reader.readuntil("\r\n\r\n".encode())
            self.try_trace(message=f"Incoming request: {tmp}")
            tmp = tmp.decode().split("\r\n")
            method, tmp_path, _ = tmp[0].split(" ")
            tmp_path = tmp_path.split("#")
            fragment = ""
            if len(tmp_path) > 1:
                fragment = tmp_path[-1]
            tmp_path = tmp_path[0]
            tmp_path = tmp_path.split("?")
            query = {}
            if len(tmp_path) > 1:
                query = self.get_query_items(tmp_path[-1])
            self.path = tmp_path[0]
            headers = {head.split(": ")[0]: head.split(": ")[1] for head in tmp[1:] if head != ''}

            if headers.get("Upgrade", "").lower() == "websocket":
                self.try_trace(message="Client requested upgrade to websocket")
                server = HandoverServer(handler=self.handle_new_connection)
                connection = ServerConnection(ServerProtocol(), server, close_timeout=10)
                transport = self.writer.transport
                transport.set_protocol(connection)
                connection.connection_made(transport)
                connection.data_received("\r\n".join(tmp).encode())
                writer_handed_over = True
                return

            if "Forwarded" in headers.keys() and not await self.proxy_user_allowed(headers["Forwarded"].split(";")): return
            self.try_log(message=f"Headers retried: {headers}", level=LEVEL.DEBUG)
            data = b''
            if "Content-Length" in headers:
                data = await self.reader.readexactly(int(headers["Content-Length"]))
                self.try_log(message=f"Data retried: {data}", level=LEVEL.TRACE)
            self.data = UrlData(path=self.path, query=query, fragment=fragment, data=data, source_address=self.source_address, source_port=self.source_port, headers=headers)
            self.try_log(message=f"Serving request type {method} from {self.source_address} with data: {self.data} and with path: {self.path}")
            if method == "GET":
                await self.do_GET()
            elif method == "PUT":
                await self.do_PUT()
            elif method == "POST":
                await self.do_POST()
        except CloseException:
            await self.cleanup()
        except Exception as ex:
            self.try_log(message=f"Exception during handling request a request", exception=ex, level=LEVEL.ERROR)
            html_file = HTTPRequestHandler.html_template.format(title=self.page_title, content=ex) if self.forward_exception_message else ""
            response_code = WellKnown.InternalServerError
            self.send_message(response_code, html_file)
        finally:
            if not writer_handed_over:
                self.writer.close()
            show_open_calls(self.try_trace)

    @async_wrapped
    async def proxy_user_allowed(self, forward_headers: List[str]) -> bool:
        for f_header in forward_headers:
            (key, value) = f_header.split("=")
            if key == "for" and not self.source_filter(value):
                self.try_log(message=f"IP address {value} was refused by source filter")
                html_file = HTTPRequestHandler.html_template.format(title=self.page_title,content="IP your IP address is not allowed")
                response_code = WellKnown.Forbidden
                self.send_message(response_code, html_file)
                await self.cleanup()
                return False
        else:
            return True

    @wrapped
    def get_query_items(self, items: str) -> Dict[str, str]:
        ret = {}
        for item in items.split("&"):
            if len(item.split("=")) >= 2:
                ret[item.split("=")[0]] = "=".join(item.split("=")[1:])
            else:
                ret[item] = ""
        return ret

    def __get_404__(self) -> str:
        _404_file = ""
        if "404" in TEMPLATES:
            _404_file = TEMPLATES["404"].format(title=self.page_title)
        else:
            _404_file = HTTPRequestHandler.html_template.format(title=self.page_title, content="404 NOT FOUND")
        return _404_file


    def __404__(self, do_get: Timer) -> None:
        self.try_log(message="Sending 404 page.", level=LEVEL.DEBUG)
        _404_time = Timer()
        _404_file = self.__get_404__()
        _404_time.stop()
        do_get.stop()
        self.send_message(WellKnown.NotFound, _404_file, f"full;dur={do_get}, process;dur={_404_time}")

    def render_static_file(self, name: str) -> Union[str, bytes, None]:
        return self._render_static_file(name=name, STATIC=STATIC)

    @wrapped
    def send_message(
            self,
            response_code: ResponseCode,
            payload: Union[str, Dict[Any, Any], bytes],
            timing: str = ""
    ) -> None:
        if self.close_event.is_set(): return
        content_type = f"text/html;charset={self.charset}"
        if isinstance(payload, dict):
            content_type = f"application/json;charset={self.charset}"
            payload = dumps(payload)
        if isinstance(payload, bytes):
            content_type = "image/ico"
        if "css" in self.path:
            content_type = f"text/css;charset={self.charset}"
        if "js" in self.path:
            content_type = f"text/javascript;charset={self.charset}"
        cache_control = HTTPRequestHandler.cache_disabled_addition if self.disable_cache else ""
        data = HTTPRequestHandler.http_header.format(
            version_info=self.version,
            response_code=str(response_code),
            content_type=content_type,
            cache_control=cache_control,
            length=len(payload) if isinstance(payload, bytes) else len(payload.encode(encoding=self.charset)),
            timing=timing
        )
        self.try_log(message=f"Sending data: {data} with payload: {payload}", level=LEVEL.TRACE)
        self.writer.write(data.encode(encoding=self.charset))
        self.writer.write(payload.encode(encoding=self.charset) if not isinstance(payload, bytes) else payload)

    @async_wrapped
    async def do_GET(self) -> None:
        do_get = Timer()
        if self.path in get_rules.keys() or (not self.path.startswith("/static") and not self.path == "/favicon.ico" and "*" in get_rules.keys()):
            handler_key = self.path if self.path in get_rules.keys() else "*"
            get_rules_time = Timer()
            html_file = ""
            response_code: ResponseCode = WellKnown.InternalServerError
            self.try_log(message=f"Calling GET {handler_key} with params: {self.data}", level=LEVEL.DEBUG)
            try:
                if self.data is None:
                    raise RequestException(f"GET request does not have data: {self.path}")
                callback = get_rules[handler_key][0]
                html_file = callback(self.data)
                if inspect.iscoroutine(html_file):
                    html_file = await html_file
                response_code = WellKnown.Ok
                self.disable_cache = get_rules[handler_key][1] or self.disable_cache
            except KnownError as ke:
                response_code = ke.response
                html_file = ""
                self.try_log(message=f"Known Exception: {ke}", level=LEVEL.WARNING)
            except NotFoundException as ne:
                response_code = WellKnown.NotFound
                html_file = self.__get_404__()
            except CloseException:
                await self.cleanup()
            except RequestException as rex:
                if self.forward_exception_message:
                    html_file = self.html_template.format(title=self.page_title, content=rex)
                else:
                    html_file = ""
                response_code = WellKnown.BadRequest
                self.try_log(message=f"Request Exception: {rex}", level=LEVEL.WARNING)
            except Exception as ex:
                if self.forward_exception_message:
                    html_file = self.html_template.format(title=self.page_title, content=ex)
                else:
                    html_file = ""
                self.try_log(message=f"Exception during handling a GET request for {self.path}", exception=ex, level=LEVEL.ERROR)
            finally:
                if not self.close_event.is_set():
                    do_get.stop()
                    get_rules_time.stop()
                    self.send_message(response_code, html_file, f"full;dur={do_get}, process;dur={get_rules_time}")
            return

        if self.path.startswith("/static") or self.path == "/favicon.ico":
            self.try_log(message=f"Serving static file from path: {self.path}", level=LEVEL.DEBUG)
            static = Timer()
            html_file = self.render_static_file(self.path.split("/")[-1])
            if html_file is None:
                self.__404__(do_get)
                return
            static.stop()
            do_get.stop()
            self.send_message(WellKnown.Ok, html_file, f"full;dur={do_get}, process;dur={static}")
            return

        self.__404__(do_get)

    @async_wrapped
    async def do_PUT(self) -> None:
        do_put = Timer()
        if self.path not in put_rules.keys() and "*" not in put_rules.keys():
            self.__404__(do_put)
            return
        self.try_log(message=f"Calling PUT {self.path}", level=LEVEL.DEBUG)
        message_return: ResponseCode = WellKnown.InternalServerError
        result = ""
        put_key = self.path if self.path in put_rules.keys() else "*"
        try:
            if self.data is None:
                raise RequestException(f"PUT request does not have data: {self.path}")
            callback = put_rules[put_key][0]
            result = callback(self.data)
            message_return = WellKnown.Ok
            if inspect.iscoroutine(result):
                result = await result
            if result is None:
                message_return = WellKnown.OkNoResponse
                result = ""
            self.disable_cache = put_rules[put_key][1] or self.disable_cache
        except KnownError as ke:
            message_return = ke.response
            result = ""
            self.try_log(message=f"Known Exception: {ke}", level=LEVEL.WARNING)
        except NotFoundException as ne:
            message_return = WellKnown.NotFound
            result = ""
        except CloseException:
            await self.cleanup()
        except RequestException as rex:
            if self.forward_exception_message:
                result = self.html_template.format(title=self.page_title, content=rex)
            else:
                result = ""
            message_return = WellKnown.BadRequest
            self.try_log(message=f"Request Exception: {rex}", level=LEVEL.WARNING)
        except Exception as ex:
            message_return = WellKnown.InternalServerError
            if self.forward_exception_message:
                result = self.html_template.format(title=self.page_title, content=ex)
            else:
                result = ""
            self.try_log(message=f"Exception during handling a PUT request for {self.path}", exception=ex, level=LEVEL.ERROR)
        finally:
            if not self.close_event.is_set():
                do_put.stop()
                self.send_message(message_return, result, f"full={do_put}")

    @async_wrapped
    async def do_POST(self) -> None:
        do_post = Timer()
        if self.path not in post_rules.keys() and "*" not in post_rules.keys():
            self.__404__(do_post)
            return
        self.try_log(message=f"Calling POST {self.path}", level=LEVEL.DEBUG)
        message_return: ResponseCode = WellKnown.InternalServerError
        result = ""
        post_key = self.path if self.path in post_rules.keys() else "*"
        try:
            if self.data is None:
                raise RequestException(f"POST request does not have data: {self.path}")
            callback = post_rules[post_key][0]
            result = callback(self.data)
            message_return = WellKnown.Ok
            if inspect.iscoroutine(result):
                result = await result
            if result is None:
                message_return = WellKnown.OkNoResponse
                result = ""
            self.disable_cache = post_rules[post_key][1] or self.disable_cache
        except KnownError as ke:
            message_return = ke.response
            result = ""
            self.try_log(message=f"Known Exception: {ke}", level=LEVEL.WARNING)
        except NotFoundException as ne:
            message_return = WellKnown.NotFound
            result = ""
        except CloseException:
            await self.cleanup()
        except RequestException as rex:
            message_return = WellKnown.BadRequest
            if self.forward_exception_message:
                result = self.html_template.format(title=self.page_title, content=rex)
            else:
                result = ""
            self.try_log(message=f"Request Exception: {rex}", level=LEVEL.WARNING)
        except Exception as ex:
            message_return = WellKnown.InternalServerError
            if self.forward_exception_message:
                result = self.html_template.format(title=self.page_title, content=ex)
            else:
                result = ""
            self.try_log(message=f"Exception during handling a POST request for {self.path}", exception=ex, level=LEVEL.ERROR)
        finally:
            if not self.close_event.is_set():
                do_post.stop()
                self.send_message(message_return, result, f"full={do_post}")

    @async_wrapped
    async def cleanup(self) -> None:
        self.close_event.set()
        self.writer.close()
