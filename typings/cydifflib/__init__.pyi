"""The part of cydifflib the warehouse uses; the package ships no type information."""

from collections.abc import Callable

class SequenceMatcher:
    def __init__(
        self,
        isjunk: Callable[[str], bool] | None = None,
        a: str = "",
        b: str = "",
        autojunk: bool = True,
    ) -> None: ...
    def ratio(self) -> float: ...
