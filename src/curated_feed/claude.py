"""The Anthropic-backed scorer: the one place that talks to a model.

Everything the API needs is decided here — the cache split, the token ceiling,
what counts as a failed response — so that `score.py` stays a protocol, a retry
loop and a failure policy, and the rest of the pipeline never learns that a
provider exists.

Three choices are worth knowing about.

**The policy documents are the system prompt, the candidates are the user turn.**
That is the boundary `policy.py` already draws: the documents are byte-identical
every run and are most of the tokens, so they carry the cache breakpoint and are
read back at a tenth of the price. Interpolating anything volatile above them
would silently cost full price on every run.

**Responses stream.** `max_tokens` is deliberately generous — truncation is a
hard failure rather than a short day — and the SDK refuses a non-streaming
request it estimates will outrun the HTTP timeout.

**No `thinking` parameter is sent.** Models differ in how thinking is
configured and which values they accept; the default is the portable choice, and
`effort` (when the configured model supports it) is the knob that matters.
"""

from __future__ import annotations

from collections.abc import Sequence

import anthropic

from .models import Candidate
from .policy import Prompt
from .score import (
    RETRY_INSTRUCTION,
    ScoreError,
    TokenUsage,
    TruncatedResponseError,
    describe_api_error,
    describe_call_usage,
)

CACHE_CONTROL = {"type": "ephemeral"}
TRUNCATED = "max_tokens"
REFUSED = "refusal"


class AnthropicScorer:
    """Scores a day of candidates with Claude."""

    name = "anthropic"

    def __init__(
        self,
        *,
        model: str,
        max_tokens: int,
        effort: str = "",
        timeout_seconds: float | None = None,
        client: anthropic.Anthropic | None = None,
    ) -> None:
        self.model = model
        self.max_tokens = max_tokens
        self.effort = effort
        self.usage = TokenUsage(max_tokens=max_tokens)
        self._client = client or build_client(timeout_seconds)

    def generate(
        self,
        candidates: Sequence[Candidate],
        prompt: Prompt,
        *,
        feedback: str | None = None,
    ) -> str:
        """One call: the day's prompt in, the raw response text out."""
        request = self._build_request(prompt, feedback=feedback)
        try:
            with self._client.messages.stream(**request) as stream:
                message = stream.get_final_message()
        except anthropic.AuthenticationError as exc:
            raise ScoreError(
                "the Anthropic API rejected the credentials. Set ANTHROPIC_API_KEY, "
                "or run `ant auth login`; see step 7 of docs/SETUP.md."
            ) from exc
        except anthropic.APIError as exc:
            raise ScoreError(
                f"the Anthropic API call failed: {describe_api_error(exc)}"
            ) from exc

        usage = getattr(message, "usage", None)
        _record_usage(self.usage, usage)
        if getattr(message, "stop_reason", None) == TRUNCATED:
            raise TruncatedResponseError(
                _join_text(message),
                stop_reason=TRUNCATED,
                usage=_describe_usage(usage, max_tokens=self.max_tokens),
            )
        _check_refusal(message)
        return _extract_text(message)

    def _build_request(self, prompt: Prompt, *, feedback: str | None) -> dict:
        content = [{"type": "text", "text": prompt.candidates}]
        if feedback is not None:
            content.append(
                {"type": "text", "text": RETRY_INSTRUCTION.format(feedback=feedback)}
            )

        request = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": [
                {
                    "type": "text",
                    "text": prompt.documents,
                    "cache_control": CACHE_CONTROL,
                }
            ],
            "messages": [{"role": "user", "content": content}],
        }
        if self.effort:
            request["output_config"] = {"effort": self.effort}
        return request


def build_client(timeout_seconds: float | None) -> anthropic.Anthropic:
    """A client with credentials resolved by the SDK.

    No key is read here on purpose: the SDK also accepts an `ant auth login`
    profile and workload identity, so an unset `ANTHROPIC_API_KEY` does not mean
    there are no credentials. An actual failure surfaces on the first call.

    Public because it is the seam. A scorer built by hand takes its client
    directly, but the one the pipeline builds cannot: `score.make_scorer` reads
    configuration, and a client is not something configuration should hold. This
    factory is therefore what a test substitutes to run the whole chain against
    a fake, and a default nobody can substitute is the thing `deploy.py` already
    learned to avoid.
    """
    if timeout_seconds is None:
        return anthropic.Anthropic()
    return anthropic.Anthropic(timeout=timeout_seconds)


def _record_usage(total: TokenUsage, usage: object | None) -> None:
    """Fold one response's usage into the total, or count it as unreported."""
    if usage is None:
        total.add_unreported()
        return
    total.add(
        input_tokens=getattr(usage, "input_tokens", 0) or 0,
        output_tokens=getattr(usage, "output_tokens", 0) or 0,
        cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
        cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
        reasoning_tokens=_thinking_tokens(usage),
    )


def _describe_usage(usage: object | None, *, max_tokens: int) -> str:
    """One response's counts for an error message, input including the cache."""
    if usage is None:
        return describe_call_usage(max_tokens=max_tokens)
    input_tokens = sum(
        getattr(usage, name, 0) or 0
        for name in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
    )
    return describe_call_usage(
        max_tokens=max_tokens,
        output_tokens=getattr(usage, "output_tokens", None),
        reasoning_tokens=_thinking_tokens(usage),
        input_tokens=input_tokens,
    )


def _thinking_tokens(usage: object) -> int | None:
    """The thinking share of the output, which only some responses report."""
    details = getattr(usage, "output_tokens_details", None)
    return getattr(details, "thinking_tokens", None)


def _check_refusal(message: object) -> None:
    """Refuse to treat a declined response as a day's judgement."""
    if getattr(message, "stop_reason", None) == REFUSED:
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) or "unspecified"
        raise ScoreError(f"the model declined the request ({category})")


def _extract_text(message: object) -> str:
    """The text blocks, joined, refusing a response that has none."""
    text = _join_text(message)
    if not text:
        raise ScoreError("the response contained no text blocks")
    return text


def _join_text(message: object) -> str:
    """The text blocks, joined. Thinking blocks carry no text and are skipped."""
    return "".join(
        block.text
        for block in getattr(message, "content", [])
        if getattr(block, "type", None) == "text" and block.text
    )
