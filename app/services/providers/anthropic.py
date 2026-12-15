import datetime as _dt
import json
import logging
import time
from collections.abc import AsyncIterator

import httpx
from fastapi import HTTPException

from app.models.chat import ChatRequest, ChatResponse

from .base import ProviderAdapter
from .reasoning import (
    anthropic_accepts_temperature,
    anthropic_output_config,
    anthropic_thinking_block,
)

logger = logging.getLogger(__name__)


class AnthropicAdapter(ProviderAdapter):
    """Anthropic Messages API — custom format, not OpenAI-compatible."""

    # Generation turns run a server-side tool loop that can pause and need
    # continuation; bound the replays so a pathological turn can't spin.
    _MAX_GENERATION_CONTINUATIONS = 4
    _GENERATION_TIMEOUT_S = 400.0  # per leg; see send_request

    @staticmethod
    def _is_build(request: ChatRequest) -> bool:
        """Does this turn build a file, on either lane?

        `generation` marks the provider sandbox lane. The contract lane
        does not set it — it ships a tool schema instead and renders the
        result here — but it takes just as long, and the 180s client
        default is below what we ourselves promise for the longest
        contract (170s for a test plan). Keying on the flag alone left
        the newer lane on the shorter clock.
        """
        return bool(request.generation
                    or getattr(request, "tools", None)
                    # Template lane: neither flag, and the call_type that
                    # names it is stamped after the response, so the
                    # router marks it on the way out instead.
                    or request.get_meta("build_lane"))

    async def send_request(self, request: ChatRequest) -> ChatResponse:
        body, headers = self._build_body(request)
        # Generation turns run a server-side sandbox loop with real runtime
        # variance (first live runs: 124s and 180s+) — the shared client's
        # 180s default sits INSIDE that envelope, so armed turns get their
        # own ceiling. Applies per continuation leg, not to the whole turn.
        timeout = self._GENERATION_TIMEOUT_S if self._is_build(request) else None
        status, data, raw_req, raw_resp = await self._post(
            self.base_url, body, headers, timeout=timeout
        )

        # pause_turn continuation: a server-side tool loop hit its
        # iteration limit mid-work. Re-send with the assistant content
        # appended and the same container so it resumes. No extra user
        # message — the API detects the trailing server_tool_use.
        #
        # Both build lanes need this, not just the sandbox one. A
        # contract turn carries its own tool schema and can also carry
        # web_search, and a paused contract turn ends with no
        # emit_artifact block at all: the lane finds no tool call,
        # falls back to text, and the user waits out a three minute
        # build for nothing. That is the shape of every other defect
        # this lane has had — behaviour keyed on `generation`, which it
        # deliberately does not set — so it keys on the build test.
        if self._is_build(request):
            replays = 0
            while (
                status == 200
                and data.get("stop_reason") == "pause_turn"
                and replays < self._MAX_GENERATION_CONTINUATIONS
            ):
                replays += 1
                cont = dict(body)
                container_id = (data.get("container") or {}).get("id")
                if container_id:
                    cont["container"] = container_id
                cont["messages"] = body["messages"] + [
                    {"role": "assistant", "content": data["content"]}
                ]
                status, data, raw_req, raw_resp = await self._post(
                    self.base_url, cont, headers, timeout=timeout
                )

        if status != 200:
            error_msg = "Unknown error"
            if "error" in data:
                error_msg = data["error"].get("message", str(data["error"]))
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "provider_error",
                    "message": f"anthropic: {error_msg}",
                    "details": {"status_code": status},
                },
            )

        # Anthropic returns content as array of blocks
        text_parts = [
            block["text"] for block in data.get("content", []) if block.get("type") == "text"
        ]
        if request.generation and text_parts:
            # A generation turn's content interleaves working narration with
            # tool blocks — reading the skill, fixing its own script errors —
            # which is not a chat bubble (SS field report, 2026-07-11). The
            # final text block is the model's closing summary; the full
            # working transcript stays in raw_response_json for logs and the
            # future curated narration stream.
            text = text_parts[-1]
        else:
            text = "\n".join(text_parts) if text_parts else ""

        # Capture the full usage block from the provider
        # Anthropic returns: input_tokens, output_tokens,
        # cache_creation_input_tokens, cache_read_input_tokens.
        # When web_search is enabled, also: server_tool_use.web_search_requests.
        raw_usage = data.get("usage", {})
        usage = self._flatten_usage(raw_usage)

        # Count web_search invocations from the content blocks. Anthropic
        # emits one `server_tool_use` block per search with name="web_search".
        # We mirror this into a top-level usage key so the chat router's
        # gate can increment the per-user counter without re-parsing the
        # raw content array.
        search_count = sum(
            1 for block in data.get("content", [])
            if block.get("type") == "server_tool_use"
            and block.get("name") == "web_search"
        )
        if search_count:
            usage["web_search_requests"] = search_count

        # Also capture response-level metadata
        if data.get("id"):
            usage["response_id"] = data["id"]
        if data.get("model"):
            usage["model_version"] = data["model"]
        if data.get("stop_reason"):
            usage["finish_reason"] = data["stop_reason"]

        return ChatResponse(
            text=text,
            input_tokens=raw_usage.get("input_tokens"),
            output_tokens=raw_usage.get("output_tokens"),
            model=request.model,
            provider=request.provider,
            usage=usage,
            raw_request_json=raw_req,
            raw_response_json=raw_resp,
        )

    def _build_body(self, request: ChatRequest) -> tuple[dict, dict]:
        """Build Anthropic request body and headers. Shared by stream and non-stream."""
        content_parts: list[dict] = []
        system_block, recall_part = _layout_for_references(request)
        if request.documents:
            # Documents passthrough (#359): app/services/documents.py has
            # already gated these to PDF on the managed Pro path; render
            # each as a native document block so vision sees layout.
            for doc in request.documents:
                block: dict = {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": doc.media_type,
                        "data": doc.data,
                    },
                }
                if doc.name:
                    block["title"] = doc.name
                content_parts.append(block)
            # Saved References resend the SAME bytes on every send of a chat
            # session (launch contract: resend, no server-side file store). A
            # cache breakpoint after the documents means repeat sends bill the
            # document tokens at cache-read rates instead of full input price.
            # Uses breakpoint 3 of 4 (system prefix + recall hold the first two;
            # with references riding, recall moves below them, see
            # _layout_for_references).
            content_parts[-1]["cache_control"] = {"type": "ephemeral"}
        if request.reference_text:
            ref_part: dict = {"type": "text", "text": request.reference_text}
            if not request.generation:
                # spare fourth breakpoint (Part 6): one bust at attach or
                # removal, cached reads every following turn. On armed
                # turns this part YIELDS — the generation breakpoint on
                # the final text part caches the prefix THROUGH this part,
                # which the sandbox loop re-reads every internal round.
                ref_part["cache_control"] = {"type": "ephemeral"}
            content_parts.append(ref_part)
        if recall_part:
            # After every cached reference block, never before one: see
            # _layout_for_references.
            content_parts.append(recall_part)
        if request.images:
            for img_b64 in request.images[:5]:
                content_parts.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/jpeg", "data": img_b64},
                })
        content_parts.extend(_user_text_parts(request, recall_part))

        max_tokens = request.max_tokens or 4096
        thinking = anthropic_thinking_block(
            request.reasoning, request.model,
            disabled=(request.thinking == "disabled"),
        )
        # All Anthropic reasoning-pickable models are on the effort path
        # (Opus 4.7, Sonnet 4.6, Mythos). They don't constrain max_tokens
        # against budget_tokens, so no lift needed. Haiku 4.5 is hidden
        # from the picker (manual budget_tokens path isn't user-friendly).

        body = {
            "model": request.model,
            "system": system_block,
            "messages": [{"role": "user", "content": content_parts}],
            "max_tokens": max_tokens,
        }
        if thinking:
            body["thinking"] = thinking
        # GP-controlled sampling temperature (e.g. low for reproducible structured
        # output). Anthropic requires temperature=1 when extended thinking is on,
        # so only send an explicit temperature when thinking is actually ON.
        # A `{"type": "disabled"}` block is truthy but leaves sampling free, so
        # it must not suppress the temperature the way an adaptive block does.
        #
        # From Opus 4.7 on, the parameter is gone entirely and ANY value is a
        # 400 — so the model gets a vote before the thinking rule does. Live
        # 2026-07-30: the template lane pins 0.2 in code, Pro routing had moved
        # to Sonnet 5 the day before, and every Pro file build died at the
        # provider with an empty 200 back to the client. Dropping the pin
        # costs reproducibility on those models; sending it costs the feature.
        if request.temperature is not None and not anthropic_accepts_temperature(
            request.model
        ):
            logger.info(
                "anthropic_temperature_dropped model=%s requested=%s call_type=%s",
                request.model, request.temperature,
                (request.metadata or {}).get("call_type"),
            )
        elif request.temperature is not None and (
            thinking is None or thinking.get("type") == "disabled"
        ):
            body["temperature"] = request.temperature
        # Effort-path models (Sonnet 4.6, Opus 4.7): attach output_config.effort
        # alongside `thinking: {type: "adaptive"}`. Per Anthropic's docs the
        # effort parameter is what controls thinking depth on these models;
        # legacy budget_tokens returns 400 on Opus 4.7.
        # The LANE's setting, not the block's type: on the 5.5 models a
        # thinking-free lane sends `between_tools` (Sonnet) or no block at
        # all (Opus), and each still needs its effort rule (2026-10-14).
        output_config = anthropic_output_config(
            request.reasoning, request.model,
            thinking_disabled=(request.thinking == "disabled"))
        if output_config:
            body["output_config"] = output_config

        # Web search tool — gated upstream by the chat router. The router
        # only sets search_enabled=True after passing tier + cap checks,
        # so the adapter trusts the flag and just attaches Anthropic's
        # native web_search_20250305 tool. max_uses bounds how many
        # searches a single turn can make (otherwise one query could
        # burn through the user's monthly cap).
        if request.get_meta("search_enabled"):
            body["tools"] = [
                {
                    "type": "web_search_20250305",
                    "name": "web_search",
                    "max_uses": 5,
                }
            ]

        # GP-supplied tools (artifact contract lane). Appended rather
        # than assigned so a search-enabled turn keeps its own tool.
        if getattr(request, "tools", None):
            body.setdefault("tools", []).extend(request.tools)
            if getattr(request, "tool_choice", None):
                body["tool_choice"] = request.tool_choice

        headers = self._build_headers()

        # Document generation (phase 2a). Gated upstream; the adapter arms
        # the execution sandbox + the four document skills, raises the
        # output ceiling, and — the 2a-spike-mandated part — puts a cache
        # breakpoint on the user content: the server-side tool loop re-reads
        # the whole prompt on every internal iteration, and caching it cut
        # the measured per-generation cost from $1.04 to $0.33.
        if request.generation:
            body["container"] = {"skills": [
                {"type": "anthropic", "skill_id": s, "version": "latest"}
                for s in ("xlsx", "pptx", "docx", "pdf")
            ]}
            # Toolchain steering: the first live docx (docx.js) produced a
            # file Word rejects while every lenient reader accepts it —
            # python-docx output is Word-derived and safe. Steering fixes
            # the source; the collection-side rebuild is the backstop.
            # Naming steering: generated files land in the user's saved
            # References, where five artifacts named alike are
            # indistinguishable (Scott 2026-07-14). The model knows the
            # content; the server supplies the date.
            _stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%m%d%y")
            body["system"] = list(body["system"]) + [{
                "type": "text",
                "text": ("Inside every file you create, exactly as in your "
                         "chat answer, never use an em dash or an en dash as "
                         "punctuation and never an arrow glyph: join a title "
                         "and its subtitle with a colon, set off an aside with "
                         "commas or parentheses, write a range as 'to'. A "
                         "dash in a table cell or a heading is the same "
                         "defect as a dash in chat. "
                         "When creating Word (.docx) files in the sandbox, "
                         "use the python-docx library, not docx.js "
                         "or hand-written OOXML; Word rejects their output. "
                         "For checklists, use plain paragraphs starting with "
                         "the ballot-box glyph, never checkbox glyphs inside "
                         "bulleted list items (double markers). Style the "
                         "document title as Title, sections as Heading 1-3. "
                         "Name every file you create so a person browsing a "
                         "folder immediately knows what it is: a short "
                         "lowercase subject slug from the actual content, "
                         "then a MMDDYY date stamp using the date of the "
                         "meeting the content is about (the most recent one "
                         f"when several; use {_stamp} only when no meeting "
                         "date is evident), like "
                         "acme_onboarding_roadmap_071026.xlsx. Never use "
                         "generic names like output.xlsx, document.docx, or "
                         "file.pdf."),
            }]
            body.setdefault("tools", []).append(
                {"type": "code_execution_20260521", "name": "code_execution"}
            )
            # Headroom for the whole build, not just the reply. This lane
            # streams (chat routes through route_stream_with_fallback, and
            # send_request_stream sets stream=True), so the ~16K ceiling that
            # keeps NON-streaming requests under the SDK's HTTP timeout does
            # not apply; the streaming guidance is ~64K.
            #
            # 16000 was too small the moment a thinking model ran here.
            # Measured on one meeting-chat workbook, same ask each time:
            #   Opus 4.7  9,255 tok  (omitting `thinking` = no thinking)
            #   Sonnet 5 15,395 tok  (thinks by default; 605 to spare)
            #   Opus 5   16,238 tok  stop_reason=max_tokens, cut off mid
            #                        tool call, no file emitted at all
            # A ceiling is not a target: the model stops when it is done, so
            # the lift costs nothing on runs that already fit.
            body["max_tokens"] = max(body.get("max_tokens") or 0, 64000)
            content = body["messages"][0]["content"]
            for part in reversed(content):
                if part.get("type") == "text":
                    part["cache_control"] = {"type": "ephemeral"}
                    break
            extra = "code-execution-2025-08-25,skills-2025-10-02"
            headers["anthropic-beta"] = (
                headers["anthropic-beta"] + "," + extra
                if headers.get("anthropic-beta") else extra
            )

        return body, headers

    async def send_request_stream(self, request: ChatRequest) -> AsyncIterator[dict]:
        """Stream an Anthropic Messages API request, yielding event dicts.

        Yields:
          for each text delta:
            {"type": "text", "text": "chunk", "done": False}
          at the end:
            {"type": "text", "text": "", "done": True, "response": ChatResponse,
             "ttft_ms": int | None}
        """
        body, headers = self._build_body(request)
        body["stream"] = True

        raw_request = self._redact_base64(self._pretty_json(body))

        # Accumulate response data
        full_text = ""
        input_tokens = 0
        output_tokens = 0
        response_id = ""
        model_version = ""
        stop_reason = ""
        cache_creation = 0
        cache_read = 0
        web_search_count = 0
        # Not accumulated as text on purpose: we only need to be able to SAY
        # the assembled content is text-only, so the reconstructed body below
        # cannot be mistaken for the whole of what the model produced.
        thinking_chars = 0

        # Time to first token. `sent_at` is stamped right before the SSE
        # POST goes out (the generator below opens the connection on its
        # first iteration, so nothing has left the process before this
        # line). `first_token_at` is stamped on the first event that
        # carries CONTENT: a `content_block_delta` whose delta is a
        # `text_delta`, or an `input_json_delta` when the model answers
        # with a tool call. Not `message_start`: that arrives before any
        # generation, carries only the id and the input token count, and
        # stamping there would report a TTFT the user never experienced.
        # Not `ping`, for the same reason. Not `thinking_delta` either:
        # thinking is real generation but nothing reaches the screen
        # until the first text or tool-input byte, and the number Scott
        # wants is the wait a person sees. Stays None when no content
        # ever arrives, because 0 would say "instant" and the total
        # would say "it was all wait", and both are fictions.
        sent_at = time.monotonic()
        first_token_at: float | None = None
        # A search splits the answer into a text block before the
        # server_tool_use and one after its result, and the second one starts
        # with no whitespace, so appending deltas as they come glued them
        # ("I'll check the latest forecasts.Disk drives", SS 2026-12-14).
        # Only a boundary ACROSS a tool gets a break: citations also split
        # text into blocks, mid-sentence, and those must join as they are.
        after_tool = False

        upstream = self._post_stream(self.base_url, body, headers)
        try:
            async for line in upstream:
                # Anthropic SSE: "event: <type>" followed by "data: <json>"
                if line.startswith("data: "):
                    try:
                        event = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue

                    event_type = event.get("type")

                    if event_type == "message_start":
                        msg = event.get("message", {})
                        response_id = msg.get("id", "")
                        model_version = msg.get("model", "")
                        usage = msg.get("usage", {})
                        input_tokens = usage.get("input_tokens", 0)
                        cache_creation = usage.get("cache_creation_input_tokens", 0)
                        cache_read = usage.get("cache_read_input_tokens", 0)

                    elif event_type == "content_block_start":
                        # Anthropic emits one content_block_start per
                        # server_tool_use invocation. Mirror parse_response's
                        # counter so streaming responses populate
                        # web_search_requests; without this, the chat router's
                        # post-stream gate reads 0, no audit row is written,
                        # and the per-user cap counter never advances.
                        cb = event.get("content_block", {})
                        if (
                            cb.get("type") == "server_tool_use"
                            and cb.get("name") == "web_search"
                        ):
                            web_search_count += 1
                        cb_type = cb.get("type") or ""
                        if cb_type != "text" and ("tool_use" in cb_type or "tool_result" in cb_type):
                            after_tool = True
                        elif cb_type == "text" and after_tool:
                            after_tool = False
                            if full_text and not full_text[-1].isspace():
                                full_text += "\n\n"
                                yield {"type": "text", "text": "\n\n", "done": False}

                    elif event_type == "content_block_delta":
                        delta = event.get("delta", {})
                        delta_type = delta.get("type")
                        if (
                            first_token_at is None
                            and delta_type in ("text_delta", "input_json_delta")
                        ):
                            first_token_at = time.monotonic()
                        if delta_type == "text_delta":
                            chunk = delta.get("text", "")
                            full_text += chunk
                            yield {"type": "text", "text": chunk, "done": False}
                        elif delta_type == "thinking_delta":
                            thinking_chars += len(delta.get("thinking", ""))

                    elif event_type == "message_delta":
                        delta = event.get("delta", {})
                        stop_reason = delta.get("stop_reason", "")
                        usage = event.get("usage", {})
                        output_tokens = usage.get("output_tokens", output_tokens)

                    elif event_type == "error":
                        # The stream opened with a 200 and THEN failed. This
                        # is how Anthropic reports an overload mid-request:
                        # `overloaded_error`, the streamed twin of a 529.
                        # It used to fall through every branch above, so the
                        # stream ended with no text, a done event, and a
                        # success row: the user got an empty answer and the
                        # OpenRouter fallback never fired, because from the
                        # wrapper's side the first event was a healthy one.
                        raise _stream_error(event.get("error"))

        except HTTPException:
            raise
        except httpx.HTTPStatusError as e:
            # A non-200 at open. _post_stream has already read the body, and
            # the reason Anthropic gave is in it. The non-streaming path
            # reports that reason; this one used to say only "Provider
            # returned 400", which is the difference between "prompt is too
            # long" and a shrug.
            raise _status_error(e.response)
        except Exception as e:
            raise HTTPException(
                status_code=502,
                detail={"code": "provider_error", "message": f"anthropic stream: {e}"},
            )
        finally:
            # Raising out of the loop above leaves `upstream` suspended
            # inside `client.stream(...)`, holding the connection until the
            # garbage collector finalizes it. Close it now.
            await upstream.aclose()

        # Build final ChatResponse for logging/cost calculation
        usage_dict = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": cache_creation,
            "cache_read_input_tokens": cache_read,
            "response_id": response_id,
            "model_version": model_version,
            "finish_reason": stop_reason,
        }
        if web_search_count:
            usage_dict["web_search_requests"] = web_search_count

        # A streamed call used to record NOTHING: `raw_response_json=None`.
        # Measured 2026-08-20, that left 210 of 1668 calls over 60 days with
        # no stored stop_reason, concentrated in the busiest chat lanes
        # (SS `query` 96%, `meeting_chat` 83%). stop_reason is the field
        # every truncation question turns on, so a sweep counting
        # `stop_reason == "max_tokens"` could not tell "did not truncate"
        # from "we did not look" on any of them. It reported the former.
        #
        # The stream already carries the same facts the non-streaming path
        # records; they were simply thrown away at the end. So assemble them.
        #
        # Shaped like the non-streaming body so every existing reader works
        # unchanged, and MARKED so nobody mistakes it for the provider's
        # verbatim bytes. `content` is the assembled TEXT only: thinking
        # deltas are counted, never accumulated, which is why output_tokens
        # can legitimately exceed what the text accounts for. The marker
        # says so rather than leaving that gap to be rediscovered as a
        # discrepancy later.
        reconstructed = {
            "id": response_id,
            "type": "message",
            "role": "assistant",
            "model": model_version or request.model,
            "content": [{"type": "text", "text": full_text}],
            "stop_reason": stop_reason or None,
            "stop_sequence": None,
            "usage": usage_dict,
            "_gp_reconstructed_from_stream": True,
            "_gp_thinking_chars_omitted": thinking_chars,
        }

        final_response = ChatResponse(
            text=full_text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model=request.model,
            provider=request.provider,
            usage=usage_dict,
            raw_request_json=raw_request,
            raw_response_json=self._redact_base64(self._pretty_json(reconstructed)),
        )

        # Carried on the done event, NOT on ChatResponse: the non-streaming
        # JSON path serves `response.model_dump()` to the client, so a
        # field on the model would put a permanent `ttft_ms: null` on
        # every non-streaming wire body. The done event is consumed by
        # the chat router alone.
        ttft_ms = (
            int((first_token_at - sent_at) * 1000)
            if first_token_at is not None else None
        )

        yield {
            "type": "text", "text": "", "done": True,
            "response": final_response, "ttft_ms": ttft_ms,
        }


