"""The snapshot parser and the request allow-list. No network, no Home Assistant."""

from __future__ import annotations

import unittest

from custom_components.geely.cloud.guard import ALLOWED
from custom_components.geely.snapshot import (
    charge_rate,
    consumption,
    fresh_upload_due,
    keep,
    parse_status,
    report_age_seconds,
    reported_days,
)


def _sample() -> dict:
    return {"vehicleStatus": {
        "updateTime": "1795361037799",
        "basicVehicleStatus": {
            "engineStatus": "engine_running",
            "speed": "85.0",
            "speedValidity": "false",
            "direction": "234",
            "distanceToEmpty": "320",
            "position": {
                "latitude": "-90000000",
                "longitude": "100800000",
                "altitude": "1470",
                "posCanBeTrusted": "true",
                "marsCoordinates": "false",
            },
        },
        "additionalVehicleStatus": {
            "electricVehicleStatus": {
                "chargeLevel": "93",
                "distanceToEmptyOnBatteryOnly": "320",
                "isCharging": "false",
                "isPluggedIn": "false",
                "statusOfChargerConnection": "0",
                "timeToFullyCharged": "0",
            },
            "maintenanceStatus": {
                "odometer": "9893.4",
                "distanceToService": "10121",
                "daysToService": "1",
                "mainBatteryStatus": {"voltage": "14.0"},
                "tyreStatusDriver": "0",
            },
            "runningStatus": {"avgSpeed": "41"},
            "climateStatus": {
                "preClimateActive": "true",
                "exteriorTemp": "151",
                "exteriorTempValidity": "false",
            },
            "drivingSafetyStatus": {
                "doorOpenStatusDriver": "0",
                "doorLockStatusDriver": "1",
                "trunkOpenStatus": "0",
                "trunkLockStatus": "1",
                "engineHoodOpenStatus": "0",
                "electricParkBrakeStatus": "0",
                "seatBeltStatusDriver": "false",
                "seatBeltStatusPassenger": "true",
            },
        },
    }}


class Snapshot(unittest.TestCase):
    def test_an_invalid_speed_is_kept_but_not_shown_as_speed(self):
        parsed = parse_status(_sample())
        self.assertIsNone(parsed["speed_kmh"])
        self.assertEqual(parsed["speed_reported"], 85.0)
        self.assertFalse(parsed["speed_valid"])
        self.assertIsNone(parsed["outside_c"])
        self.assertEqual(parsed["outside_reported"], 151.0)

    def test_the_readings_that_were_valid(self):
        parsed = parse_status(_sample())
        self.assertEqual(parsed["battery_pct"], 93.0)
        self.assertEqual(parsed["range_km"], 320.0)
        self.assertEqual(parsed["odometer_km"], 9893.4)
        self.assertEqual(parsed["aux_voltage"], 14.0)
        self.assertEqual(parsed["altitude_m"], 1470.0)
        self.assertEqual(parsed["latitude"], -25.0)
        self.assertEqual(parsed["longitude"], 28.0)
        self.assertTrue(parsed["position_trusted"])
        self.assertTrue(parsed["engine_on"])
        self.assertFalse(parsed["charging"])
        self.assertFalse(parsed["door_driver"])
        self.assertTrue(parsed["lock_driver"])
        self.assertTrue(parsed["trunk_locked"])
        self.assertEqual(parsed["seatbelt_driver"], "Buckled")
        self.assertEqual(parsed["seatbelt_passenger"], "Unbuckled")
        self.assertTrue(parsed["pre_climate"])
        self.assertIsNone(parsed["tyre_driver_kpa"])
        self.assertEqual(parsed["park_brake"], "Released")

    def test_charge_power_is_the_live_supply(self):
        data = _sample()
        electric = data["vehicleStatus"]["additionalVehicleStatus"]["electricVehicleStatus"]
        electric["statusOfChargerConnection"] = "3"
        electric["chargeUAct"] = "230.4"
        electric["chargeIAct"] = "28.0"
        electric["dcDcConnectStatus"] = "0"
        rate = charge_rate(data)
        self.assertEqual(rate["charge_kw"], 6.45)
        self.assertEqual(rate["charge_volts"], 230.4)
        self.assertEqual(rate["charge_amps"], 28.0)
        self.assertEqual(rate["charge_kind"], "AC")
        self.assertEqual(rate["charge_source"], "measured")
        self.assertIsNone(charge_rate(_sample())["charge_kw"])

    def test_charge_power_is_estimated_from_time_and_percent(self):
        data = _sample()
        electric = data["vehicleStatus"]["additionalVehicleStatus"]["electricVehicleStatus"]
        electric["statusOfChargerConnection"] = "3"
        electric["isCharging"] = "true"
        electric["chargeLevel"] = "38"
        electric["timeToFullyCharged"] = "540"
        rate = charge_rate(data)
        self.assertEqual(rate["charge_kw"], 2.71)
        self.assertEqual(rate["charge_source"], "estimated")
        self.assertIsNone(rate["charge_volts"])

    def test_the_whole_reply_is_kept(self):
        raw = _sample()
        raw["result"] = {"sessionId": "TX1", "accessToken": "nope"}
        kept = keep(raw)
        self.assertEqual(kept["result"]["sessionId"], "TX1")
        self.assertNotIn("accessToken", kept["result"])
        self.assertEqual(
            kept["vehicleStatus"]["basicVehicleStatus"]["speed"], "85.0")
        self.assertEqual(keep({"list": []}), {"list": []})

    def test_a_short_reply_does_not_invent_values(self):
        parsed = parse_status({"vehicleStatus": {}})
        self.assertIsNone(parsed["battery_pct"])
        self.assertIsNone(parsed["latitude"])
        self.assertIsNone(parsed["engine_on"])


    def test_a_quiet_car_is_asked_to_upload_once(self):
        self.assertTrue(fresh_upload_due(200, 1000))
        self.assertFalse(fresh_upload_due(200, 30))
        self.assertFalse(fresh_upload_due(20, 1000))
        self.assertTrue(fresh_upload_due(None, 1000))
        self.assertFalse(fresh_upload_due(None, 30))
        self.assertTrue(fresh_upload_due(20, 30, forced=True))
        self.assertEqual(
            report_age_seconds(
                {"vehicleStatus": {"updateTime": 1_700_000_000_000}},
                1_700_000_100),
            100)


