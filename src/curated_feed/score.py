"""Turning a day of candidates into the model's judgements.

A scorer produces the raw response text and nothing else. Persisting it,
validating it and retrying live here, in one place, so that every backend gets
the same treatment and a new one is a single small class.

Two backends so far, neither needing an API client or a key:

- `StubScorer` invents a response from publication dates alone. It exists to
  prove the stages after it — selection, rendering, publishing — against a real
  feed before a token is spent.
- `FileScorer` reads a response saved from a chat session, which is how the
  evaluation workflow drives the real pipeline.

The failure policy is decided here rather than at six in the morning: save the
raw text before parsing, retry once with the validation error appended, and on a
second failure publish nothing. The previously published feed stays valid and
served, so a failed day costs one missing day.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from .config import Config, ConfigError, load_config
from .models import MAX_CONSEQUENCE, Candidate, Graded, Response
from .policy import Prompt, build_prompt
from .state import (
    StateError,
    artifact_path,
    read_corpus,
    resolve_corpus,
    write_text_artifact,
)

# Models habitually wrap JSON in a Markdown fence, with or without a preamble.
# Non-greedy so a response carrying one fenced block yields that block.
CODE_FENCE = re.compile(r"```[A-Za-z0-9_+-]*\s*\n(?P<body>.*?)\n?\s*```", re.DOTALL)

THINK_CLOSE = "</think>"

NO_SUBSTANCE = "no-substance"
MAX_ATTEMPTS = 2
RESPONSE_STAGE = "response"
TRUNCATED_SUFFIX = ".truncated.txt"


RETRY_INSTRUCTION = (
    "Your previous response did not validate: {feedback}\n"
    "Return the whole response again as valid JSON, corrected."
)


class ScoreError(Exception):
    """Raised when a usable response cannot be obtained."""


class TruncatedResponseError(ScoreError):
    """The response stopped at the output limit.

    It carries the text that did arrive, so that `score_day` can keep it for a
    person to read, and the token counts that say where the budget went.
    """

    def __init__(self, text: str, *, stop_reason: str, usage: str) -> None:
        super().__init__(text)
        self.text = text
        self.stop_reason = stop_reason
        self.usage = usage
        self.saved_at: Path | None = None

    def __str__(self) -> str:
        """The explanation, the counts and, once saved, where the text went."""
        message = (
            "the response stopped at the output limit"
            f' (stop reason "{self.stop_reason}") and is truncated;'
            " raise [score] max_tokens. A truncated response is a hard failure"
            " because half a day's judgements is indistinguishable from"
            f" a quiet day.\n{self.usage}"
        )
        if self.saved_at is not None:
            message += f"\nThe truncated text is saved at {self.saved_at}."
        return message


# --------------------------------------------------------------------------- #
# Shared by the provider backends
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class TokenUsage:
    """What a day of scoring cost, in tokens.

    Accumulated across attempts, so a day that needed a retry reports what the
    retry actually cost rather than what the successful call did. It takes
    plain counts because every provider names the same numbers differently.
    """

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    unreported_calls: int = 0
    # None until a call reports it: many servers never split reasoning out.
    reasoning_tokens: int | None = None
    max_tokens: int | None = None
    peak_output_tokens: int = 0

    def add(
        self,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        reasoning_tokens: int | None = None,
    ) -> None:
        """Fold one response's usage into the running total."""
        self.calls += 1
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cache_read_tokens += cache_read_tokens
        self.cache_write_tokens += cache_write_tokens
        self.peak_output_tokens = max(self.peak_output_tokens, output_tokens)
        if reasoning_tokens is not None:
            self.reasoning_tokens = (self.reasoning_tokens or 0) + reasoning_tokens

    def add_unreported(self) -> None:
        """Count a call whose usage the server did not report.

        Kept apart rather than added as zeroes, so the report cannot pass off
        an unknown cost as a free one.
        """
        self.calls += 1
        self.unreported_calls += 1

    def format(self) -> str:
        """One line for the run report.

        >>> TokenUsage(calls=1, input_tokens=2, output_tokens=3).format()
        '1 call, 2 in (0 cached), 3 out'
        >>> TokenUsage(calls=2, unreported_calls=1).format()
        '2 calls, 0 in (0 cached), 0 out; usage not reported for 1'
        """
        plural = "" if self.calls == 1 else "s"
        line = (
            f"{self.calls} call{plural}, "
            f"{self.input_tokens} in ({self.cache_read_tokens} cached), "
            f"{self.output_tokens} out"
        )
        if self.reasoning_tokens is not None:
            line += f" (reasoning {self.reasoning_tokens})"
        if self.max_tokens and self.calls > self.unreported_calls:
            line += f"; largest reply {self.peak_output_tokens} of {self.max_tokens}"
        if self.unreported_calls:
            line += f"; usage not reported for {self.unreported_calls}"
        return line


