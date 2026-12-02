"""cnc_statinfo's emergency / alarm fields are codes: a RESET is not an emergency stop, a warning is no alarm."""
from machine_monitor.drivers.fanuc_focas import status_flags


def test_reset_is_not_an_emergency_stop():
    assert status_flags(0, 2) == (False, False)          # RESET (end of program, robot reset)
    assert status_flags(0, 3) == (False, False)          # WAIT (35i)
    assert status_flags(0, 1) == (False, True)           # real emergency stop


def test_warnings_are_not_alarms():
    for w in (2, 3, 4, 5, 6, 7):                         # battery, fan, PS, FSSB, insulation, encoder
        assert status_flags(w, 0) == (False, False)
    assert status_flags(1, 0) == (True, False)
    assert status_flags(8, 0) == (True, False)           # PMC alarm
