"""MCP server exposing Filechatter tools to MCP hosts (LM Studio, Claude Desktop, ...).

This is a thin stdio proxy: every tool call is forwarded over HTTP to the
Filechatter FastAPI server, which is the single process that owns the
SQLite/FAISS data. That means:

- Any number of MCP hosts can spawn this proxy concurrently without
  corrupting the index (each host launches its own copy).
- Startup is instant - no embedding model is loaded here.
- Permission settings changed in the web UI apply to the next tool call
  immediately, because enforcement happens centrally in the server.

The Filechatter server must be running (.\\rag.ps1 or python rag_server.py);
otherwise every tool returns a clear error message instead of failing.
"""
from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
from pathlib import Path
import signal
import sys
import time
from types import FrameType
from typing import Any

import requests
from mcp.server.fastmcp import FastMCP

import config

logger = logging.getLogger("filechatter.mcp")

# On Windows, Proactor + stdio pipes can emit noisy ConnectionResetError logs
# when MCP hosts terminate a session after their own timeout.
if os.name == "nt":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

SERVER_URL = os.getenv(
    "RAG_SERVER_URL",
    f"http://{config.RAG_SERVER_HOST}:{config.RAG_SERVER_PORT}",
).rstrip("/")

# Directory ingests run as background jobs server-side, so most calls return
# quickly. Single-file ingest of a large PDF can legitimately take a while.
DEFAULT_TIMEOUT = int(os.getenv("RAG_TOOL_TIMEOUT", "60"))
INGEST_FILE_TIMEOUT = int(os.getenv("RAG_INGEST_FILE_TIMEOUT", "300"))

INSTRUCTIONS = (
    "Use these tools to search a local document index and manage indexed sources. "
    "Prefer search_documents for grounded retrieval before answering questions. "
    "For large folders, use start_ingest_directory and poll get_ingest_status instead of "
    "a long-running ingest call. "
    f"All tools require the Filechatter server to be running at {SERVER_URL}."
)

mcp = FastMCP(
    "Filechatter",
    instructions=INSTRUCTIONS,
    json_response=True,
)


def _call(tool_name: str, arguments: dict[str, Any], timeout: int = DEFAULT_TIMEOUT) -> Any:
    """Forward a tool call to the Filechatter server."""
    try:
        response = requests.post(
            f"{SERVER_URL}/tools/{tool_name}",
            json={"arguments": arguments, "client": "mcp"},
            timeout=timeout,
        )
    except requests.exceptions.ConnectionError:
        logger.warning(
            "Backend connection failed: tool=%s server=%s. Proxy remains running; "
            "check the backend and retry. The request was not automatically replayed.",
            tool_name, SERVER_URL,
        )
        return {
            "status": "error",
            "message": (
                f"Filechatter server is not reachable at {SERVER_URL}. "
                "Start it first (.\\rag.ps1 or 'python rag_server.py'), then retry."
            ),
        }
    except requests.exceptions.Timeout:
        logger.warning(
            "Backend request timed out: tool=%s timeout=%ss. Proxy remains running; "
            "the operation may still be running on the backend. Not automatically replaying it.",
            tool_name, timeout,
        )
        return {
            "status": "error",
            "message": f"Filechatter server did not answer within {timeout}s for tool '{tool_name}'.",
        }

    if response.status_code != 200:
        logger.warning("Backend returned HTTP %s: tool=%s", response.status_code, tool_name)
        detail: Any
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        return {"status": "error", "message": f"Tool '{tool_name}' failed: {detail}"}

    payload = response.json()
    return payload.get("result", payload)


def search_documents(
    query: str, collection_name: str = "all", source: str | None = None, capture_year: int | None = None
) -> Any:
    """Search the local RAG index and return the most relevant chunks."""
    return _call(
        "search_documents",
        {"query": query, "collection_name": collection_name, "source": source, "capture_year": capture_year},
    )


def read_document(
    source: str, collection_name: str = "all", offset: int = 0, limit: int = 20
) -> Any:
    """Read indexed chunks in document order; continue with next_offset until has_more is false."""
    return _call(
        "read_document",
        {"source": source, "collection_name": collection_name, "offset": offset, "limit": limit},
    )


def list_sources(collection_name: str = "all") -> Any:
    """List indexed sources and chunk counts in the local store."""
    return _call("list_sources", {"collection_name": collection_name})


def get_document_support() -> Any:
    """Report which document formats are currently ingest-ready and which optional dependencies are missing."""
    return _call("get_document_support", {})


def ingest_file(path: str, collection_name: str = "all") -> Any:
    """Index a single supported file into the local store."""
    return _call(
        "ingest_file",
        {"path": path, "collection_name": collection_name},
        timeout=INGEST_FILE_TIMEOUT,
    )


def start_ingest_directory(path: str, recursive: bool = True, collection_name: str = "all") -> Any:
    """Start indexing a directory in the background and return a job id for progress polling.

    Poll get_ingest_status(job_id) until status becomes 'completed', 'failed', or 'cancelled'."""
    return _call(
        "start_ingest_directory",
        {"path": path, "recursive": recursive, "collection_name": collection_name},
    )


