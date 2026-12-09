"""Talking to the assistant's model: the chat protocol the OpenAI API made common, which OpenAI, Google, Mistral
and the usual local model servers all speak (POST <base>/chat/completions, GET <base>/models).

Errors come out as AssistantProviderError with a sentence for the administrator or the user; the key is never part
of one.
"""
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 90.0
MODELS_TIMEOUT_SECONDS = 20.0


class AssistantProviderError(Exception):
    def __init__(self, message: str, statusCode: Optional[int] = None):
        super().__init__(message)
        self.statusCode = statusCode


def _providerMessage(body: str, key: str) -> str:
    """The provider's own words about the error, short, with the key blotted out if it is there."""
    message = ""
    try:
        data = json.loads(body)
        if isinstance(data, list) and data:
            data = data[0]
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            message = str(error.get("message") or "")
        elif isinstance(error, str):
            message = error
    except (ValueError, AttributeError):
        message = body
    message = " ".join(message.split())[:300]
    if key:
        message = message.replace(key, "***")
        # Some providers quote only the end of the key
        if len(key) > 8:
            message = message.replace(key[-8:], "***")
    return message


def _freeTierLimit(lowered: str) -> Optional[str]:
    """Which limit of a free plan was reached ("day", "minute", or "free" when it does not say), as Google names
    them in its error (e.g. GenerateRequestsPerDayPerProjectPerModel-FreeTier); None for any other account."""
    if "free_tier" not in lowered and "freetier" not in lowered and "free tier" not in lowered:
        return None
    if "perday" in lowered or "per day" in lowered:
        return "day"
    if "perminute" in lowered or "per minute" in lowered:
        return "minute"
    return "free"


def _explain(statusCode: int, body: str, key: str = "") -> str:
    said = _providerMessage(body, key)
    suffix = " (the provider says: %s)" % said if said else ""
    if statusCode in (401, 403):
        return "The provider did not accept the key" + suffix
    if statusCode == 404:
        return "The provider does not know that model or address" + suffix
    if statusCode == 429:
        lowered = body.lower()
        freeLimit = _freeTierLimit(lowered)
        if freeLimit == "day":
            return ("The key's free plan reached its limit of questions for today for this model: it answers again "
                    "tomorrow; for more, turn billing on for the key's project or choose another model in "
                    "Settings" + suffix)
        if freeLimit == "minute":
            return ("The key's free plan allows only a few questions a minute, and each answer may take several: "
                    "try again in a minute" + suffix)
        if freeLimit == "free":
            return ("The key's free plan reached one of its limits: try again later; for more, turn billing on for "
                    "the key's project" + suffix)
        if "quota" in lowered or "billing" in lowered or "credit" in lowered:
            return ("The provider account has no credit left for its API (a chat subscription does not include it): "
                    "add credit in the provider's billing page" + suffix)
        return "The provider says there were too many questions in a short time; try again in a minute" + suffix
    if statusCode >= 500:
        return "The provider is not answering properly right now (error %d); try later%s" % (statusCode, suffix)
    return "The provider refused the question (error %d)%s" % (statusCode, suffix)


# A busy provider (overloaded, or too many questions in a minute) is asked again after these waits, in seconds
RETRY_WAITS = (2.0, 5.0)
RETRY_STATUSES = (500, 502, 503, 504)


_THINKING = re.compile(r"<think>.*?</think>", re.DOTALL)


def cachedTokens(usage: Dict[str, Any]) -> int:
    """The input tokens an OpenAI-compatible provider read from its cache: prompt_tokens_details.cached_tokens
    (OpenAI and the servers that copy it); 0 when it keeps no cache or does not say."""
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    try:
        return int((details or {}).get("cached_tokens") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def withoutReasoning(text: str) -> str:
    """The answer without the reasoning some models write into it: "<think>...</think>answer", or only the closing
    "...</think>answer" when the server took the opening tag away. Shown, it read as part of the answer."""
    text = _THINKING.sub("", text)
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    return text.strip()


def _retryable(statusCode: int, body: str) -> bool:
    if statusCode in RETRY_STATUSES:
        return True
    # Too many questions in a short time passes; an account without credit does not
    lowered = body.lower()
    return statusCode == 429 and not ("quota" in lowered or "billing" in lowered or "credit" in lowered)


class AssistantProvider:
    def __init__(self, baseUrl: str, key: str = "", model: str = "", http=None, sleep=None):
        self.baseUrl = baseUrl.rstrip("/")
        self.key = key
        self.model = model
        self._http = http
        self._sleep = sleep or time.sleep

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        return headers

    def _request(self, method: str, path: str, timeout: float, json: Optional[Dict[str, Any]] = None):
        import httpx

        http = self._http or httpx
        for attempt in range(len(RETRY_WAITS) + 1):
            try:
                response = http.request(method, self.baseUrl + path, headers=self._headers(), json=json,
                                        timeout=timeout)
            except httpx.TimeoutException:
                raise AssistantProviderError("The provider took too long to answer")
            except httpx.HTTPError as error:
                raise AssistantProviderError("Could not reach the provider at %s (%s)" % (self.baseUrl,
                                                                                          type(error).__name__))
            if attempt < len(RETRY_WAITS) and _retryable(response.status_code, response.text):
                logger.info("The assistant's provider is busy (%s); asking again", response.status_code)
                self._sleep(RETRY_WAITS[attempt])
                continue
            break
        if response.status_code >= 400:
            raise AssistantProviderError(_explain(response.status_code, response.text, self.key),
                                         response.status_code)
        try:
            return response.json()
        except ValueError:
            raise AssistantProviderError("The provider answered something that is not JSON")

    def models(self) -> List[str]:
        """The models the key can use, by name."""
        data = self._request("GET", "/models", MODELS_TIMEOUT_SECONDS)
        items = data.get("data") if isinstance(data, dict) else data
        names = []
        for item in items or []:
            name = item.get("id") if isinstance(item, dict) else item
            if name:
                # Google names its models "models/<name>"
                names.append(str(name).split("/", 1)[1] if str(name).startswith("models/") else str(name))
        return sorted(set(names))

    def chat(self, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """{message, usage}: the model's reply (its text and the tools it wants used) and the tokens it took."""
        if not self.model:
            raise AssistantProviderError("No model is chosen")
        # Keys starting with "_" are this side's own (another provider's raw content), never sent
        clean = [{key: value for key, value in message.items() if not str(key).startswith("_")}
                 for message in messages]
        body: Dict[str, Any] = {"model": self.model, "messages": clean}
        if tools:
            body["tools"] = tools
        data = self._request("POST", "/chat/completions", TIMEOUT_SECONDS, json=body)
        choices = data.get("choices") or []
        if not choices:
            raise AssistantProviderError("The provider gave no answer")
        usage = data.get("usage") or {}
        message = dict(choices[0].get("message") or {})
        if isinstance(message.get("content"), str):
            message["content"] = withoutReasoning(message["content"])
        return {
            "message": message,
            "finishReason": choices[0].get("finish_reason"),
            "usage": {"inputTokens": int(usage.get("prompt_tokens") or 0),
                      "outputTokens": int(usage.get("completion_tokens") or 0),
                      # Of the input, what the provider read from its cache (said by those that keep one)
                      "cachedTokens": cachedTokens(usage)},
        }
