"""Domain types shared by the repository layer and the HTTP layer."""

from __future__ import annotations

from dataclasses import dataclass, field


class DomainError(Exception):
    """Base class for errors that map to HTTP 4xx responses."""

    status_code = 400
    code = "bad_request"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotFound(DomainError):
    status_code = 404
    code = "not_found"


class Conflict(DomainError):
    status_code = 409
    code = "conflict"


@dataclass(frozen=True)
class Piece:
    """A contiguous span of one origin roll currently inside a stock roll."""

    seq: int
    position_mm: int
    origin_roll_id: int
    origin_start_mm: int
    length_mm: int

    @property
    def position_end_mm(self) -> int:
        return self.position_mm + self.length_mm

    @property
    def origin_end_mm(self) -> int:
        return self.origin_start_mm + self.length_mm


@dataclass(frozen=True)
class RollView:
    roll_id: int
    length_mm: int
    status: str
    is_origin: bool
    pieces: tuple[Piece, ...] = field(default=())


@dataclass(frozen=True)
class DefectHit:
    """An active defect hit in a current stock roll, expressed relative to it."""

    roll_id: int
    position_start_mm: int
    position_end_mm: int
    origin_roll_id: int
    origin_start_mm: int
    origin_end_mm: int
    defect_id: int
    defect_start_mm: int
    defect_end_mm: int


@dataclass(frozen=True)
class Amount:
    """Material of one origin roll, in the coordinates of that origin."""

    origin_roll_id: int
    origin_start_mm: int
    length_mm: int

    @property
    def origin_end_mm(self) -> int:
        return self.origin_start_mm + self.length_mm
