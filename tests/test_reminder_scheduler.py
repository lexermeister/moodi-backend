from uuid import UUID

from app.services.reminder_scheduler import ReminderScheduler


def test_scheduler_continues_across_targets_and_sources():
    first, second = UUID(int=1), UUID(int=2)
    calls = []

    class Source:
        def __init__(self, name):
            self.name = name

        def target_ids(self):
            return [first, second]

        def run(self, target_id):
            calls.append((self.name, target_id))
            if target_id == first:
                raise OSError

    class BrokenSource(Source):
        def target_ids(self):
            raise OSError

    ReminderScheduler(Source("check-ins"), BrokenSource("sessions"), Source("actions")).tick()
    assert calls == [
        ("check-ins", first),
        ("check-ins", second),
        ("actions", first),
        ("actions", second),
    ]
