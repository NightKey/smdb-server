from dataclasses import dataclass
from typing import Dict


@dataclass
class UrlData:
    path: str
    query: Dict[str, str]
    fragment: str
    data: bytes
    source_address: str
    source_port: int
    headers: Dict[str, str]

    def __str__(self) -> str:
        return f"UrlData({self.source_address}:{self.source_port})[{self.path} path params: {self.query}, fragment: {self.fragment}, data: {self.data} ]"