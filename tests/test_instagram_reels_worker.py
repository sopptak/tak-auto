from unittest import TestCase
from unittest.mock import Mock, patch

from content_engine.instagram_publisher import InstagramAPIError, InstagramClient
from content_engine.instagram_reels_worker import MAX_CHECKS, check_reel


class InstagramReelsWorkerTests(TestCase):
    def setUp(self):
        self.store = Mock()
        self.transport = Mock()
        client = InstagramClient("token", "123", transport=self.transport)
        factory = patch.object(InstagramClient, "from_environment_or_oauth", return_value=client)
        factory.start()
        self.addCleanup(factory.stop)
        self.job = {"instagram_container": "456", "instagram_account": "123", "instagram_stage": "영상 처리"}

    def check(self, count, **changes):
        check_reel(self.store, "key", dict(self.job, instagram_checks=count, **changes))

    def test_timeout_then_resume_without_reupload_or_double_post(self):
        self.transport.side_effect = [{"status_code": "IN_PROGRESS"}] * 6 + [
            {"status_code": "FINISHED"}, {"id": "789"}, {"status_code": "FINISHED"}]
        self.store.claim_instagram_publish.side_effect = [True, False]
        for count in range(1, 7):
            self.check(count)
        self.store.record_instagram_error.assert_not_called()
        self.store.claim_instagram_publish.assert_not_called()
        self.check(7)
        self.check(7)
        self.store.complete_upload.assert_called_once_with("key", "789")
        posts = [call for call in self.transport.call_args_list if call.args[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].kwargs["fields"], {"creation_id": "456"})

    def test_lost_response_and_restart_only_check_original_container(self):
        self.transport.side_effect = [{"status_code": "FINISHED"}, InstagramAPIError("lost", code="network"),
                                      {"status_code": "FINISHED"}, {"status_code": "PUBLISHED"}]
        self.check(1)
        self.check(2, instagram_stage="최종 게시")
        self.check(3, instagram_stage="최종 게시")
        self.store.claim_instagram_publish.assert_called_once()
        self.store.record_instagram_error.assert_called_once_with("key", "최종 게시", "PUBLISHED", False, check=3)
        self.store.complete_upload.assert_not_called()

    def test_timeout_and_failure_stop_for_instagram_only_retry(self):
        for status, code in (("IN_PROGRESS", "timeout"), ("ERROR", "ERROR"), ("EXPIRED", "EXPIRED")):
            self.transport.return_value = {"status_code": status}
            self.check(MAX_CHECKS)
            self.store.record_instagram_error.assert_called_with("key", "영상 처리", code, True, check=MAX_CHECKS)
        self.store.claim_instagram_publish.assert_not_called()

    def test_changed_account_never_calls_meta(self):
        self.check(1, instagram_account="999")
        self.transport.assert_not_called()
        self.store.claim_instagram_publish.assert_not_called()

    def test_deferred_submission_stores_id_before_returning(self):
        self.transport.return_value = {"id": "456"}
        client = InstagramClient("token", "123", transport=self.transport)
        save = Mock()
        fields = dict(video_url="https://example.org/clip.mp4", caption="문안", on_container=save, defer=True)
        self.assertIsNone(client.publish_reel(**fields))
        save.assert_called_once_with("456")
        self.assertIsNone(client.publish_reel(**fields, container_id="456"))
        self.transport.assert_called_once()
        self.assertEqual(save.call_count, 2)
