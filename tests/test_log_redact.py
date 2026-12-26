import io
import logging

from docktarr import log_redact

FAKE = "8659795367:AAFakeTokenValueForTestsOnly_abcdefghij"


def _capture():
    root = logging.getLogger("redact-test-root")
    root.handlers.clear()
    root.propagate = False
    stream = io.StringIO()
    h = logging.StreamHandler(stream)
    h.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    root.addHandler(h)
    root.setLevel(logging.DEBUG)
    log_redact.install(root)
    return root, stream


def test_bot_token_in_url_is_masked():
    root, stream = _capture()
    root.info(
        'HTTP Request: POST https://api.telegram.org/bot%s/sendMessage "HTTP/1.1 401"',
        FAKE,
    )
    out = stream.getvalue()
    assert FAKE not in out
    assert "/bot<redacted>/sendMessage" in out


def test_api_key_pairs_are_masked():
    root, stream = _capture()
    root.warning(
        "calling with apikey=abcdef0123456789abcdef and X-Api-Key: 0123456789abcdef0123"
    )
    out = stream.getvalue()
    assert "abcdef0123456789abcdef" not in out
    assert "0123456789abcdef0123" not in out


def test_plain_messages_unchanged():
    root, stream = _capture()
    root.info("Stall detector: scanning for stuck downloads")
    assert (
        stream.getvalue()
        .strip()
        .endswith("Stall detector: scanning for stuck downloads")
    )


def test_httpx_logger_quieted():
    log_redact.install(logging.getLogger("redact-test-root"))
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