def describe_call_usage(
    *,
    max_tokens: int,
    output_tokens: int | None = None,
    reasoning_tokens: int | None = None,
    input_tokens: int | None = None,
) -> str:
    """One call's token counts, leaving out whatever the provider did not give.

    >>> describe_call_usage(
    ...     max_tokens=100, output_tokens=100, reasoning_tokens=80, input_tokens=7
    ... )
    'output 100 of 100 tokens (reasoning 80), input 7'
    >>> describe_call_usage(max_tokens=100, output_tokens=100)
    'output 100 of 100 tokens'
    >>> describe_call_usage(max_tokens=100)
    'usage not reported'
    """
    parts = []
    if output_tokens is not None:
        output = f"output {output_tokens} of {max_tokens} tokens"
        if reasoning_tokens is not None:
            output += f" (reasoning {reasoning_tokens})"
        parts.append(output)
    if input_tokens is not None:
        parts.append(f"input {input_tokens}")
    return ", ".join(parts) or "usage not reported"


def describe_api_error(exc: Exception) -> str:
    r"""What an API error says, plus what it was raised from.

    The provider SDKs turn every exception raised while sending into a
    connection error whose whole message is "Connection error." — so a key with
    a trailing newline, which is illegal in a header and fails before any socket
    is opened, is reported identically to an unreachable host. The distinction
    lives on `__cause__`, and only there.

    >>> describe_api_error(ValueError("Connection error."))
    'Connection error.'
    >>> wrapped = ValueError("Connection error.")
    >>> wrapped.__cause__ = OSError("nodename nor servname provided")
    >>> describe_api_error(wrapped)
    'Connection error. (OSError: nodename nor servname provided)'
    """
    cause = exc.__cause__
    if cause is None or str(cause) in str(exc):
        return str(exc)
    return f"{exc} ({type(cause).__name__}: {cause})"


class Scorer(Protocol):
    """Anything that can produce a response for a day of candidates.

    `feedback` carries the validation error from a previous attempt, and is
    `None` on the first. A backend that cannot act on it should say so rather
    than silently repeating itself.
    """

    name: str

    def generate(
        self,
        candidates: Sequence[Candidate],
        prompt: Prompt,
        *,
        feedback: str | None = None,
    ) -> str: ...


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #


class StubScorer:
    """Grades the most recently published candidates, calling nothing.

    Judgement is not the point: publishing something Feedly can ingest is. The
    graded items therefore clear the floor on consequence alone, and are marked
    durable so the staleness adjustment cannot pull them back under it.
    """

    name = "stub"

    def __init__(self, *, items: int) -> None:
        self.items = items

    def generate(
        self,
        candidates: Sequence[Candidate],
        prompt: Prompt,
        *,
        feedback: str | None = None,
    ) -> str:
        ranked = sorted(
            range(len(candidates)), key=lambda index: _recency(candidates[index])
        )
        chosen = sorted(index + 1 for index in ranked[: self.items])
        rest = sorted(set(range(1, len(candidates) + 1)) - set(chosen))

        response = Response(
            dropped={NO_SUBSTANCE: rest} if rest else {},
            graded=[
                Graded(index=index, consequence=MAX_CONSEQUENCE, durable=True)
                for index in chosen
            ],
        )
        return response.model_dump_json(indent=2)


def _recency(candidate: Candidate) -> tuple[bool, float]:
    """Newest first, undated last."""
    if candidate.published_at is None:
        return (True, 0.0)
    return (False, -candidate.published_at.timestamp())


