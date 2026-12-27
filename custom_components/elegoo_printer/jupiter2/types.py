"""Typed dictionaries for the Jupiter 2 ("Elegoo5") HTTP protocol payloads."""

from typing import Any, TypedDict


class JupiterInfo(TypedDict, total=False):
    """The printer's GET /info response."""

    success: bool
    id: str
    name: str
    timeStamp: int
    camera: bool
    firmwareVersion: str
    model: str
    ip: str
    mac: str
    resolution: str
    xyz_size: str
    network_type: str


class JupiterPrintInfo(TypedDict, total=False):
    """The PrintInfo block inside GET /status."""

    Status: int
    Filename: str
    CurrentLayer: int
    TotalLayer: int
    CurrentTicks: int
    LeftTicks: int


class JupiterStatus(TypedDict, total=False):
    """The printer's GET /status response."""

    success: bool
    status: dict[str, Any]


class JupiterFileEntry(TypedDict, total=False):
    """One file in the printer's local storage listing."""

    name: str
    size: int
    time: str
    type: str


class JupiterFileList(TypedDict, total=False):
    """The printer's GET /api/files response."""

    success: bool
    files: list[Any]


class JupiterSpace(TypedDict, total=False):
    """The printer's GET /api/space response: free bytes on the printer."""

    success: bool
    space: int


class JupiterCamera(TypedDict, total=False):
    """The printer's GET /api/printer/livecamera response."""

    success: bool
    rtsp_url: str