class Duration(unittest.TestCase):
    def test_time_to_full_reads_as_hours_and_minutes(self):
        from custom_components.geely.cloud.readings import _duration

        self.assertEqual(_duration(532), "8 h 52 min")
        self.assertEqual(_duration(60), "1 h")
        self.assertEqual(_duration(45), "45 min")
        self.assertEqual(_duration(90), "1 h 30 min")


class Consumption(unittest.TestCase):
    def test_a_missing_consumption_is_not_invented_from_the_range(self):
        rate = consumption(_sample())
        self.assertIsNone(rate["consumption_kwh_100"])
        self.assertIsNone(rate["trip_consumption_kwh_100"])

    def test_a_reported_average_is_kept(self):
        data = _sample()
        electric = data["vehicleStatus"]["additionalVehicleStatus"]["electricVehicleStatus"]
        electric["averPowerConsumption"] = "16.4"
        electric["averTraPowerConsumption"] = "12.1"
        rate = consumption(data)
        self.assertEqual(rate["consumption_kwh_100"], 16.4)
        self.assertEqual(rate["consumption_source"], "measured")
        self.assertEqual(rate["trip_consumption_kwh_100"], 12.1)
        self.assertEqual(rate["trip_consumption_source"], "measured")

    def test_the_constant_one_day_to_service_is_not_a_reading(self):
        catalogue = [{"functionId": "remote_charge_1", "valueEnable": True}]
        self.assertEqual(parse_status(_sample())["days_to_service"], 1)
        self.assertIsNone(reported_days(1, catalogue))
        self.assertEqual(reported_days(220, catalogue), 220)
        self.assertEqual(reported_days(1, None), 1)

    def test_a_drive_estimates_trip_consumption_from_the_battery_drop(self):
        import os
        import tempfile

        from custom_components.geely.trips import TripLog

        folder = tempfile.mkdtemp()
        log = TripLog(os.path.join(folder, "trips.json"))
        start = {
            "t": 1_000, "engine_on": True, "odometer_km": 100.0,
            "battery_pct": 80, "latitude": -25.0, "longitude": 28.0,
        }
        end = {
            "t": 2_000, "engine_on": False, "odometer_km": 128.4,
            "battery_pct": 71, "latitude": -25.1, "longitude": 28.1,
        }
        log.observe("CAR", start)
        blank = log.windows("CAR")
        self.assertIsNone(blank["trip"])
        self.assertIsNone(blank["all_time"])
        log.observe("CAR", end)
        done = log.windows("CAR")
        self.assertEqual(done["trip"], 12.49)
        self.assertEqual(done["all_time"], 12.49)
        self.assertIsNone(done["since_charge"])
        self.assertIsNone(done["since_reset"])

    def test_average_is_the_finished_trips_and_charging_does_not_move_it(self):
        import os
        import tempfile

        from custom_components.geely.trips import TripLog

        folder = tempfile.mkdtemp()
        log = TripLog(os.path.join(folder, "trips.json"))

        def drive(start_t, start_km, start_pct, end_pct, lon):
            log.observe("CAR", {
                "t": start_t, "engine_on": True, "odometer_km": start_km,
                "battery_pct": start_pct, "latitude": -25.0, "longitude": lon,
            })
            log.observe("CAR", {
                "t": start_t + 1000, "engine_on": False,
                "odometer_km": start_km + 39.4, "battery_pct": end_pct,
                "latitude": -25.1, "longitude": lon + 0.1,
            })

        drive(1_000, 100.0, 90, 80, 28.0)
        self.assertEqual(log.windows("CAR")["all_time"], 10.0)
        drive(3_000, 200.0, 80, 60, 28.2)
        self.assertEqual(log.windows("CAR")["trip"], 20.0)
        self.assertEqual(log.windows("CAR")["all_time"], 15.0)
        log.observe("CAR", {
            "t": 5_000, "engine_on": False, "charging": True, "odometer_km": 239.4,
            "battery_pct": 70, "latitude": -25.1, "longitude": 28.3,
        })
        log.observe("CAR", {
            "t": 6_000, "engine_on": False, "charging": False, "odometer_km": 239.4,
            "battery_pct": 90, "latitude": -25.1, "longitude": 28.3,
        })
        self.assertEqual(log.windows("CAR")["trip"], 20.0)
        self.assertEqual(log.windows("CAR")["all_time"], 15.0)
        self.assertIsNone(log.windows("CAR")["since_charge"])
        drive(7_000, 300.0, 90, 80, 28.4)
        after = log.windows("CAR")
        self.assertEqual(after["trip"], 10.0)
        self.assertEqual(after["since_charge"], 10.0)
        self.assertEqual(after["all_time"], 13.33)
        log.reset("CAR", 8_000)
        self.assertIsNone(log.windows("CAR")["since_reset"])
        drive(9_000, 400.0, 80, 60, 28.6)
        cleared = log.windows("CAR")
        self.assertEqual(cleared["since_reset"], 20.0)
        self.assertEqual(cleared["all_time"], 15.0)
        self.assertEqual(cleared["since_charge"], 15.0)

    def test_the_consumption_record_outlives_the_route_list(self):
        import os
        import tempfile

        import custom_components.geely.trips as trips_mod
        from custom_components.geely.trips import TripLog

        folder = tempfile.mkdtemp()
        log = TripLog(os.path.join(folder, "trips.json"))
        previous = trips_mod._MAX_TRIPS
        trips_mod._MAX_TRIPS = 1
        try:
            for index, start_t in enumerate((1_000, 3_000)):
                log.observe("CAR", {
                    "t": start_t, "engine_on": True, "odometer_km": 100.0 + index,
                    "battery_pct": 90, "latitude": -25.0, "longitude": 28.0 + index,
                })
                log.observe("CAR", {
                    "t": start_t + 1000, "engine_on": False,
                    "odometer_km": 139.4 + index, "battery_pct": 80,
                    "latitude": -25.1, "longitude": 28.1 + index,
                })
        finally:
            trips_mod._MAX_TRIPS = previous
        self.assertEqual(log.summary("CAR")["saved"], 1)
        self.assertEqual(log.windows("CAR")["all_time_drives"], 2)