class FileScorer:
    """Reads a response saved from a chat session.

    This is what connects the manual evaluation loop to the pipeline: export a
    day, paste it into a chat, save the JSON, and the real selection, rendering
    and publishing run against it.
    """

    name = "file"

    def __init__(self, path: Path) -> None:
        self.path = path

    def generate(
        self,
        candidates: Sequence[Candidate],
        prompt: Prompt,
        *,
        feedback: str | None = None,
    ) -> str:
        if feedback is not None:
            raise ScoreError(
                f"{self.path} did not validate: {feedback}\n"
                "Re-reading the file cannot change the answer; edit it and run again."
            )
        try:
            return self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ScoreError(
                f"could not read saved response {self.path}: {exc}"
            ) from exc


# --------------------------------------------------------------------------- #
# Running one
# --------------------------------------------------------------------------- #


def score_day(
    scorer: Scorer,
    candidates: Sequence[Candidate],
    prompt: Prompt,
    *,
    raw_path: Path,
) -> Response:
    """Obtain a validated response for one day.

    The raw text of each attempt is written to `raw_path` before it is parsed, so
    a response that fails validation can still be read afterwards — fence and
    all, since what is saved is what arrived. The last attempt is the one left
    on disk.

    A truncated response is not retried, since the retry would hit the same
    limit. Its text goes to a name of its own beside `raw_path`, which replay
    never reads, and a later success on the same day removes it.
    """
    truncated_path = raw_path.with_suffix(TRUNCATED_SUFFIX)
    feedback: str | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            raw = scorer.generate(candidates, prompt, feedback=feedback)
        except TruncatedResponseError as exc:
            exc.saved_at = write_text_artifact(truncated_path, exc.text)
            raise
        write_text_artifact(raw_path, raw)
        try:
            response = parse_response(raw)
        except ValidationError as exc:
            feedback = _describe(exc)
            if attempt == MAX_ATTEMPTS:
                raise ScoreError(
                    f"the {scorer.name} scorer returned an invalid response twice; "
                    f"the last is saved at {raw_path}. Final error: {feedback}"
                ) from exc
            continue
        truncated_path.unlink(missing_ok=True)
        return response
    raise AssertionError("unreachable: the loop either returns or raises")


def parse_response(raw: str) -> Response:
    """Validate raw response text, tolerating reasoning and a Markdown fence."""
    return Response.model_validate_json(unfence(strip_reasoning(raw)))


def read_response(path: Path) -> Response:
    """Read a saved response artifact.

    The artifact is the raw text the model returned, fence and all, because it
    is the audit trail for a day that went wrong. Everything that reads it back
    therefore has to be as tolerant as the parse that first accepted it — which
    is why this exists rather than a bare `read_artifact(path, Response)`.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StateError(f"could not read {path}: {exc}") from exc
    try:
        return parse_response(text)
    except ValidationError as exc:
        raise StateError(f"{path}: does not match Response: {_describe(exc)}") from exc


def unfence(text: str) -> str:
    r"""The JSON inside a Markdown code fence, or the text unchanged.

    Asking for bare JSON does not reliably get it: wrapping it in a fence is a
    deeply trained habit, and a response saved from a chat session almost always
    arrives fenced. Spending the day's one retry on punctuation would be absurd,
    so the fence is simply removed here.

    >>> unfence('```json\n{"graded": []}\n```')
    '{"graded": []}'
    >>> unfence('{"graded": []}')
    '{"graded": []}'
    """
    match = CODE_FENCE.search(text)
    return match.group("body") if match else text


def strip_reasoning(text: str) -> str:
    r"""The text after the model's `<think>` block, or the text unchanged.

    Open-weight reasoning models served behind an OpenAI-compatible API often
    return their reasoning inline rather than in a field of its own. Everything
    up to the last closing tag goes, which also covers chat templates that open
    the block in the prompt and leave only `</think>` in the response. It runs
    before `unfence`, so a fenced draft inside the reasoning is never mistaken
    for the answer.

    >>> strip_reasoning('<think>Index 3.</think>\n{"graded": []}')
    '{"graded": []}'
    >>> strip_reasoning('{"graded": []}')
    '{"graded": []}'
    """
    _, closed, answer = text.rpartition(THINK_CLOSE)
    return answer.strip() if closed else text


def _describe(exc: ValidationError) -> str:
    """Validation errors as a short list, for the model to correct."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
        for error in exc.errors()[:5]
    )


