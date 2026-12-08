from core import metrics
from services import transfer


def test_cancel_token_namespace():
    transfer.clear_cancel(777)
    transfer.clear_cancel_job(778)
    base = metrics.get("cancel_requests")

    transfer.request_cancel(777)
    assert transfer.is_cancelled(777) is True
    transfer.clear_cancel(777)
    assert transfer.is_cancelled(777) is False

    transfer.request_cancel_job(778)
    assert transfer.is_cancelled(-778) is True     # 负数 → j:<jid>
    transfer.clear_cancel_job(778)
    assert transfer.is_cancelled(-778) is False

    assert metrics.get("cancel_requests") == base + 2
