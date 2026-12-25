"""
Interactive AI Copilot & REV CHAT endpoints.
Includes session management, Python execution sandbox, non-streaming query, and SSE token-by-token streaming.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
import openai
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from src.ui.services.copilot_context import _build_copilot_context_and_tools
from src.ui.state import get_db as _get_db, init_db as _init_db

logger = logging.getLogger("ui_server")

router = APIRouter(tags=["copilot"])

from src.ui.services.watchlist_intent import watchlist_query as _watchlist_query


_FORCE_LIVE_TOOL_RE = re.compile(
    r"\b(wrong|wrrong|mistake|missed|why did|what happened|today|latest|news|resign|earnings|yesterday|last week|broke|cross(?:ed)?|trigger(?:ed)?|stop(?:ped)?|target|5m|intraday)\b",
    re.I,
)
_DEFINITION_Q_RE = re.compile(r"^\s*what (?:is|are) (?:a|an|the)\b", re.I)


def _should_force_live_tools(question: str, ticker_u: str) -> bool:
    tk = str(ticker_u or "").strip().upper()
    if tk in ("", "GENERAL", "AUTO", "NONE", "ALL"):
        return False
    q = question or ""
    if _DEFINITION_Q_RE.search(q):
        return False
    return bool(_FORCE_LIVE_TOOL_RE.search(q))


def _watchlist_action_answer(question: str) -> Optional[str]:
    """Deterministic Watchlist answer — bypasses the LLM so the rows cannot be hallucinated."""
    filters = _watchlist_query(question)
    if not filters:
        return None
    from src.clients.llm_client import get_watchlist_decisions_tool

    body = get_watchlist_decisions_tool(
        action=filters["action"],
        verdict=filters["verdict"],
        status=filters["status"],
        lane=filters["lane"],
        cap=40,
    )
    header = (
        "**Deterministic Watchlist answer — no LLM synthesis.** "
        "Source: `/api/watch-targets` + `reports/<date>/<TICKER>_report.json` `decision.label`.\n\n"
    )
    return header + body


def _make_async_openai_client(
    base_url: str,
    api_key: str,
    default_headers: Optional[dict] = None,
) -> tuple[Any, httpx.AsyncClient]:
    """
    Creates an AsyncOpenAI client backed by a tuned httpx.AsyncClient with active retries
    and transport-level connection recovery to prevent Cloudflare/OpenRouter idle socket drops
    (RemoteProtocolError / APIConnectionError: Connection error).
    """
    limits = httpx.Limits(
        max_keepalive_connections=10,
        max_connections=30,
        keepalive_expiry=60.0,
    )
    timeout = httpx.Timeout(
        connect=30.0,
        read=300.0,
        write=60.0,
        pool=30.0,
    )
    transport = httpx.AsyncHTTPTransport(retries=3, limits=limits)
    http_client = httpx.AsyncClient(transport=transport, timeout=timeout)
    client_kwargs: dict[str, Any] = {
        "base_url": base_url,
        "api_key": api_key,
        "timeout": 300,
        "http_client": http_client,
        "max_retries": 3,
    }
    if default_headers:
        client_kwargs["default_headers"] = default_headers
    return openai.AsyncOpenAI(**client_kwargs), http_client


async def _open_stream_with_retries(client, create_kwargs, max_attempts=3):
    """
    Opens an LLM completion stream with automatic retry on transient socket/connection drops.
    Retries immediately on connection resets, RemoteProtocolError, and EOF read errors.
    """
    last_err = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await client.chat.completions.create(**create_kwargs)
        except Exception as ex:
            last_err = ex
            ex_str = str(ex).lower()
            is_conn_error = any(
                w in ex_str
                for w in ("connection", "remote", "protocol", "reset", "closed", "timeout", "econnreset", "broken pipe")
            )
            if is_conn_error and attempt < max_attempts:
                logger.warning(
                    f"[Copilot Stream] Transient connection failure on attempt {attempt}/{max_attempts}: {ex}. "
                    f"Retrying in {attempt * 0.8:.1f}s..."
                )
                await asyncio.sleep(attempt * 0.8)
                continue
            raise
    raise last_err


class CopilotChatRequest(BaseModel):
    question: Optional[str] = ""
    prompt: Optional[str] = None
    ticker: Optional[str] = None
    date: Optional[str] = None
    history: Optional[List[Dict[str, Any]]] = []
    session_id: Optional[str] = None
    board_context: Optional[str] = None
    image_data: Optional[str] = None


class SaveChatMessageRequest(BaseModel):
    session_id: str
    ticker: Optional[str] = "GENERAL"
    date: Optional[str] = None
    role: str
    content: str


class ExecutePythonRequest(BaseModel):
    code: str
    ticker: Optional[str] = "AMD"
    date: Optional[str] = None
    approved: bool = False


# A silent chat stream is a failure: when no token has arrived after this long the
# request is queued behind deep research on the shared GPU, and the user is told
# "GPU busy, queued" instead of watching an empty stream. A mid-stream stall past
# CHAT_STALL_BUSY_S raises the same notice (once; tokens clear it).
CHAT_FIRST_TOKEN_BUSY_S = 45.0
CHAT_STALL_BUSY_S = 60.0
# The stream's poll cadence: how often the not-yet-arrived chunk check runs (and how
# often the busy-notice budget is re-evaluated).
CHAT_WAIT_TICK_S = 3.0


def get_chat_llm_config() -> dict:
    """
    Resolves the LLM configuration for Copilot Chat.
    Priority:
      1. Explicit CHAT_PROVIDER override ('local' or 'openrouter' / 'cloud').
      2. If CHAT_OPEN_ROUTER_API_KEY or OPENROUTER_API_KEY is configured:
         Use OpenRouter (model from CHAT_MODEL or OPENROUTER_MODEL, e.g. z-ai/glm-5.3-flash).
      3. Fallback: Local llama.cpp / Qwen server on port 8000.
    """
    provider_override = (os.getenv("CHAT_PROVIDER") or "").strip().lower()

    if provider_override == "local":
        return {
            "provider": "local",
            "api_key": "sk-no-key-required",
            "base_url": os.getenv("LLM_LOCAL_URL", "http://127.0.0.1:8000/v1"),
            "model": None,
            "default_headers": None,
        }

    # OpenRouter primary if configured
    chat_key = (
        os.getenv("CHAT_OPEN_ROUTER_API_KEY")
        or os.getenv("CHAT_OPENROUTER_API_KEY")
        or os.getenv("OPENROUTER_API_KEY")
        or os.getenv("OPENROUTER_KEY")
    )
    if chat_key and chat_key.strip().lower() not in ("none", "false", "0"):
        raw_model = (
            os.getenv("CHAT_MODEL")
            or os.getenv("OPENROUTER_MODEL")
            or "openrouter/free"
        )
        model = raw_model.lstrip("=").strip() if raw_model else "openrouter/free"
        return {
            "provider": "openrouter",
            "api_key": chat_key.strip(),
            "base_url": "https://openrouter.ai/api/v1",
            "model": model,
            "default_headers": {
                "HTTP-Referer": "http://localhost:8050",
                "X-Title": "Stock Cockpit Copilot",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            },
        }

    # Local llama.cpp fallback
    local_url = os.getenv("LLM_LOCAL_URL", "http://127.0.0.1:8000/v1")
    return {
        "provider": "local",
        "api_key": "sk-no-key-required",
        "base_url": local_url,
        "model": None,
        "default_headers": None,
    }


def _save_turn_meta(session_id: str, ticker: str, provider: str, model: str,
                    latency_ms: float, tools: list, path: str = "stream",
                    prompt_tokens: int = None, completion_tokens: int = None):
    """Forward-only telemetry per copilot turn. Never raises — telemetry must not break chat."""
    try:
        import json as _json
        import sqlite3 as _sq
        from datetime import datetime as _dt

        from src.ui.state import db_path as _dbp
        conn = _sq.connect(str(_dbp()), timeout=10.0)
        try:
            conn.execute(
                "INSERT INTO copilot_turn_meta (session_id, ticker, provider, model, latency_ms,"
                " prompt_tokens, completion_tokens, tools, path, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (session_id, ticker, provider or "", model or "", round(latency_ms or 0, 1), prompt_tokens, completion_tokens,
                 _json.dumps([t.get("name", t) if isinstance(t, dict) else str(t) for t in (tools or [])]),
                 path, _dt.now().isoformat(timespec="seconds")))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _save_chat_turn(session_id: str, ticker: str, date_str: str, role: str, content: str):
    """Saves a chat message turn directly to SQLite database."""
    try:
        _init_db()
        with _get_db() as conn:
            c = conn.cursor()
            c.execute(
                "INSERT INTO copilot_chat_history (session_id, ticker, date, role, content, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, (ticker or "GENERAL").upper(), date_str or datetime.now().strftime("%Y-%m-%d"), role, content, datetime.now(timezone.utc).isoformat())
            )
            conn.commit()
    except Exception as e:
        logger.debug(f"Error saving chat turn: {e}")


_META_TOOL_RE = re.compile(
    r"\b(what tools|which tools|tools did (?:you|u) run|tools (?:you|u) used|tool calls|did (?:you|u) hallucinate|what did (?:you|u) actually run|what did (?:you|u) run)\b",
    re.IGNORECASE,
)


def _previous_tool_record(session_id: str) -> Optional[dict]:
    """The previous assistant turn's authoritative tool record (None if no assistant turn)."""
    try:
        _init_db()
        with _get_db() as conn:
            row = conn.execute(
                "SELECT content FROM copilot_chat_history WHERE session_id = ? AND role = 'assistant' "
                "AND content NOT LIKE '<!-- meta:tool_record -->%' "
                "AND content NOT LIKE 'Tools actually executed in your previous turn:%' "
                "AND content NOT LIKE 'No tools were executed in your previous turn.%' "
                "ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        if not row:
            return None
        m = re.search(r"<!--\s*tools:\s*(\{.*?\})\s*-->", row[0], re.DOTALL)
        if not m:
            return {}
        return json.loads(m.group(1))
    except Exception:
        return None


def _format_tool_record_answer(question: str, record: Optional[dict]) -> Optional[str]:
    """Deterministic answer to 'what tools did you run' / 'did you hallucinate'.

    The model's self-report is unreliable; the server's `<!-- tools -->` record is not.
    """
    if not _META_TOOL_RE.search(question or ""):
        return None
    tools = (record or {}).get("tools") or []
    if not tools:
        record_text = "No tools were executed in your previous turn."
    else:
        parts = [f"{t.get('name')} ({int(t.get('ms', 0))}ms, {t.get('chars', 0)} chars)" for t in tools]
        record_text = "Tools actually executed in your previous turn: " + "; ".join(parts) + "."
    if re.search(r"hallucinate", question or "", re.IGNORECASE):
        return (
            f"{record_text}\n\n"
            "That record is written by the server, not by the model, so it is authoritative. "
            "Any screener/price/entry claim in my previous answer that is not backed by those tool results "
            "or the pre-built desk context was unverified. Do not rely on the model's own claim of which tools ran."
        )
    return record_text


def _tool_record_answer(question: str, session_id: str) -> Optional[str]:
    return _format_tool_record_answer(question, _previous_tool_record(session_id))


def _provenance_footer(date_str: str, tools: list) -> str:
    """Deterministic grounding footer: screener manifest state + tools actually executed."""
    from src.ui.services.copilot_context import _screener_status_summary
    status = _screener_status_summary(date_str)
    names = ", ".join(dict.fromkeys(t.get("name") for t in tools if t.get("name"))) if tools else "none"
    return f"\n\n---\n_Data: {status} · tools: {names}_"


@router.get("/api/copilot/chats/sessions")
def get_copilot_chat_sessions_endpoint(days: int = 15, ticker: Optional[str] = None):
    """Returns prior chat sessions from the last N days (default 15 days), ordered by most recent."""
    _init_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with _get_db() as conn:
        c = conn.cursor()
        query = """
            SELECT session_id, ticker, date, role, content, created_at
            FROM copilot_chat_history
            WHERE created_at >= ?
        """
        params = [cutoff]
        if ticker and ticker not in ("ALL", "GENERAL", ""):
            query += " AND ticker = ?"
            params.append(ticker.upper())
        query += " ORDER BY id ASC"
        
        rows = c.execute(query, params).fetchall()
        
        sessions_map = {}
        for r in rows:
            sid = r["session_id"]
            if sid not in sessions_map:
                sessions_map[sid] = {
                    "session_id": sid,
                    "ticker": r["ticker"],
                    "date": r["date"],
                    "first_prompt": r["content"] if r["role"] == "user" else "Chat Session",
                    "last_snippet": r["content"][:140],
                    "message_count": 0,
                    "created_at": r["created_at"],
                    "updated_at": r["created_at"]
                }
            sess = sessions_map[sid]
            sess["message_count"] += 1
            sess["updated_at"] = r["created_at"]
            if r["role"] == "user" and sess["first_prompt"] == "Chat Session":
                sess["first_prompt"] = r["content"]
            sess["last_snippet"] = r["content"][:140]

        res = sorted(list(sessions_map.values()), key=lambda s: s["updated_at"], reverse=True)
        return {"sessions": res, "days": days}


@router.get("/api/copilot/chats/history")
def get_copilot_chat_history_endpoint(session_id: Optional[str] = None, ticker: Optional[str] = None, date: Optional[str] = None):
    """Returns all stored messages for a specific session or most recent session for ticker/date."""
    _init_db()
    with _get_db() as conn:
        c = conn.cursor()
        if session_id:
            rows = c.execute(
                "SELECT id, session_id, ticker, date, role, content, created_at FROM copilot_chat_history WHERE session_id = ? ORDER BY id ASC",
                (session_id,)
            ).fetchall()
        elif ticker:
            q = "SELECT session_id FROM copilot_chat_history WHERE ticker = ?"
            p = [ticker.upper()]
            if date:
                q += " AND date = ?"
                p.append(date)
            q += " ORDER BY id DESC LIMIT 1"
            latest_sess = c.execute(q, p).fetchone()
            if latest_sess:
                target_sid = latest_sess["session_id"]
                rows = c.execute(
                    "SELECT id, session_id, ticker, date, role, content, created_at FROM copilot_chat_history WHERE session_id = ? ORDER BY id ASC",
                    (target_sid,)
                ).fetchall()
                session_id = target_sid
            else:
                rows = []
        else:
            rows = []
        
        messages = [dict(r) for r in rows]
        return {"messages": messages, "session_id": session_id}


@router.post("/api/copilot/chats/save")
def save_copilot_chat_endpoint(req: SaveChatMessageRequest):
    """Explicitly saves a chat message turn to SQLite."""
    _save_chat_turn(req.session_id, req.ticker, req.date, req.role, req.content)
    return {"status": "ok"}


@router.post("/api/copilot/execute-python")
def copilot_execute_python_endpoint(req: ExecutePythonRequest):
    """Executes sandboxed Python code with explicit user approval required."""
    if not req.approved:
        return {
            "success": False,
            "output": None,
            "error": "Execution denied: explicit user approval required for Python code execution.",
            "ticker": req.ticker,
            "duration_ms": 0.0,
        }
    from src.clients.llm_client import execute_python_code_tool
    t0 = time.time()
    res = execute_python_code_tool(code=req.code, ticker=req.ticker or "AMD", date_str=req.date)
    duration_ms = (time.time() - t0) * 1000
    is_err = isinstance(res, str) and (res.startswith("Python Execution Error:") or res.startswith("Security Error:"))
    return {
        "success": not is_err,
        "output": res,
        "error": res if is_err else None,
        "ticker": req.ticker,
        "duration_ms": round(duration_ms, 2)
    }



@router.delete("/api/copilot/chats/session/{session_id}")
def delete_copilot_chat_session_endpoint(session_id: str):
    """Deletes an entire chat session from SQLite."""
    _init_db()
    with _get_db() as conn:
        c = conn.cursor()
        c.execute("DELETE FROM copilot_chat_history WHERE session_id = ?", (session_id,))
        conn.commit()
    return {"status": "ok", "deleted_session_id": session_id}


@router.post("/api/copilot/chat")
def copilot_chat_endpoint(req: CopilotChatRequest):
    """
    Interactive Copilot Q&A endpoint supporting dossier-specific follow-ups,
    live price quotes, options chain lookups, and general market analysis.
    """
    try:
        from src.clients.llm_client import query_local_llm
        
        question_val = (req.question or req.prompt or "").strip()
        routed = _watchlist_action_answer(question_val)
        if routed:
            routed_ticker = (req.ticker or "").strip().upper()
            routed_date = req.date or ""
            session_id = req.session_id or f"sess_{routed_ticker or 'GENERAL'}_{routed_date}_{uuid.uuid4().hex[:8]}"
            _save_chat_turn(session_id, routed_ticker, routed_date, "user", question_val)
            _save_chat_turn(session_id, routed_ticker, routed_date, "assistant", routed)
            return {
                "answer": routed,
                "ticker": routed_ticker,
                "date": routed_date,
                "session_id": session_id,
                "tools": ["get_watchlist_decisions"],
            }
        system_prompt, messages, user_prompt, ticker_u, date_str = _build_copilot_context_and_tools(
            question=question_val,
            explicit_ticker=req.ticker,
            date_str=req.date,
            history=req.history,
            session_id=req.session_id,
            board_context=req.board_context,
        )

        session_id = req.session_id or f"sess_{ticker_u}_{date_str}_{uuid.uuid4().hex[:8]}"
        _save_chat_turn(session_id, ticker_u, date_str, "user", question_val)

        chat_cfg = get_chat_llm_config()
        if chat_cfg["provider"] == "openrouter":
            try:
                response_text = query_local_llm(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    messages=messages,
                    use_tools=True,
                    use_openrouter=True,
                    model=chat_cfg["model"],
                    max_tokens=8192,
                    chat_ticker=ticker_u,
                    date_str=date_str,
                )
            except Exception as llm_err:
                response_text = f"⚠️ **OpenRouter Chat Error:** {llm_err}"
        else:
            # Fast check if local LLM port 8000 is listening
            llm_alive = False
            import socket
            try:
                with socket.create_connection(("127.0.0.1", 8000), timeout=0.6):
                    llm_alive = True
            except Exception:
                llm_alive = False

            if not llm_alive:
                response_text = "⚠️ **Local LLM Server on Port 8000 is currently offline.**\n\nPlease start the local Qwen server via `scripts\\launchers\\start_llm_server.bat` (or `start_market.bat`) to ask follow-up questions."
            else:
                try:
                    response_text = query_local_llm(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        messages=messages,
                        use_tools=True,
                        use_openrouter=False,
                        max_tokens=4096,
                        chat_ticker=ticker_u,
                        date_str=date_str,
                    )
                except Exception as llm_err:
                    response_text = f"⚠️ **LLM Inference Error:** {llm_err}"

        from src.clients.llm_client import _clean_llm_response
        response_text = _clean_llm_response(response_text)
        try:
            from src.logic.anti_hallucination import sanitize_covered_call_sizing

            response_text, _cc_v = sanitize_covered_call_sizing(response_text)
            if _cc_v:
                logger.warning(f"[COPILOT CC SIZING CLAMP] {session_id} - {_cc_v}")
        except Exception as _cc_err:
            logger.debug(f"[COPILOT CC SIZING CLAMP] Skipped: {_cc_err}")
        _save_chat_turn(session_id, ticker_u, date_str, "assistant", response_text)

        return {
            "answer": response_text,
            "ticker": ticker_u,
            "date": date_str,
            "session_id": session_id,
        }
    except Exception as e:
        logger.error(f"Error in copilot chat: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


class _AlwaysConnected:
    """The generation runs detached from the HTTP connection, so it never sees a disconnect."""

    async def is_disconnected(self) -> bool:
        return False


_DETACHED_TASKS: set = set()


async def _detached_stream(gen):
    """Run `gen` as its own task and relay its events; the task finishes (and saves the answer)
    even when the browser leaves the page and this relay is cancelled."""
    queue: asyncio.Queue = asyncio.Queue()

    async def pump():
        try:
            async for item in gen:
                queue.put_nowait(item)
        except Exception as e:
            logger.error(f"Detached chat generation failed: {e}", exc_info=True)
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(pump())
    _DETACHED_TASKS.add(task)
    task.add_done_callback(_DETACHED_TASKS.discard)
    while True:
        item = await queue.get()
        if item is None:
            return
        yield item


@router.post("/api/copilot/chat/stream")
async def copilot_chat_stream_endpoint(req: CopilotChatRequest, request: Request):
    """
    Real-time Server-Sent Events (SSE) token-by-token streaming endpoint for REV CHAT.
    Provides fast, conversational market intelligence, live options chains, real-time quotes, and on-demand scrapes.
    Persists all turns into SQLite copilot_chat_history.
    Supports WYSIWYG board telemetry and multimodal vision input (Qwen 27B --mmproj).
    """
    request = _AlwaysConnected()
    try:
        question_text = (req.question or req.prompt or "").strip()
        if not question_text and req.image_data:
            question_text = "Please analyze this attached chart / snapshot and provide actionable trade execution guidance."
        elif not question_text:
            question_text = "Provide a summary of current market status and actionable setups."

        initial_ticker = (req.ticker or "").strip().upper()
        session_id = req.session_id or f"sess_{initial_ticker or 'GENERAL'}_{uuid.uuid4().hex[:8]}"

        # Meta questions about tool usage are answered from the server's tool record, not the model.
        _meta_answer = _tool_record_answer(question_text, session_id)
        if _meta_answer is not None:
            _save_chat_turn(session_id, initial_ticker, req.date, "user", question_text)
            _save_chat_turn(session_id, initial_ticker, req.date, "assistant", f"<!-- meta:tool_record -->\n\n{_meta_answer}")

            async def _meta_stream():
                yield f"data: {json.dumps({'token': _meta_answer})}\n\n"
                yield f"data: {json.dumps({'done': True, 'session_id': session_id, 'tools': []})}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(_meta_stream(), media_type="text/event-stream")

        from starlette.concurrency import run_in_threadpool
        _routed_answer = await run_in_threadpool(_watchlist_action_answer, question_text)
        if _routed_answer is not None:
            _save_chat_turn(session_id, initial_ticker, req.date, "user", question_text)
            _save_chat_turn(session_id, initial_ticker, req.date, "assistant", _routed_answer)

            async def _routed_stream():
                yield f"data: {json.dumps({'status': 'connecting', 'ticker': initial_ticker, 'session_id': session_id})}\n\n"
                yield f"data: {json.dumps({'token': _routed_answer})}\n\n"
                yield f"data: {json.dumps({'done': True, 'session_id': session_id, 'tools': ['get_watchlist_decisions']})}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(_routed_stream(), media_type="text/event-stream")

        async def token_generator():
            # 1. Immediately yield initial connection event with session_id so client can track/recover in <50ms
            yield f"data: {json.dumps({'status': 'connecting', 'ticker': initial_ticker, 'session_id': session_id})}\n\n"

            if await request.is_disconnected():
                return

            from starlette.concurrency import run_in_threadpool
            _save_chat_turn(session_id, initial_ticker, req.date, "user", question_text)
            try:
                build_task = asyncio.create_task(run_in_threadpool(
                    _build_copilot_context_and_tools,
                    question=question_text,
                    explicit_ticker=req.ticker,
                    date_str=req.date,
                    history=req.history,
                    session_id=req.session_id,
                    board_context=req.board_context,
                ))
                while True:
                    done, _ = await asyncio.wait([build_task], timeout=2.0)
                    if not done:
                        if await request.is_disconnected():
                            build_task.cancel()
                            return
                        yield f"data: {json.dumps({'status': 'progress', 'step': 'Compiling market intelligence & quantitative context...'})}\n\n"
                    else:
                        system_prompt, messages, user_prompt, ticker_u, date_str = build_task.result()
                        break
            except Exception as ce:
                logger.error(f"Error compiling copilot context: {ce}", exc_info=True)
                _save_chat_turn(session_id, initial_ticker, req.date, "assistant", f"❌ Context compilation error: {ce}")
                yield f"data: {json.dumps({'error': f'Context compilation error: {ce}'})}\n\n"
                yield "data: [DONE]\n\n"
                return

            chat_cfg = get_chat_llm_config()
            is_openrouter = (chat_cfg["provider"] == "openrouter")

            if not is_openrouter:
                # Fast socket check for local port 8000
                import socket
                llm_alive = False
                try:
                    with socket.create_connection(("127.0.0.1", 8000), timeout=0.6):
                        llm_alive = True
                except Exception:
                    llm_alive = False

                if not llm_alive:
                    offline_msg = "⚠️ **Local LLM Server on Port 8000 is currently offline.**\n\nPlease start the local Qwen server via `scripts\\launchers\\start_llm_server.bat` to stream responses in real time."
                    yield f"data: {json.dumps({'token': offline_msg})}\n\n"
                    yield f"data: {json.dumps({'done': True, 'session_id': session_id})}\n\n"
                    yield "data: [DONE]\n\n"
                    _save_chat_turn(session_id, ticker_u, date_str, "assistant", offline_msg)
                    return

            if await request.is_disconnected():
                return

            client, http_client = _make_async_openai_client(
                base_url=chat_cfg["base_url"],
                api_key=chat_cfg["api_key"],
                default_headers=chat_cfg.get("default_headers"),
            )

            if is_openrouter:
                model_name = chat_cfg["model"]
            else:
                try:
                    models = await client.models.list()
                    model_name = models.data[0].id
                except Exception:
                    model_name = "gpt-4"

                # Fast check if local LLM port 8000 slots are under heavy prompt prefill or dual occupancy
                slot_notice = None
                try:
                    base_host = os.getenv("LLM_LOCAL_URL", "http://127.0.0.1:8000/v1").split("/v1")[0]
                    import urllib.request
                    with urllib.request.urlopen(f"{base_host}/slots", timeout=0.3) as s_resp:
                        s_data = json.loads(s_resp.read().decode("utf-8"))
                        heavy_prefill = any(
                            s.get("is_processing") and s.get("n_prompt_tokens", 0) > 8000
                            and s.get("n_prompt_tokens_processed", 0) < s.get("n_prompt_tokens", 0)
                            for s in s_data
                        )
                        all_busy = all(s.get("is_processing") for s in s_data) if s_data else False
                        if heavy_prefill:
                            slot_notice = "⚡ Deep Research context ingestion active on GPU Slot 1. Your chat is assigned to Slot 0 with shared GPU compute."
                        elif all_busy:
                            slot_notice = "⏳ Both GPU slots active. Request queued in Slot 0 — streaming will begin shortly."
                except Exception:
                    pass

                if slot_notice:
                    yield f"data: {json.dumps({'status': 'slot_notice', 'notice': slot_notice})}\n\n"

            yield f"data: {json.dumps({'status': 'provider', 'provider': chat_cfg['provider'], 'model': model_name or 'Qwen (Local GPU)'})}\n\n"

            # Multimodal Vision Payload (Qwen 27B Vision Projector or multimodal cloud)
            if req.image_data and messages:
                if messages[-1].get("role") == "user":
                    raw_user_content = messages[-1].get("content", "")
                    if isinstance(raw_user_content, str):
                        messages[-1]["content"] = [
                            {"type": "text", "text": raw_user_content},
                            {"type": "image_url", "image_url": {"url": req.image_data}}
                        ]

            from src.clients.llm_client import TOOLS, _probe_local_is_glimmer, execute_tool_call

            class _MockFunc:
                def __init__(self, name: str, arguments: str):
                    self.name = name
                    self.arguments = arguments

            class _MockToolCall:
                def __init__(self, id_str: str, name: str, arguments: str):
                    self.id = id_str
                    self.function = _MockFunc(name, arguments)

            full_answer_chunks = []
            answer_saved = False
            max_turns = 2
            turn = 0
            tools_enabled = True
            stream_response = None
            # A silent stream is a failure: if no token has arrived after this long the
            # request is queued behind deep research on the shared GPU, and the user is
            # told "GPU busy, queued" instead of watching an empty stream.
            stream_t0 = time.monotonic()
            first_token_t = None
            last_token_t = None
            busy_notice_sent = False
            generating_notice_sent = False
            all_executed_tool_records = []
            total_tool_ms = 0
            turn_started = time.monotonic()
            usage_tokens = {"prompt": None, "completion": None}

            try:
                while turn < max_turns:
                    turn += 1
                    tool_calls_acc = {}
                    turn_content_chunks = []
                    turn_reasoning_chunks = []
                    stream_t0 = time.monotonic()
                    first_token_t = None
                    last_token_t = None
                    busy_notice_sent = False
                    generating_notice_sent = False

                    # Force synthesis on final allowed turn
                    turn_tools_enabled = tools_enabled and (turn < max_turns)
                    if not turn_tools_enabled and tools_enabled:
                        tools_enabled = False
                        if messages and messages[-1].get("role") != "user":
                            messages.append({
                                "role": "user",
                                "content": (
                                    f"Data collection passes complete. Do not call any more tools or emit <tool_call> tags. "
                                    f"Now synthesize all findings and provide your direct, final markdown answer to the user's specific question: '{question_text}'. "
                                    f"CRITICAL: If the user holds active Schwab positions in {initial_ticker or 'this stock'}, analyze their EXACT holdings, contracts, strikes, and expirations. "
                                    f"Never output generic hypothetical text like 'If you hold shares... If you hold options...'. Address their real legs directly."
                                )
                            })

                    create_kwargs = {
                        "model": model_name,
                        "messages": messages,
                        "max_tokens": 8192 if is_openrouter else 4096,
                        "temperature": 0.2,
                        "stream": True,
                    }
                    if not is_openrouter:
                        _local_extra: Dict[str, Any] = {"cache_prompt": True}
                        if not _probe_local_is_glimmer():
                            _local_extra["chat_template_kwargs"] = {"enable_thinking": False}
                        create_kwargs["extra_body"] = _local_extra
                    else:
                        create_kwargs["extra_body"] = {
                            "include_reasoning": True,
                            "reasoning": {"max_tokens": 1000},
                            "provider": {"allow_fallbacks": True},
                        }

                    if turn_tools_enabled:
                        create_kwargs["tools"] = TOOLS
                        if turn == 1 and _should_force_live_tools(question_text, ticker_u):
                            _live_note = "Verify live bars, prior plan outcome, or fresh news via tools before answering — do not rely on cached report text alone."
                            if messages and messages[-1].get("role") == "user":
                                _last_c = messages[-1].get("content")
                                if isinstance(_last_c, list):
                                    messages[-1]["content"] = [*_last_c, {"type": "text", "text": _live_note}]
                                elif isinstance(_last_c, str) and _live_note not in _last_c:
                                    messages[-1]["content"] = f"{_last_c}\n\n[{_live_note}]"
                            create_kwargs["tool_choice"] = "required"
                        else:
                            create_kwargs["tool_choice"] = "auto"
                    elif not is_openrouter:
                        # On local llama.cpp server, keep tools with tool_choice='none' so the prompt template at token 0 stays identical and prefix cache hits 100%
                        create_kwargs["tools"] = TOOLS
                        create_kwargs["tool_choice"] = "none"

                    # The call itself blocks while the GPU has no free slot, before any token loop
                    # exists, so poll it and keep the user informed instead of a silent stream.
                    from src.utils import chat_priority

                    if not is_openrouter:
                        chat_priority.mark_waiting()
                    open_task = asyncio.create_task(_open_stream_with_retries(client, create_kwargs))
                    client_gone = False
                    while True:
                        opened, _ = await asyncio.wait([open_task], timeout=CHAT_WAIT_TICK_S)
                        if opened:
                            if not is_openrouter:
                                chat_priority.clear()
                            break
                        if not is_openrouter:
                            chat_priority.mark_waiting()
                        if await request.is_disconnected():
                            open_task.cancel()
                            if not is_openrouter:
                                chat_priority.clear()
                            client_gone = True
                            break
                        if not busy_notice_sent and time.monotonic() - stream_t0 >= CHAT_FIRST_TOKEN_BUSY_S:
                            busy_notice_sent = True
                            busy_msg = (
                                "⏳ GPU busy, queued — deep research holds the GPU; your chat is queued and will stream as soon as a slot frees."
                                if not is_openrouter
                                else f"⏳ Waiting for response from OpenRouter ({model_name})..."
                            )
                            yield f"data: {json.dumps({'status': 'slot_notice', 'notice': busy_msg})}\n\n"
                        else:
                            yield ": ping\n\n"
                    if client_gone:
                        break
                    try:
                        stream_response = open_task.result()
                    except Exception as stream_call_err:
                        err_s = str(stream_call_err).lower()
                        if "reasoning" in err_s and "extra_body" in create_kwargs:
                            create_kwargs["extra_body"] = {"include_reasoning": True, "provider": {"allow_fallbacks": True}}
                            try:
                                stream_response = await _open_stream_with_retries(client, create_kwargs)
                            except Exception:
                                create_kwargs.pop("extra_body", None)
                                stream_response = await _open_stream_with_retries(client, create_kwargs)
                        elif create_kwargs.get("tool_choice") == "required" and any(k in err_s for k in ("400", "404", "tool_choice", "required")):
                            create_kwargs["tool_choice"] = "auto"
                            try:
                                stream_response = await _open_stream_with_retries(client, create_kwargs)
                            except Exception:
                                tools_enabled = False
                                create_kwargs.pop("tools", None)
                                create_kwargs.pop("tool_choice", None)
                                stream_response = await _open_stream_with_retries(client, create_kwargs)
                        elif tools_enabled and ("400" in err_s or "tool" in err_s):
                            tools_enabled = False
                            create_kwargs.pop("tools", None)
                            create_kwargs.pop("tool_choice", None)
                            stream_response = await _open_stream_with_retries(client, create_kwargs)
                        else:
                            raise

                    aiter = stream_response.__aiter__()
                    next_chunk_task = None
                    while True:
                        if next_chunk_task is None:
                            next_chunk_task = asyncio.create_task(aiter.__anext__())
                        done, _ = await asyncio.wait([next_chunk_task], timeout=CHAT_WAIT_TICK_S)
                        if not done:
                            if await request.is_disconnected():
                                next_chunk_task.cancel()
                                break
                            now_t = time.monotonic()
                            waiting_on_first = first_token_t is None
                            idle_for = now_t - (last_token_t or stream_t0)
                            if not busy_notice_sent and (
                                (waiting_on_first and now_t - stream_t0 >= CHAT_FIRST_TOKEN_BUSY_S)
                                or (not waiting_on_first and idle_for >= CHAT_STALL_BUSY_S)
                            ):
                                busy_notice_sent = True
                                busy_msg = (
                                    "⏳ GPU busy, queued — deep research holds the GPU; your chat is queued and will stream as soon as a slot frees."
                                    if not is_openrouter
                                    else f"⏳ Waiting for response from OpenRouter ({model_name})..."
                                )
                                yield f"data: {json.dumps({'status': 'slot_notice', 'notice': busy_msg})}\n\n"
                            if not full_answer_chunks and not generating_notice_sent:
                                generating_notice_sent = True
                                gen_msg = (
                                    f"⚡ Generating response via OpenRouter ({model_name})..."
                                    if is_openrouter
                                    else "⚡ Generating response on GPU Slot 0 (shared compute)..."
                                )
                                yield f"data: {json.dumps({'status': 'slot_notice', 'notice': gen_msg})}\n\n"
                            else:
                                yield ": ping\n\n"
                            continue
                        try:
                            chunk = next_chunk_task.result()
                            next_chunk_task = None
                        except StopAsyncIteration:
                            break
                        except (asyncio.CancelledError, GeneratorExit):
                            break
                        except Exception as chunk_read_err:
                            logger.warning(f"[Copilot Stream] Stream read terminated: {chunk_read_err}")
                            if full_answer_chunks:
                                # Prior tokens already streamed to user; conclude gracefully
                                break
                            raise

                        if await request.is_disconnected():
                            break
                        _u = getattr(chunk, "usage", None)
                        if _u is not None:
                            usage_tokens["prompt"] = (usage_tokens["prompt"] or 0) + (getattr(_u, "prompt_tokens", 0) or 0)
                            usage_tokens["completion"] = (usage_tokens["completion"] or 0) + (getattr(_u, "completion_tokens", 0) or 0)
                        if chunk.choices and len(chunk.choices) > 0:
                            delta = chunk.choices[0].delta
                            delta_content = getattr(delta, "content", None)
                            if delta_content:
                                now_t = time.monotonic()
                                if first_token_t is None:
                                    first_token_t = now_t
                                last_token_t = now_t
                                busy_notice_sent = False
                                turn_content_chunks.append(delta_content)
                                # Suppress streaming raw <tool_call>, <think>, and tool draft markup to client
                                is_tool_chunk = bool(
                                    "<tool_call>" in delta_content
                                    or "<function=" in delta_content
                                    or "<parameter=" in delta_content
                                    or "<think>" in delta_content
                                    or "</think>" in delta_content
                                    or re.search(r"(?i)\b(?:Plan of tool calls|fetch_[a-zA-Z0-9_]+|call:fetch_)\b", delta_content)
                                )
                                if not is_tool_chunk and not tool_calls_acc:
                                    full_answer_chunks.append(delta_content)
                                    yield f"data: {json.dumps({'token': delta_content})}\n\n"
                            reasoning_delta = getattr(delta, "reasoning", None) or getattr(delta, "reasoning_content", None)
                            if reasoning_delta:
                                now_t = time.monotonic()
                                if first_token_t is None:
                                    first_token_t = now_t
                                last_token_t = now_t
                                busy_notice_sent = False
                                turn_reasoning_chunks.append(reasoning_delta)
                                yield f"data: {json.dumps({'status': 'thinking', 'thought': reasoning_delta})}\n\n"
                            if hasattr(delta, "tool_calls") and delta.tool_calls:
                                for tc in delta.tool_calls:
                                    idx = tc.index
                                    if idx not in tool_calls_acc:
                                        tool_calls_acc[idx] = {"id": tc.id or f"call_{idx}_{turn}", "name": "", "arguments": ""}
                                    if tc.id:
                                        tool_calls_acc[idx]["id"] = tc.id
                                    if tc.function:
                                        if tc.function.name:
                                            tool_calls_acc[idx]["name"] += tc.function.name
                                        if tc.function.arguments:
                                            tool_calls_acc[idx]["arguments"] += tc.function.arguments

                    if stream_response is not None:
                        try:
                            await stream_response.close()
                        except Exception:
                            pass
                        stream_response = None

                    if await request.is_disconnected():
                        break

                    # If model emitted tool calls in raw text format rather than native JSON
                    if not tool_calls_acc and turn < max_turns:
                        from src.clients.llm_client import _parse_text_tool_calls
                        raw_turn_text = "".join(turn_content_chunks)
                        if not raw_turn_text.strip() and turn_reasoning_chunks:
                            raw_turn_text = "".join(turn_reasoning_chunks)
                        text_tcs = _parse_text_tool_calls(raw_turn_text)
                        if text_tcs:
                            for idx, tc in enumerate(text_tcs):
                                args_str = json.dumps(tc.function.arguments) if isinstance(tc.function.arguments, dict) else str(tc.function.arguments)
                                tool_calls_acc[idx] = {
                                    "id": tc.id,
                                    "name": tc.function.name,
                                    "arguments": args_str,
                                }

                    if not tool_calls_acc:
                        # Generation finished; no further tools needed
                        if not turn_content_chunks and turn_reasoning_chunks:
                            # If model only generated reasoning without content or tools, and turns remain,
                            # force a direct synthesis turn rather than dumping internal scratchpad!
                            if turn < max_turns:
                                logger.info(f"[Copilot Stream] Turn {turn} emitted reasoning only ({len(''.join(turn_reasoning_chunks))} chars). Forcing direct synthesis turn {turn + 1}...")
                                messages.append({
                                    "role": "user",
                                    "content": (
                                        f"Now provide your direct, final markdown answer to: '{question_text}'. "
                                        f"Do NOT output internal scratchpads, reasoning chains, or tool lists. Answer the user directly."
                                    )
                                })
                                continue
                            else:
                                # Clean reasoning fallback as absolute last resort
                                reasoning_fallback = "".join(turn_reasoning_chunks).strip()
                                reasoning_clean = re.sub(r"(?i)(?:^|\n)\s*(?:Plan of tool calls|Let me think|The user is asking|Drafting tools)[\s\S]*?(?=\n\n|\Z)", "", reasoning_fallback)
                                reasoning_clean = re.sub(r"(?i)(?:^|\n)\s*\d+\.\s+fetch_[a-zA-Z0-9_]+[^\n]*", "", reasoning_clean).strip()
                                reasoning_clean = re.sub(r"(?i)\b(?:execute_python_code|get_candles|fetch_[a-zA-Z0-9_]+)\s*\([\s\S]*?\)", "", reasoning_clean).strip()
                                if reasoning_clean and "<tool_call>" not in reasoning_clean:
                                    full_answer_chunks.append(reasoning_clean)
                                    yield f"data: {json.dumps({'token': reasoning_clean})}\n\n"
                        break

                    # Append assistant message with emitted tool calls
                    turn_content = "".join(turn_content_chunks)
                    asst_msg = {
                        "role": "assistant",
                        "content": turn_content if turn_content else None,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {"name": tc["name"], "arguments": tc["arguments"]}
                            }
                            for tc in tool_calls_acc.values()
                        ]
                    }
                    messages.append(asst_msg)
                    # Clear preliminary preamble chunks so they do not pollute the final synthesized answer
                    full_answer_chunks.clear()

                    # Inform UI of active tool execution (live timeline start)
                    tool_names = [tc["name"] for tc in tool_calls_acc.values() if tc.get("name")]
                    if tool_names:
                        yield f"data: {json.dumps({'status': 'tool_start', 'tools': tool_names, 'clear_tokens': True})}\n\n"

                    # Execute all tools concurrently in parallel threadpool
                    _tool_t0 = asyncio.get_event_loop().time()

                    async def _run_single_tool(tc_dict):
                        mock_tc = _MockToolCall(tc_dict["id"], tc_dict["name"], tc_dict["arguments"])
                        _t0 = asyncio.get_event_loop().time()
                        try:
                            tool_res = await asyncio.to_thread(execute_tool_call, mock_tc, date_str, False, ticker_u or initial_ticker or "")
                            res_str = str(tool_res) if tool_res is not None else "No output."
                            ok, err = True, None
                        except Exception as ex_tool:
                            res_str = f"Tool execution error: {ex_tool}"
                            ok, err = False, str(ex_tool)
                        return {
                            "role": "tool",
                            "tool_call_id": tc_dict["id"],
                            "name": tc_dict["name"],
                            "content": res_str,
                            "_ms": int((asyncio.get_event_loop().time() - _t0) * 1000),
                            "_ok": ok,
                            "_err": err,
                            "_chars": len(res_str),
                        }

                    async def _execute_all_tools():
                        return await asyncio.gather(*[_run_single_tool(tc) for tc in tool_calls_acc.values()])

                    tool_task = asyncio.create_task(_execute_all_tools())
                    while True:
                        done, _ = await asyncio.wait([tool_task], timeout=2.0)
                        if done:
                            tool_results = tool_task.result()
                            break
                        yield ": ping\n\n"
                    _tool_ms = int((asyncio.get_event_loop().time() - _tool_t0) * 1000)
                    for tr in tool_results:
                        messages.append({k: v for k, v in tr.items() if not k.startswith("_")})

                    # Live timeline completion (names, durations, ok/err) for the UI.
                    # The payload is hoisted out of the f-string: a replacement field spanning
                    # multiple lines is PEP 701 syntax (3.12+) and a SyntaxError on 3.10/3.11.
                    tool_done_payload = {
                        'status': 'tool_done',
                        'tools': [
                            {
                                'name': tr.get('name', ''),
                                'ms': tr.get('_ms', 0),
                                'ok': tr.get('_ok', True),
                                'chars': tr.get('_chars', 0),
                            }
                            for tr in tool_results
                        ],
                        'total_ms': _tool_ms,
                    }
                    all_executed_tool_records.extend(tool_done_payload['tools'])
                    total_tool_ms += _tool_ms
                    yield f"data: {json.dumps(tool_done_payload)}\n\n"

                from src.clients.llm_client import _clean_llm_response
                footer = ""
                raw_full = "".join(full_answer_chunks)
                complete_answer = _clean_llm_response(raw_full)
                was_cc_clamped = False
                if complete_answer and len(complete_answer) > 3:
                    try:
                        from src.logic.anti_hallucination import sanitize_covered_call_sizing

                        sanitized_ans, _cc_v = sanitize_covered_call_sizing(complete_answer)
                        if _cc_v and sanitized_ans != complete_answer:
                            logger.warning(f"[COPILOT STREAM CC SIZING CLAMP] {session_id} - {_cc_v}")
                            complete_answer = sanitized_ans
                            was_cc_clamped = True
                    except Exception as _cc_err:
                        logger.debug(f"[COPILOT STREAM CC SIZING CLAMP] Skipped: {_cc_err}")
                    footer = _provenance_footer(date_str, all_executed_tool_records)
                    complete_answer = complete_answer + footer
                    save_content = complete_answer
                    if all_executed_tool_records:
                        tools_meta = json.dumps({'tools': all_executed_tool_records, 'total_ms': total_tool_ms})
                        save_content = f"<!-- tools: {tools_meta} -->\n\n{complete_answer}"
                    try:
                        from src.logic.anti_hallucination import audit_llm_response
                        _audit = audit_llm_response(complete_answer)
                        if _audit.get("violations"):
                            logger.warning(f"[COPILOT ANTI-HALLUCINATION AUDIT] {session_id} - {_audit['violations']}")
                        elif _audit.get("warnings"):
                            logger.debug(f"[COPILOT ANTI-HALLUCINATION AUDIT] {session_id} - {_audit['warnings']}")
                    except Exception as e_aud:
                        logger.debug(f"[COPILOT ANTI-HALLUCINATION AUDIT] Skipped: {e_aud}")
                    _save_chat_turn(session_id, ticker_u, date_str, "assistant", save_content)
                    answer_saved = True

                if was_cc_clamped:
                    yield f"data: {json.dumps({'replace_content': complete_answer})}\n\n"
                elif footer:
                    yield f"data: {json.dumps({'token': footer})}\n\n"
                _save_turn_meta(session_id, ticker_u, chat_cfg.get("provider"), model_name,
                                (time.monotonic() - turn_started) * 1000, all_executed_tool_records,
                                prompt_tokens=usage_tokens["prompt"], completion_tokens=usage_tokens["completion"])
                yield f"data: {json.dumps({'done': True, 'session_id': session_id, 'tools': all_executed_tool_records, 'total_ms': total_tool_ms})}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as stream_err:
                if not (await request.is_disconnected()):
                    err_msg = f"⚠️ **Stream Error:** {stream_err}"
                    yield f"data: {json.dumps({'error': str(stream_err)})}\n\n"
                    yield "data: [DONE]\n\n"
                    _save_chat_turn(session_id, ticker_u, date_str, "assistant", err_msg)
                    answer_saved = True
            finally:
                from src.utils import chat_priority as _cp

                _cp.clear()
                if not answer_saved and full_answer_chunks:
                    import re as _re
                    partial = _re.sub(r"<tool_call>.*?</tool_call>|<function=.*?>.*?</function>|<parameter=.*?>.*?</parameter>|</?[a-zA-Z0-9_]+>", "", "".join(full_answer_chunks), flags=_re.DOTALL).strip()
                    if len(partial) > 20:
                        _save_chat_turn(session_id, ticker_u, date_str, "assistant", partial + "\n\n_(interrupted: you left the page before the answer finished)_")
                if stream_response is not None:
                    try:
                        await stream_response.close()
                    except Exception:
                        pass
                try:
                    await client.close()
                except Exception:
                    pass
                if 'http_client' in locals() and http_client is not None:
                    try:
                        await http_client.aclose()
                    except Exception:
                        pass

        return StreamingResponse(
            _detached_stream(token_generator()),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except Exception as e:
        logger.error(f"Error in copilot chat stream: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

