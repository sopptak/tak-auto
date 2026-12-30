"""Resume only approved web Reels, using the original Meta container across restarts."""
import logging
import threading

from .instagram_publisher import InstagramAPIError, InstagramClient
from .postgres_document_store import DocumentStoreError

_LOG = logging.getLogger(__name__)
# Initial check, five one-minute checks, then three extra checks on the same ID.
MAX_CHECKS = 9


def check_reel(store, key, job):
    container = job["instagram_container"]
    check = job["instagram_checks"]
    stage = job["instagram_stage"]
    verifying = stage == "최종 게시"
    try:
        client = InstagramClient.from_environment_or_oauth()
        if client.instagram_user_id != job["instagram_account"]:
            raise ValueError("Instagram account changed")
        code = client.reel_status(container)
    except InstagramAPIError as error:
        code = error.code or "response"
        if code == "network" and check < MAX_CHECKS:
            return
    except (ValueError, OSError, RuntimeError):
        code = "configuration"

    if code == "PUBLISHED":
        # A container ID is not a media ID. Retain it as a confirmation, not a video_id.
        store.record_instagram_error(key, stage, code, False, check=check)
        return
    if verifying:
        # The previous POST may have succeeded. Never repeat it, even on FINISHED.
        if check >= MAX_CHECKS or code in {"ERROR", "EXPIRED", "configuration"}:
            store.record_instagram_error(key, stage, "unconfirmed", False, check=check)
        return
    if code == "IN_PROGRESS":
        if check < MAX_CHECKS:
            return
        code = "timeout"
    if code != "FINISHED":
        store.record_instagram_error(key, stage, code or "unknown_status", True, check=check)
        return
    if not store.claim_instagram_publish(key, container, check):
        return
    try:
        result = client.publish_finished_reel(container)
    except InstagramAPIError as error:
        # Leave the final intent in place for read-only reconciliation.
        _LOG.warning("Instagram final response uncertain (%s)", error.code)
        return
    store.complete_upload(key, result.media_id)


def start_worker(stop, store_factory):
    def run():
        while not stop.is_set():
            try:
                store = store_factory()
                pending = store.claim_due_instagram()
                if pending:
                    check_reel(store, *pending)
                    continue
            except (DocumentStoreError, OSError, RuntimeError, ValueError, KeyError):
                _LOG.warning("Instagram processing check unavailable")
            stop.wait(10)

    thread = threading.Thread(target=run, name="instagram-approved-reels", daemon=True)
    thread.start()
    return thread