def make_scorer(config: Config, *, response_path: Path | None) -> Scorer:
    """The scorer named in configuration.

    The provider SDK is imported only when it is the one selected, so the
    offline backends — and every other command — stay free of it.
    """
    provider = config.score.provider
    if provider == "stub":
        return StubScorer(items=config.score.stub_items)
    if provider == "file":
        if response_path is None:
            raise ScoreError(
                "the file scorer needs a saved response: pass --response PATH"
            )
        return FileScorer(response_path)
    if provider == "anthropic":
        # Deferred: importing the provider SDK costs every other command a
        # noticeable startup penalty for a module they never touch.
        from .claude import AnthropicScorer  # noqa: PLC0415

        settings = config.score.anthropic
        if not settings.model:
            raise ScoreError(
                "the anthropic scorer needs [score.anthropic] model to be set"
            )
        return AnthropicScorer(
            model=settings.model,
            max_tokens=config.score.max_tokens,
            effort=settings.effort,
            timeout_seconds=config.score.timeout_seconds,
        )
    if provider == "openai":
        from .openai_compat import OpenAICompatibleScorer  # noqa: PLC0415

        settings = config.score.openai
        if not settings.model:
            raise ScoreError("the openai scorer needs [score.openai] model to be set")
        return OpenAICompatibleScorer(
            model=settings.model,
            max_tokens=config.score.max_tokens,
            effort=settings.effort,
            base_url=settings.base_url,
            timeout_seconds=config.score.timeout_seconds,
        )
    raise ScoreError(
        f"unknown scorer provider: {provider!r} "
        "(known: stub, file, anthropic, openai)"
    )


# --------------------------------------------------------------------------- #
# Command
# --------------------------------------------------------------------------- #


def format_summary(
    response: Response, *, candidates: int, path: Path, scorer: Scorer
) -> str:
    """Human-readable run report."""
    lines = [
        "",
        f"Candidates      : {candidates}",
        f"Graded          : {len(response.graded)}",
        f"Dropped         : {sum(len(v) for v in response.dropped.values())}",
    ]
    for reason, indices in sorted(response.dropped.items()):
        lines.append(f"  {reason}: {len(indices)}")

    usage = getattr(scorer, "usage", None)
    if usage is not None:
        lines.append(f"Tokens          : {usage.format()}")
    lines.append(f"Response        : {path}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="curate-score",
        description="Ask a scorer to judge one day of candidates.",
    )
    parser.add_argument("--config", type=Path, help="path to config.toml")
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="collection day to score (default: the most recent one)",
    )
    parser.add_argument(
        "--provider",
        help=(
            "scorer to use (stub, file, anthropic or openai), overriding the config;"
            " empty means no override"
        ),
    )
    parser.add_argument(
        "--response",
        type=Path,
        metavar="PATH",
        help="saved response to read, for the file scorer",
    )
    parser.add_argument(
        "--corpus-dir", type=Path, help="directory holding corpus files"
    )
    parser.add_argument(
        "--scoring-prompt",
        type=Path,
        metavar="PATH",
        help="scoring prompt to use instead of the one shipped with the package",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        config = load_config(args.config).with_overrides(
            paths={"corpus_dir": args.corpus_dir},
            # Empty is "not given", as in curate-run, so CI can defer to the config.
            score={"provider": args.provider or None},
        )
        corpus_file, day = resolve_corpus(config.paths.corpus_dir, args.date)
        candidates = read_corpus(corpus_file)
        scorer = make_scorer(config, response_path=args.response)
    except (ConfigError, StateError, ScoreError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    prompt = build_prompt(
        candidates,
        policy_path=config.paths.policy,
        prompt_path=args.scoring_prompt,
    )
    raw_path = artifact_path(config.paths.state_dir, RESPONSE_STAGE, day)

    print(f"Scoring {len(candidates)} candidate(s) with the {scorer.name} scorer")
    try:
        response = score_day(scorer, candidates, prompt, raw_path=raw_path)
    except (ScoreError, StateError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(
        format_summary(
            response, candidates=len(candidates), path=raw_path, scorer=scorer
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
