"""Tests for AlertingLogHandler."""

import asyncio
import logging
import threading

from serving.observability.log_handler import AlertingLogHandler


async def test_the_installed_handler_leaves_the_request_log_on_the_console():
    """The access log reaches stdout and LOG_FILE only through the root logger's handlers."""
    from serving.observability.log_handler import (
        install_alert_log_handler,
        uninstall_alert_log_handler,
    )

    console: list[logging.LogRecord] = []

    class _Console(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            console.append(record)

    root = logging.getLogger()
    sink = _Console(level=logging.INFO)
    handler = AlertingLogHandler(maxsize=10)
    request_log = logging.getLogger("serving.servers.middleware.request_log")
    previous_level = request_log.level
    root.addHandler(sink)
    request_log.setLevel(logging.INFO)
    install_alert_log_handler(handler)
    try:
        request_log.info("http_request")

        assert [record.getMessage() for record in console] == ["http_request"]
        assert handler.queue.qsize() == 1
    finally:
        uninstall_alert_log_handler(handler)
        root.removeHandler(sink)
        request_log.setLevel(previous_level)


# --- records logged from worker threads -------------------------------------------


def _log_from_thread(logger: logging.Logger, message: str) -> BaseException | None:
    """Log ``message`` from a fresh thread, as ``send_email`` does from the threadpool."""
    raised: list[BaseException] = []

    def worker() -> None:
        try:
            logger.warning(message)
        except BaseException as exc:  # the point is to see it
            raised.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=5)
    return raised[0] if raised else None


async def test_a_full_queue_still_drops_the_oldest_for_a_threaded_record():
    handler = AlertingLogHandler(maxsize=2)
    logger = logging.getLogger("test.alerts.handler.thread-overflow")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        logger.warning("first")
        logger.warning("second")
        assert _log_from_thread(logger, "third") is None
        for _ in range(100):  # handed to the loop; queued on its next turn
            if handler.dropped_count:
                break
            await asyncio.sleep(0.01)
        assert [handler.queue.get_nowait().getMessage() for _ in range(2)] == ["second", "third"]
        assert handler.dropped_count == 1
    finally:
        logger.removeHandler(handler)


def test_a_record_after_its_loop_has_closed_is_counted_not_raised():
    loop = asyncio.new_event_loop()

    async def make() -> AlertingLogHandler:
        return AlertingLogHandler(maxsize=2)

    handler = loop.run_until_complete(make())
    loop.close()
    logger = logging.getLogger("test.alerts.handler.closed")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        assert _log_from_thread(logger, "late") is None
        assert handler.dropped_count == 1
    finally:
        logger.removeHandler(handler)