class Commands(unittest.TestCase):
    def _e2(self):
        from custom_components.geely.cloud.capabilities import controls

        def row(function_id, **extra):
            item = {"functionId": function_id, "valueEnable": True}
            item.update(extra)
            return item

        return controls([
            row("remote_lock_unlock", valueEnum="door,Front_trunk"),
            row("remote_trunk_unlock"),
            row("remote_air_condition_switch", valueRange="15.5|28.5"),
            row("remote_window_open"),
            row("remote_window_close"),
            row("honk_flash"),
            row("remote_appointment_charging", paramsJson=[
                {"nameKey": "remote_charge_1_chargestarttime", "config": "1"},
            ]),
            row("remote_charge_1"),
        ])

    def test_an_e2_gets_its_own_commands_and_no_charge_switch(self):
        from custom_components.geely.cloud.commands import action_body, schedule_body

        caps = self._e2()
        self.assertFalse(caps["charge_switch"])
        self.assertEqual(caps["boot"], "rtu")
        self.assertEqual(caps["climate"], "rce")
        self.assertEqual(caps["windows"], "rws")
        self.assertEqual(caps["schedule"], "slot_2")
        self.assertTrue(caps["frunk"])
        self.assertEqual((caps["temp_min"], caps["temp_max"]), (16.0, 28.0))
        locked = action_body("lock", "user", caps, now_ms=1)
        self.assertEqual(locked["serviceId"], "RDL_2")
        self.assertEqual(locked["serviceParameters"], [{"key": "door", "value": "all"}])
        boot = action_body("boot", "user", caps, now_ms=1)
        self.assertEqual(boot["serviceId"], "RTU")
        air = action_body("ac_on", "user", caps, temperature=22, now_ms=1)
        self.assertEqual(air["serviceId"], "RCE")
        self.assertEqual(air["serviceParameters"], [{"key": "rce", "value": "22"}])
        self.assertEqual(air["operationScheduling"]["duration"], 60)
        windows = action_body("windows_close", "user", caps, now_ms=1)
        self.assertEqual(windows["serviceParameters"], [{"key": "rws", "value": "all"}])
        saved = {"scheduleList": [{
            "startTime": "23:00", "endtime": "07:00", "day": "1,2,3,4,5",
        }]}
        body = schedule_body("slot_2", "start", saved, "VIN", now_ms=1)
        self.assertEqual(body["bizType"], "2")
        self.assertEqual(body["scheduleList"][0]["duration"], "08:00")
        self.assertEqual(body["scheduleList"][0]["startTime"], "23:00")

    def test_a_schedule_without_a_window_is_not_sent(self):
        from custom_components.geely.cloud.commands import CommandError, schedule_body

        with self.assertRaises(CommandError):
            schedule_body("slot_2", "start", {}, "VIN")

    def test_a_newer_car_uses_the_other_command_set(self):
        from custom_components.geely.cloud.capabilities import controls
        from custom_components.geely.cloud.commands import action_body

        def row(function_id):
            return {"functionId": function_id, "valueEnable": True}

        caps = controls([
            row("remote_control_lock_2"),
            row("remote_control_unlock_2"),
            row("remote_climate_control_2"),
            row("remote_control_window_2"),
            row("remote_charge_2"),
            row("apt_charging_single_cycle_G2"),
        ])
        self.assertTrue(caps["charge_switch"])
        self.assertEqual(caps["climate"], "rce_2")
        self.assertEqual(caps["windows"], "rws_2")
        self.assertEqual(caps["schedule"], "slot_6")
        started = action_body("charge_start", "user", caps, now_ms=1)
        self.assertEqual(started["serviceId"], "RCS")
        self.assertEqual(started["command"], "start")


