"""Query Parser Provider — abstract interface and mock implementation.

This module defines the provider abstraction layer for LLM-based query
parsing.  The abstract base class ``QueryParserProvider`` declares the
contract that all providers must satisfy; ``MockQueryParserProvider``
provides a deterministic stub for testing.
"""
from __future__ import annotations

import abc
import collections
import json
from typing import Any

import httpx

from app.retrieval.query_parser import QueryParserError


class QueryParserProvider(abc.ABC):
    """Abstract interface for LLM query-parser providers.

    Subclasses must implement :meth:`probe` and :meth:`parse`.
    """

    @abc.abstractmethod
    def probe(self) -> bool:
        """Return *True* if the provider is healthy and reachable."""

    @abc.abstractmethod
    def parse(self, prompt: str, query: str, *, timeout: float) -> dict[str, Any]:
        """Send *prompt* and *query* to the parser and return the raw result.

        Parameters
        ----------
        prompt:
            The system-prompt / instruction for the LLM.
        query:
            The user's natural-language query to parse.
        timeout:
            Maximum wall-clock seconds to wait for a response.

        Returns
        -------
            Raw JSON ``dict`` whose schema is validated by the caller.

        Raises
        ------
        QueryParserError
            If the provider raises, times out, or returns unparseable output.
        """


class MockQueryParserProvider(QueryParserProvider):
    """Mock provider that returns a preset sequence of responses.

    Each call to :meth:`parse` pops the next item from the response queue.
    If the item is a ``dict`` it is returned directly; if it is an
    ``Exception`` it is raised.
    """

    def __init__(self, responses: list[dict | Exception] | None = None) -> None:
        self._responses: collections.deque[dict | Exception] = collections.deque(
            responses or []
        )

    def probe(self) -> bool:
        """Always *True* — mock is always healthy."""
        return True

    def parse(self, prompt: str, query: str, *, timeout: float) -> dict[str, Any]:
        """Return the next queued response (or raise the next queued exception).

        Raises
        ------
        IndexError
            When the response queue is empty.
        """
        if not self._responses:
            raise IndexError("MockQueryParserProvider response queue is empty")

        response = self._responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response


class OpenAICompatibleQueryParserProvider(QueryParserProvider):
    """OpenAI-compatible chat API provider for query parsing.

    Sends requests to any OpenAI-compatible chat endpoint (e.g., OpenAI,
    Anthropic via API proxy, local LLM servers like vLLM, Ollama, etc.)
    using the ``/v1/chat/completions`` schema.

    Parameters
    ----------
    base_url:
        Base URL of the API (e.g. ``https://api.openai.com``).
    api_key:
        API key for authentication (sent as ``Bearer`` token).
    model:
        Model identifier (e.g. ``gpt-4o-mini``).
    temperature:
        Sampling temperature (default ``0.0``).
    timeout:
        Default timeout in seconds for client-level operations
        (default ``5.0``).  Individual :meth:`parse` calls accept
        a per-call *timeout* override.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = 0.0,
        timeout: float = 5.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._temperature = temperature
        self._timeout = timeout
        self._client = httpx.Client(timeout=httpx.Timeout(timeout))

    def probe(self) -> bool:
        """Send a minimal request to verify the provider is reachable.

        Uses a 1-second timeout and catches all exceptions so this method
        never raises.
        """
        try:
            self._client.post(
                f"{self._base_url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={
                    "model": self._model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "temperature": self._temperature,
                    "max_tokens": 10,
                },
                timeout=httpx.Timeout(self._timeout),
            )
            return True
        except Exception:
            return False

    def parse(self, prompt: str, query: str, *, timeout: float) -> dict[str, Any]:
        """Send *prompt* and *query* to the OpenAI-compatible API and return
        the parsed JSON result.

        Raises
        ------
        QueryParserError
            If the provider returns a 4xx/5xx status, times out, or returns
            unparseable output.
        """
        try:
            response = self._client.post(
                f"{self._base_url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={
                    "model": self._model,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": query},
                    ],
                    "temperature": self._temperature,
                    "response_format": {"type": "json_object"},
                },
                timeout=httpx.Timeout(timeout),
            )
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            return json.loads(content)
        except httpx.HTTPStatusError as e:
            raise QueryParserError(f"provider http {e.response.status_code}")
        except httpx.TimeoutException:
            raise QueryParserError("timeout")
        except httpx.RequestError:
            raise QueryParserError("provider request error")
        except (json.JSONDecodeError, KeyError, TypeError):
            raise QueryParserError("json decode failed")
