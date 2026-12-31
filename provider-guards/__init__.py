"""Recover narrowly identified upstream failures without changing Hermes core.

HTTP 424 BYOK failures keep their existing retry/backoff behavior. Copilot's exact
HTTP 400 upstream_request_rejected response goes straight to configured fallback:
its generic rejection does not establish that the request has an invalid shape.
Other HTTP 400 responses, including explicit content-policy failures, stay with
Hermes' classifier. The hook fails open on malformed input.
"""

from typing import Any, Optional

from hermes_sdk import Plugin, model
from hermes_sdk.hooks import Classification, FailoverReason

plugin = Plugin()

_CODE = "byok_upstream_provider_failed"
_MESSAGE = "upstream provider returned an error"
_VERDICT = Classification(
    FailoverReason.server_error,
    retryable=True,
    should_fallback=True,
    message="Upstream provider failed (HTTP 424): retrying.",
)


def _body_code(body: Any) -> str:
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code.lower() if isinstance(code, str) else ""


def classify_upstream_error(
    status_code: Any = None, error_code: Any = None, error_message: Any = None, error_body: Any = None,
    provider: Any = None,
) -> Optional[Classification]:
    try:
        body = error_body if isinstance(error_body, dict) else {}
        upstream = body.get("error", body)
        if (status_code == 400 and provider == "copilot"
                and isinstance(upstream, dict) and upstream.get("code") == "upstream_request_rejected"
                and upstream.get("message") == "The model provider rejected the request."):
            return Classification(
                FailoverReason.server_error,
                retryable=False,
                should_fallback=True,
                message="Copilot upstream rejected the request (HTTP 400): trying configured fallback.",
            )
        if status_code != 424:
            return None
        code = error_code.lower() if isinstance(error_code, str) else ""
        message = error_message.lower() if isinstance(error_message, str) else ""
        if _CODE in (code, _body_code(error_body)) or _MESSAGE in message:
            return _VERDICT
    except Exception:
        return None
    return None


@plugin.on(model.classify_error)
def on_model_error(ctx, event):
    return classify_upstream_error(
        event.status_code, event.error_code, event.message, event.body_preview, event.provider
    )


__all__ = ["plugin", "classify_upstream_error"]