# Anthropic's error types and the HTTP status each stands for on the
# non-streaming API, so a streamed failure carries the same
# `details.status_code` a non-streamed one does.
_STREAM_ERROR_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "overloaded_error": 529,
}


def _stream_error(error: object) -> HTTPException:
    """The HTTPException for an `error` event inside a 200 stream.

    502 like every other provider failure, so route_stream_with_fallback
    treats it as one: before the first text it falls back to OpenRouter,
    after it the router surfaces it as a stream error."""
    err = error if isinstance(error, dict) else {}
    etype = str(err.get("type") or "error")
    emsg = str(err.get("message") or "stream error")
    return HTTPException(
        status_code=502,
        detail={
            "code": "provider_error",
            "message": f"anthropic stream: {etype}: {emsg}",
            "details": {"status_code": _STREAM_ERROR_STATUS.get(etype),
                        "error_type": etype},
        },
    )


def _status_error(response: httpx.Response) -> HTTPException:
    """The HTTPException for a stream refused at open, carrying the reason
    from the body exactly as send_request does for the non-streaming call."""
    status = response.status_code
    msg = f"HTTP {status}"
    try:
        data = response.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            msg = str(err.get("message") or err)
        elif err:
            msg = str(err)
    except Exception:  # noqa: BLE001 (a body that is not JSON keeps the status)
        pass
    return HTTPException(
        status_code=502,
        detail={
            "code": "provider_error",
            "message": f"anthropic stream: {msg}",
            "details": {"status_code": status},
        },
    )


