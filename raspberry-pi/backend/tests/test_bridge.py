import json

from uart.serial_mqtt_bridge import clean_command


def test_allowed_commands_pass_through_as_one_line():
    line = clean_command(json.dumps({"command": "FORWARD", "linear_velocity": 0.5}))
    assert line.endswith("\n")
    assert json.loads(line) == {"command": "FORWARD", "linear_velocity": 0.5, "angular_velocity": 0.0}


def test_stop_clears_speeds():
    assert json.loads(clean_command('{"command": "ESTOP", "linear_velocity": 0.8}'))["linear_velocity"] == 0.0


def test_bad_or_unsafe_commands_are_dropped():
    for raw in ["not json", "{}", '{"command": "REBOOT"}', '{"command": "FORWARD", "linear_velocity": 9}', '{"command": "LEFT", "angular_velocity": "fast"}']:
        assert clean_command(raw) is None
