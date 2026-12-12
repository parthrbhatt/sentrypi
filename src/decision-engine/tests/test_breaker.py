from sentrypi_decision_engine.breaker import Breaker


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_opens_after_threshold_and_closes_after_cooldown():
    clock = Clock()
    b = Breaker(failures=3, cooldown=60, clock=clock)
    b.fail(); b.fail()
    assert not b.is_open()
    b.fail()
    assert b.is_open()
    clock.now = 61
    assert not b.is_open()
    b.fail()  # first try after the cooldown fails: open again straight away
    assert b.is_open()


def test_success_resets():
    b = Breaker(failures=2, cooldown=60, clock=Clock())
    b.fail(); b.ok(); b.fail()
    assert not b.is_open()