# Lanes whose system prompt is cached for ONE HOUR instead of five minutes.
#
# Measured on prod 2026-09-20 (first live stream test, journal 22:33Z): the
# N-400 interviewer's first turn waited 9.7s for Anthropic to OPEN the stream
# where every later turn opened in about 1.3s. The system prompt is 73,390
# chars, about 24k tokens, with no variables in it, and the default cache
# lives five minutes, so the first turn after any gap longer than that
# reprocesses all of it. That is the "one slow turn per session" this lane
# has shown every day, and it is the first thing a new applicant meets. It
# had been written off as Anthropic queue tail; one per session is what a
# five minute cache predicts.
#
# The cache is keyed on the prefix and shared by every user of our key, so
# with an hour of life and any traffic at all almost nobody meets a cold
# turn. A one hour write bills 2x base input against 1.25x, reads are
# unchanged, and every read renews the hour for free. An interview is dozens
# of reads on one write, so the dearer write is noise.
#
# Code pinned on purpose rather than a served dial: it changes what we pay
# per write, and a lane belongs here only when its system prompt is large,
# byte stable, and met cold by a person who is waiting.
from app.services.interviewer_lanes import INTERVIEWER_CALL_TYPES as _ONE_HOUR_CACHE_CALL_TYPES


def _system_cache_control(request: ChatRequest) -> dict:
    call_type = request.get_meta("call_type") if request.metadata else None
    if call_type in _ONE_HOUR_CACHE_CALL_TYPES:
        return {"type": "ephemeral", "ttl": "1h"}
    return {"type": "ephemeral"}