class CommandPace(unittest.TestCase):
    def test_a_busy_car_is_asked_again_then_left(self):
        from custom_components.geely.cloud.commands import deliver

        calls = {"n": 0}
        slept: list[float] = []

        def send():
            calls["n"] += 1
            return "busy" if calls["n"] < 3 else "accepted"

        result, quiet = deliver(
            send, quiet_until=0, now=lambda: 100.0, sleep=slept.append)
        self.assertEqual(result, "accepted")
        self.assertEqual(slept, [8, 8])
        self.assertEqual(quiet, 112.0)

    def test_the_next_command_waits_until_the_previous_one_can_finish(self):
        from custom_components.geely.cloud.commands import deliver

        slept: list[float] = []
        result, quiet = deliver(
            lambda: "ok", quiet_until=50, now=lambda: 40.0, sleep=slept.append)
        self.assertEqual(result, "ok")
        self.assertEqual(slept, [10.0])
        self.assertEqual(quiet, 52.0)

    def test_every_wait_is_written_down(self):
        from custom_components.geely.cloud.commands import deliver

        calls = {"n": 0}
        notes: list[str] = []

        def send():
            calls["n"] += 1
            return "busy" if calls["n"] < 2 else "accepted"

        deliver(send, quiet_until=45, now=lambda: 40.0,
                sleep=lambda _s: None, note=notes.append)
        self.assertEqual(notes, [
            "waited 5 s for the previous command to finish",
            "the car was still busy (code 8070), trying again in 8 s",
        ])


class AllowList(unittest.TestCase):
    def test_the_only_wake_is_the_status_upload(self):
        puts = [row for row in ALLOWED if row[1] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertIn("telematics", puts[0][3])
        blob = " ".join(" ".join(row) for row in ALLOWED)
        for banned in ("serviceId", "operationScheduling"):
            self.assertNotIn(banned, blob)
        schedule = [row for row in ALLOWED if "charge-server" in row[3]]
        self.assertEqual([row[1] for row in schedule], ["GET", "POST"])


if __name__ == "__main__":
    unittest.main()
