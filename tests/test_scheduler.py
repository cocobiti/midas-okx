import unittest
from datetime import datetime, timezone

from core.signals import ET
from main import setup_scheduler


class SchedulerTests(unittest.TestCase):
    def test_non_new_york_timezone_is_rejected(self):
        with self.assertRaises(ValueError):
            setup_scheduler({"schedule": {"timezone": "Asia/Shanghai"}})

    def test_every_cron_trigger_is_explicitly_new_york(self):
        scheduler = setup_scheduler()
        self.assertEqual(str(scheduler.timezone), "America/New_York")
        for job in scheduler.get_jobs():
            self.assertEqual(
                str(job.trigger.timezone),
                "America/New_York",
                msg=f"{job.id} used {job.trigger.timezone}",
            )

    def test_morning_and_review_fire_at_et_times(self):
        scheduler = setup_scheduler({
            "schedule": {
                "timezone": "America/New_York",
                "morning_card": "8:15",
                "daily_review": "16:30",
            }
        })
        now = datetime(2026, 7, 20, 0, 0, tzinfo=timezone.utc)
        morning = scheduler.get_job("morning_card").trigger.get_next_fire_time(None, now)
        review = scheduler.get_job("daily_review").trigger.get_next_fire_time(None, now)
        self.assertEqual((morning.astimezone(ET).hour, morning.minute), (8, 15))
        self.assertEqual((review.astimezone(ET).hour, review.minute), (16, 30))

    def test_yaml_schedule_values_are_applied(self):
        scheduler = setup_scheduler({
            "schedule": {
                "timezone": "America/New_York",
                "morning_card": "7:45",
                "premarket_analysis": "8:30",
                "dynamic_bias_hours": [8, 10],
                "intraday_scan": 10,
                "daily_review": "17:05",
                "weekly_weights": "sun 13:20",
            }
        })
        now = datetime(2026, 7, 20, 0, 0, tzinfo=timezone.utc)
        morning = scheduler.get_job("morning_card").trigger.get_next_fire_time(None, now).astimezone(ET)
        bias = scheduler.get_job("dynamic_bias").trigger.get_next_fire_time(None, now).astimezone(ET)
        review = scheduler.get_job("daily_review").trigger.get_next_fire_time(None, now).astimezone(ET)
        self.assertEqual((morning.hour, morning.minute), (7, 45))
        self.assertEqual((bias.hour, bias.minute), (8, 30))
        self.assertEqual((review.hour, review.minute), (17, 5))


if __name__ == "__main__":
    unittest.main()