def _user_text_parts(request: ChatRequest, recall_part: dict | None) -> list[dict]:
    """The user text, split after its stable head when the template marked one.

    Anthropic allows four cache breakpoints. Documents, reference text,
    recall and generation each spend one, so the head is cached only on a
    request carrying none of them (the interviewer lanes), where the system
    prompt is the only other breakpoint.
    """
    text = request.user_content
    n = request.user_cache_prefix_chars
    if (not n or n >= len(text) or request.documents or request.reference_text
            or recall_part or request.generation):
        return [{"type": "text", "text": text}]
    return [
        {"type": "text", "text": text[:n], "cache_control": _system_cache_control(request)},
        {"type": "text", "text": text[n:]},
    ]


_RECALL_LABEL = "[CONTEXT FROM PREVIOUS MEETINGS]\n"


def _layout_for_references(request: ChatRequest) -> tuple[list[dict], dict | None]:
    """Where the CQ recall goes when documents or reference text ride along.

    Anthropic's cache matches a PREFIX in the order system, then messages.
    The recall changes from turn to turn and lives inside the system prompt,
    so on a request that also carries documents every recall change threw
    away the cache entry for the documents behind it, though the documents
    had not changed. Measured on Scott's own Help Me Respond taps
    (2026-10-01, a project with two reference PDFs, about 82k tokens): 10 of
    23 taps rewrote the documents at about $0.21 each instead of reading
    them at about $0.02, and the one with a timing showed 4.3 s to the first
    word against 1.5 s for a tap with no documents. Each rewrite still read
    exactly the system prefix before the recall, which is where it broke.

    So when references ride, the recall is cut out of the system prompt
    (leaving one byte-stable block that caches) and handed back as a user
    text part to place AFTER the cached references. RECALL_USE_GUARD stays
    in the system prompt: it is static, and the context it describes is
    still below it. Every other request keeps _build_system_blocks exactly.
    """
    if not (request.documents or request.reference_text):
        return _build_system_blocks(request), None
    recall = request.get_meta("cq_recall_block") if request.metadata else None
    idx = request.system_prompt.find(recall) if recall else -1
    if idx < 0:
        return _build_system_blocks(request), None
    head = request.system_prompt[:idx]
    # The hook's no-placeholder path labels the block itself; the label
    # travels with the block rather than dangling at the end of the system.
    if head.endswith(_RECALL_LABEL):
        head = head[:-len(_RECALL_LABEL)]
    system_text = head + request.system_prompt[idx + len(recall):]
    system = [{
        "type": "text",
        "text": system_text,
        "cache_control": _system_cache_control(request),
    }]
    return system, {"type": "text", "text": f"{_RECALL_LABEL}{recall}"}


