from typing import List, Dict
from os import path, listdir, readlink


class DirectoryWalker:
    root_path: str

    def __init__(self, root_path: str):
        self.root_path = path.abspath(root_path)

    def __walk__(self, path_to_walk: str) -> List[str]:
        items : List[str] = []
        for item in listdir(path_to_walk):
            new_path = path.join(path_to_walk, item)
            if path.isdir(new_path):
                items.extend(self.__walk__(new_path))
            else:
                items.append(new_path)
        return items

    def load_path(self, target_path: str) -> Dict[str, str]:
        self.__ensure_path_valid__(target_path)
        items = self.__walk__(target_path)
        result: Dict[str, str] = {}
        for item in items:
            name = path.basename(item).split(".")[0]
            result[name] = f"PATH|{item}"
        return result

    def __ensure_path_valid__(self, path_to_check: str) -> None:
        """
        Ensures the path_to_check is within the root_path and is available. Throws if not.
        :param path_to_check: The path to check.
        :return: None
        """
        real_path = path.abspath(path_to_check)
        if path.islink(real_path):
            real_path = path.abspath(readlink(real_path))
        if not path.exists(real_path):
            raise FileNotFoundError(f"Path {path_to_check} does not exist")
        if path.commonpath([self.root_path, real_path]) != self.root_path:
            raise Exception(f"Path {path_to_check} is outside of allowed path of {self.root_path}")
