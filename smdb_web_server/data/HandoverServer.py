from typing import Callable

from websockets.asyncio.server import Server


class HandoverServer(Server):
    """websockets' Server for connections the HTTP server has already accepted."""

    def __init__(self, handler, is_serving: Callable[[], bool] = lambda: True):
        async def never_started():
            raise RuntimeError("The HTTP server owns the listening socket")
        super().__init__(create_server=never_started, handler=handler)
        self._is_serving = is_serving

    def is_serving(self) -> bool:
        return self._is_serving()