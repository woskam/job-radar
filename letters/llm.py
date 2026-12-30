"""
Shared model call handling for the four places this project calls a model
(generator.py, interview_prep.py, cv_tailor.py, setup_wizard.py).

Introduced after a code review found that none of the four checked
`response.stop_reason` -- a reply cut off by hitting max_tokens (thinking
tokens count against the ceiling too, and it was often only 2000-3000) or a
reply with no text block at all (thinking used the whole budget) was
returned and saved as if it were a finished, successful draft. See
ModelReplyError's callers for what happens once a reply is rejected here.

Two providers, picked with AI_PROVIDER in .env (the dashboard's Settings
page writes it):
- "anthropic" (default): Claude, through the official Anthropic SDK.
- "openai_compatible": any server that speaks OpenAI's chat-completions
  API -- OpenAI itself, OpenRouter, or a local model via Ollama or
  llama.cpp's server, for anyone who'd rather not use a paid API. The
  prompts were written and tuned for Claude; other models can do worse.
Settings are read from the environment on every call, not at import, so a
change saved in the dashboard applies without restarting anything.
"""

import os

import requests

PROVIDERS = {
    "anthropic": "Anthropic (Claude)",
    "openai_compatible": "OpenAI-compatible (OpenAI, OpenRouter, Ollama, llama.cpp, ...)",
}
DEFAULT_PROVIDER = "anthropic"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

# Claude models offered in the dashboard, with Anthropic's list prices in USD
# per million input/output tokens (first-party API, 2026-11). Any other model
# id still works; it just gets no cost estimate.
ANTHROPIC_MODELS = {
    "claude-opus-5-5": ("Claude Opus 5.5 -- most capable", 4.00, 20.00),
    "claude-sonnet-5-5": ("Claude Sonnet 5.5 -- balanced", 2.00, 10.00),
    "claude-sonnet-5": ("Claude Sonnet 5 -- previous Sonnet", 2.00, 10.00),
    "claude-haiku-5-5": ("Claude Haiku 5.5 -- cheapest", 0.10, 0.50),
}

# A ceiling on spend per reply, not a target length -- you pay for tokens
# actually generated, so a generous ceiling costs nothing when the reply is
# short. Shared across all four call sites rather than each guessing its
# own number.
MAX_TOKENS = 16000
OPENAI_TIMEOUT_SECONDS = 600  # a local model on a small machine can be slow


class ModelReplyError(RuntimeError):
    """The model replied, but the reply cannot be used as-is."""


class ConnectionCheckError(RuntimeError):
    """check_connection() couldn't confirm the provider, key and model work."""


def provider() -> str:
    value = os.environ.get("AI_PROVIDER", DEFAULT_PROVIDER)
    return value if value in PROVIDERS else DEFAULT_PROVIDER


def model() -> str:
    if provider() == "openai_compatible":
        return os.environ.get("OPENAI_MODEL", "")
    return os.environ.get("ANTHROPIC_MODEL") or DEFAULT_ANTHROPIC_MODEL


def reply_text(response) -> str:
    if response.stop_reason == "max_tokens":
        raise ModelReplyError("reply was cut off at max_tokens")
    if response.stop_reason == "refusal":
        raise ModelReplyError("the model declined the request")
    text = "\n".join(b.text for b in response.content if b.type == "text").strip()
    if not text:
        raise ModelReplyError(f"reply contained no text (stop_reason={response.stop_reason})")
    return text


def complete(system: str | None, user: str, api_key: str | None = None) -> str:
    """One prompt in, the reply's text out, from whichever provider is set.
    Raises ModelReplyError for a reply that can't be used as-is."""
    if provider() == "openai_compatible":
        return _complete_openai_compatible(system, user)

    from anthropic import Anthropic

    client = Anthropic(api_key=api_key) if api_key else Anthropic()
    extra = {"system": system} if system else {}
    response = client.messages.create(
        model=model(),
        max_tokens=MAX_TOKENS,
        messages=[{"role": "user", "content": user}],
        **extra,
    )
    return reply_text(response)


def _openai_settings() -> tuple[str, dict]:
    base_url = (os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_BASE_URL).rstrip("/")
    key = os.environ.get("OPENAI_API_KEY", "")
    # Local servers (Ollama, llama.cpp) usually need no key at all.
    return base_url, ({"Authorization": f"Bearer {key}"} if key else {})


def _complete_openai_compatible(system: str | None, user: str) -> str:
    base_url, headers = _openai_settings()
    if not model():
        raise ModelReplyError("no model set for the OpenAI-compatible provider (OPENAI_MODEL)")
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
    resp = requests.post(
        f"{base_url}/chat/completions",
        json={"model": model(), "messages": messages},
        headers=headers,
        timeout=OPENAI_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    choices = resp.json().get("choices") or []
    if not choices:
        raise ModelReplyError("reply contained no choices")
    if choices[0].get("finish_reason") == "length":
        raise ModelReplyError("reply was cut off at the server's length limit")
    text = ((choices[0].get("message") or {}).get("content") or "").strip()
    if not text:
        raise ModelReplyError(f"reply contained no text (finish_reason={choices[0].get('finish_reason')})")
    return text


def check_connection() -> str:
    """Confirms the configured provider accepts the key and knows the model,
    without generating anything: both providers' model listings are free.
    Returns a short success message, raises ConnectionCheckError otherwise."""
    if provider() == "openai_compatible":
        base_url, headers = _openai_settings()
        try:
            resp = requests.get(f"{base_url}/models", headers=headers, timeout=20)
        except requests.exceptions.RequestException as exc:
            raise ConnectionCheckError(f"Couldn't reach {base_url}: {exc}") from exc
        if resp.status_code in (401, 403):
            raise ConnectionCheckError("The server rejected the API key.")
        if not resp.ok:
            raise ConnectionCheckError(f"{base_url}/models answered HTTP {resp.status_code}.")
        try:
            ids = [m.get("id") for m in resp.json().get("data", [])]
        except ValueError:
            ids = []
        if ids and model() not in ids:
            sample = ", ".join(sorted(i for i in ids if i)[:8])
            raise ConnectionCheckError(f'The server is reachable, but has no model "{model()}". It lists: {sample}')
        return f'Connected to {base_url}; model "{model()}" is available.'

    import anthropic

    try:
        info = anthropic.Anthropic().models.retrieve(model())
    except anthropic.AuthenticationError as exc:
        raise ConnectionCheckError("Anthropic rejected the API key.") from exc
    except anthropic.PermissionDeniedError as exc:
        raise ConnectionCheckError("The API key isn't allowed to use this model.") from exc
    except anthropic.NotFoundError as exc:
        raise ConnectionCheckError(f'Anthropic has no model "{model()}".') from exc
    except anthropic.APIConnectionError as exc:
        raise ConnectionCheckError("Couldn't reach Anthropic -- check the internet connection.") from exc
    except anthropic.APIStatusError as exc:
        raise ConnectionCheckError(f"Anthropic answered HTTP {exc.status_code}: {exc.message}") from exc
    except TypeError as exc:
        # The SDK raises this when no credentials are configured at all.
        raise ConnectionCheckError("No Anthropic API key is set.") from exc
    return f"Connected to Anthropic; {info.display_name} is available."


def estimate_cost(input_tokens: int, output_tokens: int) -> float | None:
    """USD for one call with the configured model, or None when there's no
    price for it (a model not in ANTHROPIC_MODELS, or another provider)."""
    if provider() != "anthropic" or model() not in ANTHROPIC_MODELS:
        return None
    _, input_price, output_price = ANTHROPIC_MODELS[model()]
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000
