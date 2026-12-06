"""Docker logs are stored on disk: RPC URLs carrying API keys must never reach them."""

import logging

import httpx
import pytest

from meme_agents.executors.solana_rpc import SolanaRpc
from meme_agents.logs import RedactFilter, configure_logging


@pytest.fixture
def root_capture():
    """Capture through a real root handler carrying the RedactFilter, like production stdout."""
    records: list[str] = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            records.append(self.format(record))

    root = logging.getLogger()
    saved_level, saved = root.level, list(root.handlers)
    h = ListHandler()
    root.handlers = [h]
    configure_logging("DEBUG")
    yield records
    root.handlers = saved
    root.setLevel(saved_level)


def test_rpc_request_url_with_api_key_not_logged(root_capture):
    def ok(request):
        body = request.read()
        import json
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": json.loads(body)["id"], "result": {"value": 5}})

    # a real httpx transport layer would log the URL at INFO; MockTransport still goes through httpx's client log
    rpc = SolanaRpc("https://mainnet.helius-rpc.com/?api-key=XYZSECRET", transport=httpx.MockTransport(ok))
    assert rpc.get_balance_lamports("owner") == 5
    logging.getLogger("httpx").info("HTTP Request: POST https://mainnet.helius-rpc.com/?api-key=XYZSECRET")
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert all("XYZSECRET" not in line for line in root_capture)


def test_any_logger_line_with_a_key_is_redacted(root_capture):
    logging.getLogger("meme_agents.whatever").warning(
        "failed calling %s", "https://x.quiknode.pro/PATHTOKEN/?api-key=XYZSECRET")
    assert root_capture, "warning should be emitted"
    assert all("XYZSECRET" not in line and "PATHTOKEN" not in line for line in root_capture)


def test_filter_leaves_clean_messages_alone():
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "scan: %d candidates", (3,), None)
    assert RedactFilter().filter(rec) and rec.getMessage() == "scan: 3 candidates"
