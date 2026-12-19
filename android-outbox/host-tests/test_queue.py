"""Exercise production scan, SQLite migration, retry and cursor logic without a device."""
from test_configuration import HostCase


class QueueTest(HostCase):
    fixture_sources = ("QueueScenario",)
    production_sources = ("MessageRecord", "OutboxDatabase", "SmsScanner")
    scenario_class = "QueueScenario"

    def test_retry_identity_backoff_and_ack_survive_restart_and_timezone_change(self):
        self.scenario("before-retry", "after-restart")

    def test_upgrade_preserves_pending_and_clears_acknowledged_payloads(self):
        self.scenario("upgrade")

    def test_ignored_insert_cannot_silently_advance_past_missing_sms(self):
        self.scenario("rollback")

    def test_broadcast_generation_and_scan_cursor_are_independent(self):
        self.scenario("broadcast")

    def test_status_is_id_only_and_history_scan_is_bounded_and_resumable(self):
        self.scenario("bulk")

    def test_unusable_provider_ids_do_not_become_a_zero_baseline(self):
        self.scenario("bad-id")