def _build_system_blocks(request: ChatRequest) -> list[dict]:
    """Build the Anthropic `system` field as one or more cache_control blocks.

    Default: single block carrying the full `system_prompt` with
    `cache_control: ephemeral` — the long-standing layout that already
    delivers cross-turn caching when the prompt is byte-stable.

    CQ recall split: when the Context Quilt feature hook stashed the
    recall text on `metadata.cq_recall_block` and that text appears
    verbatim inside `system_prompt`, the prompt is sliced into three
    blocks at the recall boundary:

        1. prefix  (cache_control)
        2. recall  (cache_control)
        3. suffix  (no cache_control — last block)

    Two breakpoints isolate the base prompt prefix from the recall block
    so the prefix keeps caching cross-turn even when recall content
    differs. Anthropic supports up to 4 cache_control breakpoints; this
    uses 2, leaving headroom for future splits.

    Falls back to the single-block layout when:
      - no recall block was stashed (free/plus tier, recall empty, no CQ)
      - the recall text isn't found in `system_prompt` (defensive — should
        not happen since the hook just inserted it, but a hook refactor
        or a downstream mutation should not break Anthropic calls)
      - the recall block is empty after slicing
    """
    recall = request.get_meta("cq_recall_block") if request.metadata else None
    if recall:
        idx = request.system_prompt.find(recall)
        if idx >= 0:
            prefix = request.system_prompt[:idx]
            suffix = request.system_prompt[idx + len(recall):]
            blocks: list[dict] = []
            if prefix:
                # The recall block below stays on five minutes. Anthropic
                # requires a longer lived entry to come BEFORE a shorter one,
                # and the prefix always precedes recall, so the order holds.
                blocks.append({
                    "type": "text",
                    "text": prefix,
                    "cache_control": _system_cache_control(request),
                })
            # A breakpoint after recall is only worth paying for when
            # something follows it that is worth caching. Recall is per-turn
            # volatile (CQ confirmed 2026-08-03: item 6 promises determinism
            # for a repeated identical request, not invariance across
            # questions), so when it lands LAST the entry it would create
            # covers prefix+recall, changes every turn, and can never be
            # reused. That is a cache write bought for nothing. Leave recall
            # in the uncached tail and let the prefix breakpoint do the work.
            blocks.append(
                {"type": "text", "text": recall}
                if not suffix else
                {"type": "text", "text": recall,
                 "cache_control": {"type": "ephemeral"}}
            )
            if suffix:
                blocks.append({"type": "text", "text": suffix})
            return blocks

    return [{
        "type": "text",
        "text": request.system_prompt,
        "cache_control": _system_cache_control(request),
    }]