def stop_ingest_directory(job_id: str) -> Any:
    """Stop a queued job or request a running job to stop after its current file or discovery."""
    return _call("stop_ingest_directory", {"job_id": job_id})


def get_ingest_status(job_id: str = "") -> Any:
    """Return the progress of a background ingest job. Omit job_id to inspect the active job."""
    return _call("get_ingest_status", {"job_id": job_id})


def get_ingest_log(job_id: str, tail_lines: int = 200) -> Any:
    """Return the tail of the ingest log file for a given job id."""
    return _call(
        "get_ingest_log",
        {"job_id": job_id, "tail_lines": tail_lines},
    )


def clear_index(confirm: bool = False, collection_name: str = "all", source: str = "") -> Any:
    """Clear the local index.

    - Set confirm=true to perform deletion.
    - Provide source to clear only one document.
    - Omit source to clear an entire collection (or all collections).
    """
    return _call(
        "clear_index",
        {"confirm": confirm, "collection_name": collection_name, "source": source},
    )


# All tools this proxy can expose. Which ones are actually registered depends
# on the server's permission settings (denied tools stay invisible).
ALL_TOOLS = {
    "search_documents": search_documents,
    "read_document": read_document,
    "list_sources": list_sources,
    "get_document_support": get_document_support,
    "ingest_file": ingest_file,
    "start_ingest_directory": start_ingest_directory,
    "stop_ingest_directory": stop_ingest_directory,
    "get_ingest_status": get_ingest_status,
    "get_ingest_log": get_ingest_log,
    "clear_index": clear_index,
}


def _fetch_visible_tool_names() -> set[str] | None:
    """Ask the server which tools are not denied. Returns None if the server
    is unreachable, meaning 'register everything and let the server enforce at
    call time' so tools are not silently missing when the proxy starts first."""
    try:
        response = requests.get(f"{SERVER_URL}/tools", params={"visible": "true"}, timeout=10)
        if response.status_code != 200:
            logger.warning(
                "Tool visibility lookup returned HTTP %s; advertising all tools. "
                "Backend permissions still apply to every call.",
                response.status_code,
            )
            return None
        return {tool["name"] for tool in response.json().get("tools", [])}
    except requests.exceptions.RequestException as exc:
        logger.warning(
            "Tool visibility lookup failed (%s) at %s; advertising all tools. "
            "Backend permissions still apply to every call.",
            type(exc).__name__, SERVER_URL,
        )
        return None


def register_tools() -> list[str]:
    """Register the permitted tools with the MCP server. Denied tools are not
    advertised to the host. Visibility is decided at startup; changing it
    requires the host to reconnect/restart. Server-side enforcement is always
    live regardless of what is advertised here."""
    visible = _fetch_visible_tool_names()
    names = sorted(ALL_TOOLS) if visible is None else [n for n in ALL_TOOLS if n in visible]
    for name in names:
        mcp.add_tool(ALL_TOOLS[name])
    return names


def _configure_logging() -> None:
    # stdout is exclusively for MCP JSON-RPC messages.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s pid=%(process)d] %(message)s",
        stream=sys.stderr,
        force=True,
    )
    log_path = Path(__file__).resolve().parent / "logs" / f"mcp-proxy-{os.getpid()}.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(log_path, encoding="utf-8")
    except OSError:
        logger.warning("Cannot open proxy log %s; logging to stderr only.", log_path, exc_info=True)
    else:
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s [%(name)s pid=%(process)d] %(message)s"
        ))
        logging.getLogger().addHandler(handler)
        logger.info("Persistent proxy log: %s", log_path)


def _handle_termination(signum: int, _frame: FrameType | None) -> None:
    logger.warning("Received %s from the host or operating system.", signal.Signals(signum).name)
    raise SystemExit(128 + signum)


def main() -> int:
    _configure_logging()
    started = time.monotonic()
    logger.info(
        "Starting MCP stdio proxy: parent_pid=%s python=%s backend=%s. "
        "This process is separate from the RAG HTTP server.",
        os.getppid(), sys.version.split()[0], SERVER_URL,
    )
    try:
        faulthandler.enable()
    except (OSError, RuntimeError, ValueError):
        logger.warning("Cannot enable native crash tracebacks on stderr.", exc_info=True)
    previous_sigterm = signal.signal(signal.SIGTERM, _handle_termination)
    try:
        names = register_tools()
        logger.info("Registered %s tools; starting MCP stdio transport.", len(names))
        mcp.run()
        logger.info(
            "MCP stdio transport returned normally (usually the host closed stdin/EOF). "
            "If unexpected after sleep/resume, reconnect or restart Filechatter in the MCP host; "
            "a closed stdio connection cannot be reattached by this process."
        )
        return 0
    except KeyboardInterrupt:
        logger.info("MCP proxy interrupted (Ctrl+C/SIGINT).")
        return 130
    except SystemExit as exc:
        logger.info("MCP proxy requested exit: code=%s.", exc.code)
        raise
    except Exception:
        logger.exception("MCP proxy failed; reconnect or restart Filechatter in the MCP host.")
        return 1
    finally:
        logger.info("MCP proxy stopping: elapsed=%.1fs.", time.monotonic() - started)
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == "__main__":
    raise SystemExit(main())
