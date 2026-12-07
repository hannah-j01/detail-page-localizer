"""Claude API 오류를 사용자용 한국어 안내로 바꾸는지 확인한다(실제 호출 없음)."""
import anthropic
import httpx2 as httpx   # anthropic 1.x 는 httpx2 위에서 돈다
import pytest

from core import llm
from core.schemas import Prefill


def _bad_request(message: str) -> anthropic.BadRequestError:
    response = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    return anthropic.BadRequestError(message, response=response, body={"error": {"message": message}})


class _FailingClient:
    def __init__(self, error):
        self.error = error
        self.beta = self
        self.messages = self

    def stream(self, **kwargs):
        raise self.error


@pytest.mark.parametrize("message, expected", [
    ("Your credit balance is too low to access the Anthropic API.", "크레딧 잔액이 부족"),
    ("messages: field required", "요청 형식 오류"),
])
def test_bad_request_message(monkeypatch, message, expected):
    monkeypatch.setattr(llm.anthropic, "Anthropic", lambda: _FailingClient(_bad_request(message)))
    with pytest.raises(llm.LLMError, match=expected):
        llm.call_structured("system", "content", Prefill)
