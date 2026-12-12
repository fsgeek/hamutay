"""Anthropic workspace-limit classification using offline SDK errors."""

from types import SimpleNamespace

import anthropic
import httpx
import pytest

from hamutay.anthropic_direct import (
    AnthropicDirectBackend,
    WorkspaceLimitReached,
    workspace_limit_from,
)


@pytest.fixture
def post_chat():
    def post(error):
        def stream(**request):
            raise error

        client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
        backend = AnthropicDirectBackend(client=client)
        return backend._post_chat({
            "model": "claude-haiku-4-5",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        })

    return post


def _status_error(status, message, body=None):
    request = httpx.Request("POST", "https://offline.invalid/v1/messages")
    response = httpx.Response(status, request=request)
    return anthropic.APIStatusError(message, response=response, body=body)


@pytest.mark.parametrize("status", [400, 402, 403])
@pytest.mark.parametrize("message", [
    "Organization UsAgE LiMiT reached.",
    "This workspace exceeded its SPEND LIMIT.",
    "Your Credit Balance is too low.",
])
@pytest.mark.parametrize("message_source", ["exception", "body"])
def test_workspace_limit_requires_supported_status_and_phrase(
    post_chat, status, message, message_source,
):
    error_type = "billing_error"
    if message_source == "body":
        error = _status_error(status, "Request rejected", {
            "error": {"type": error_type, "message": message},
        })
    else:
        error = _status_error(status, message, {"error": {"type": error_type}})

    classified = workspace_limit_from(error)
    assert isinstance(classified, WorkspaceLimitReached)
    assert (classified.status_code, classified.error_type, classified.message) == (
        status, error_type, message,
    )
    with pytest.raises(WorkspaceLimitReached) as caught:
        post_chat(error)
    assert (caught.value.status_code, caught.value.error_type, caught.value.message) == (
        status, error_type, message,
    )


@pytest.mark.parametrize(("status", "message"), [
    (400, "prompt is too long"),
    (429, "Usage limit reached"),
    (500, "Credit balance too low"),
    (403, "This key cannot access that resource"),
])
def test_other_status_errors_keep_normal_runtime_error(post_chat, status, message):
    error = _status_error(status, message, {
        "error": {"type": "api_error", "message": message},
    })

    assert workspace_limit_from(error) is None
    with pytest.raises(RuntimeError, match=f"anthropic-direct error {status}:") as caught:
        post_chat(error)
    assert not isinstance(caught.value, WorkspaceLimitReached)
    assert message in str(caught.value)
