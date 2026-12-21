from enum import Enum
from typing import Callable, Any


class Protocol(Enum):
    Get = "GET"
    Put = "PUT"
    Post = "POST"

    def __call__(self, func) -> Callable[..., Any]:
        func.protocol = self
        return func
