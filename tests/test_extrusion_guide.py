import configparser
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from klippy.oc_encoder_flow import CREATOR5_COMMANDS, EncoderFlow


ROOT = Path(__file__).resolve().parents[1]


class CommandError(Exception):
    pass


class Command(dict):
    error = CommandError

    def __init__(self, info, **params):
        super().__init__(params)
        self.respond_info = info

    def get_int(self, name, default=None, minval=None, maxval=None):
        value = int(self.get(name, default))
        if (minval is not None and value < minval) or (maxval is not None and value > maxval):
            raise CommandError(name)
        return value

    def get_float(self, name, default=None, **limits):
        return float(self[name]) if name in self else default

    def get_command_parameters(self):
        return self


class GuideTest(unittest.TestCase):
    def setUp(self):
        self.commands = {}
        self.messages = []
        self.moves = []
        self.scripts = []
        self.wheels = [SimpleNamespace(pulse_count=0) for _ in range(4)]
        self.tool = 2
        self.active_print = False
        self.homed_axes = "xyz"
        self.sensor_error = None
        self.pickup_ok = True
        self.afc = {"tool_start_status": True, "load_temp": 215.}
        self.changer = Mock(rotation_pending=None, print_z_baseline=[1.] * 4)
        self.changer.get_status.side_effect = lambda now: {
            "active_tool": self.tool, "busy": False, "sensor_error": self.sensor_error}
        self.block_nozzle_z = False
        self.count_loss = {240: 3, 360: 4}
        self.hotend = {"temperature": 220., "target": 220., "can_extrude": True}
        self.gcode = Mock()
        self.gcode.register_command.side_effect = lambda name, fn, **kwargs: self.commands.update({name: fn})
        self.gcode.respond_raw.side_effect = self.messages.append
        self.gcode.run_script_from_command.side_effect = self.run_script
        self.gcode.get_status.return_value = {"commands": CREATOR5_COMMANDS + (
            "C5_AUTO_NOZZLE_Z", "C5_HOME_FOR_PRINT", "AFC_SELECT_TOOL", "SET_HEATER_TEMPERATURE")}
        extruder = Mock(max_e_velocity=15, max_e_accel=500, max_e_dist=50, filament_area=2.5)
        self.extruder = extruder
        extruder.get_status.return_value = self.hotend
        extruder.get_heater.return_value = SimpleNamespace(min_extrude_temp=150., max_temp=350.)
        head = Mock()
        head.get_extruder.return_value = extruder
        head.get_status.side_effect = lambda now: {
            "max_accel": 2000, "minimum_cruise_ratio": .5, "homed_axes": self.homed_axes,
            "extruder": "extruder%d" % self.tool if self.tool else "extruder"}
        bed = Mock()
        bed.get_status.return_value = {"target": 60.}
        sensor = Mock()
        sensor.get_status.return_value = self.afc
        print_stats = Mock()
        print_stats.get_status.side_effect = lambda t: {"state": "printing" if self.active_print else "standby"}
        pause = Mock()
        pause.get_status.return_value = {"is_paused": False}
        sd = Mock()
        sd.is_active.return_value = False
        objects = {"gcode": self.gcode, "toolhead": head, "print_stats": print_stats,
                   "creator5_toolchanger": self.changer, "heater_bed": bed,
                   "pause_resume": pause, "virtual_sdcard": sd}
        for tool, wheel in enumerate(self.wheels):
            objects["filament_motion_sensor fm_ex%d" % tool] = wheel
            objects["AFC_extruder extruder%d" % tool] = sensor
            objects["extruder%d" % tool if tool else "extruder"] = extruder
        printer = Mock(command_error=CommandError)
        printer.get_state_message.return_value = ("", "ready")
        printer.get_reactor.return_value.monotonic.return_value = 100.
        self.printer = printer
        printer.wait_while.side_effect = self.wait_for_heat
        printer.lookup_object.side_effect = lambda name, *args: objects.get(name, *args)
        config = Mock(error=ValueError)
        config.get_printer.return_value = printer
        config.get.side_effect = lambda name, default: default
        self.config = config
        self.flow = EncoderFlow(config)
        klipper = configparser.ConfigParser(interpolation=None)
        klipper.read(ROOT / "config/extrusion-compensation.cfg")
        self.launch = klipper["gcode_macro EXTRUSION_CHECK"]["gcode"].strip()
        self.send(self.launch)

    def run_script(self, script):
        for line in script.splitlines():
            self.scripts.append(line)
            if line == "C5_HOME_FOR_PRINT":
                self.homed_axes = "xyz"
                self.tool = None
            if line.startswith("AFC_SELECT_TOOL") and self.pickup_ok:
                self.tool = int(line.split("=extruder")[1] or 0)
                self.changer.print_z_baseline[self.tool] = None
            if line.startswith("C5_CHECK_LOAD_TOOL") and (self.tool is None or line != "C5_CHECK_LOAD_TOOL T=%d" % self.tool):
                raise CommandError("Attach the requested tool")
            if line.startswith("C5_AUTO_NOZZLE_Z"):
                self.changer.print_z_baseline[self.tool] = 1.
            if line == "C5_VERIFY_NOZZLE_Z" and (self.block_nozzle_z or self.changer.print_z_baseline[self.tool] is None):
                raise CommandError("Apply nozzle Z")
            if line.startswith("SET_HEATER_TEMPERATURE "):
                self.hotend["target"] = float(line.split(" TARGET=")[1])
            if line.startswith("G1 E"):
                length, feed = (float(value) for value in re.fullmatch(r"G1 E([\d.]+) F([\d.]+)", line).groups())
                self.moves.append((length, feed))
                self.wheels[self.tool].pulse_count += max(0, round(length) - self.count_loss.get(feed, 0))

    def wait_for_heat(self, waiting):
        if waiting(100.):
            self.hotend["temperature"] = self.hotend["target"]
            self.hotend["can_extrude"] = True
            self.assertFalse(waiting(110.))

    def send(self, line):
        command, *args = line.split()
        self.commands[command](Command(self.messages.append, **dict(arg.split("=") for arg in args)))

    def button(self, label):
        for message in reversed(self.messages):
            if message.startswith("// action:prompt_begin"):
                break
            if message.startswith(("// action:prompt_button ", "// action:prompt_footer_button ")):
                name, command, _ = message.split("|")
                if name.split(" ", 2)[2] == label:
                    return command
        self.fail("Missing button %r in %r" % (label, self.messages[-10:]))

    def tap(self, label):
        self.send(self.button(label))

    def test_purge_sweep_and_two_ruler_readings(self):
        self.tap("T2")
        self.assertFalse(self.moves)
        old = self.button("Run baseline trial")
        self.send(old)
        self.send(old)  # a second screen still had the original prompt
        self.assertEqual(self.moves, [(5, 24), (30, 24)])
        self.send(self.launch)  # dismiss and reopen the same step
        self.tap("Yes - run rate sweep")
        self.assertEqual([feed * self.extruder.filament_area / 60 for _, feed in self.moves[3:]],
                         [1, 5, 10, 15, 1, 15, 10, 5, 1])
        self.assertEqual(sum(length for length, _ in self.moves), 310)
        self.tap("Verify with filament marks")
        self.tap("Mark ready - run trial")
        self.tap("-0.1 mm")
        self.tap("Save 29.9 mm gap")
        self.tap("Mark ready - run trial")
        self.tap("+1 mm")
        self.tap("Save 31.0 mm gap")
        self.tap("Finish")
        self.assertEqual(self.moves[-2:], [(30, 24), (30, 240)])
        self.assertEqual(len(self.moves), 14)
        result = self.flow.get_status(0)["guided_check"]
        self.assertEqual(result["baseline_counts"], 30)
        self.assertEqual(len(result["rate_sweep"]["trials"]), 9)
        reference = result["rate_sweep"]["by_rate"][0]
        self.assertEqual(reference["nominal_rate_mm3_s"], 1)
        self.assertEqual(reference["percent_of_reference"], 100)
        self.assertEqual(reference["trials"], 3)
        self.assertEqual([round(row["travel_mm"], 1) for row in result["filament_marks"]], [30.1, 29.0])
        self.send(old)
        self.assertEqual(len(self.moves), 14)
        self.assertEqual(self.gcode.run_script_from_command.call_args_list[-1].args,
                         ("RESTORE_GCODE_STATE NAME=OC_ENCODER_FLOW MOVE=0",))

    def test_readiness_retry_and_changed_conditions(self):
        self.tap("T0")
        self.tap("Finish")
        self.send(self.launch)
        self.block_nozzle_z = True
        self.tap("T2")
        self.assertIn("// action:prompt_text T2 - Apply nozzle Z", self.messages)
        old_retry = self.button("Check again")
        self.tap("Back to controls")
        self.assertEqual(self.messages[-1], "// action:prompt_end")
        self.send(old_retry)
        self.send(self.launch)
        self.block_nozzle_z = False
        self.tap("Check again")
        self.active_print = True
        self.tap("Run baseline trial")
        self.active_print = False
        self.tap("Check again")
        self.hotend.update(target=230, temperature=230)
        self.tap("Run baseline trial")
        self.assertFalse(self.moves)
        self.tap("Check again")
        self.tap("Run baseline trial")
        self.tap("Poor purge - check setup")
        self.tap("Check again")
        self.assertEqual(len(self.moves), 2)
        self.tap("Finish")

    def test_counter_failure_and_recovery(self):
        self.count_loss[24] = 30
        self.tap("T2")
        self.tap("Run baseline trial")
        self.assertEqual(self.flow.run["state"], "failed")
        self.assertEqual(self.flow.run["trials"][0]["counts"], 0)
        self.tap("Check again")
        self.count_loss.clear()
        self.tap("Run baseline trial")
        self.tap("Yes - run rate sweep")
        self.assertEqual(self.flow.guide.result["mark_rate_mm_s"], 6)
        self.assertTrue(any("No tested rate" in message for message in self.messages))

    def test_interrupted_mark_check_keeps_reference(self):
        self.tap("T2")
        self.tap("Run baseline trial")
        self.tap("Yes - run rate sweep")
        self.tap("Verify with filament marks")
        self.tap("Mark ready - run trial")
        self.tap("Save 30.0 mm gap")
        self.hotend.update(target=200, temperature=200)
        self.tap("Mark ready - run trial")
        self.tap("Check again")
        self.hotend.update(target=220, temperature=220)
        self.tap("Check again")
        self.assertEqual(len(self.moves), 13)
        self.tap("Mark ready - run trial")
        self.tap("Save 30.0 mm gap")
        self.assertEqual(len(self.moves), 14)
        self.assertEqual([row["nominal_rate_mm3_s"] for row in self.flow.guide.result["filament_marks"]], [1, 10])

    def test_touchscreen_launcher_and_standalone_command(self):
        screen = configparser.ConfigParser()
        screen.read(ROOT / "grumpyscreen/extrusion-check.cfg")
        self.assertIn('macro "EXTRUSION_CHECK"', screen)
        self.tap("Finish")
        self.send("OC_FLOW_SWEEP TOOL=2 RATES=3 LENGTH=20 PRIME=0 REPEATS=1 MM_PER_COUNT=1")
        self.assertEqual(self.moves, [(20, 180)])
        self.assertEqual(self.flow.run["by_rate"][0]["estimated_delivery_percent"], 100)
        self.assertIsNone(self.flow.guide.result)

    def test_selected_length_controls_all_moves_marks_and_totals(self):
        self.extruder.max_e_dist = 80
        self.tap("T2")
        stale = self.button("Run baseline trial")
        for _ in range(4):
            self.tap("+10 mm")
        self.tap("-1 mm")
        self.send(stale)
        self.send(self.launch)
        self.assertEqual(self.moves, [])
        self.assertEqual(self.flow.get_status(0)["guided_check"]["length_mm"], 69)
        self.tap("Run baseline trial")
        self.assertTrue(any("9 trials of 69 mm plus prime use 626 mm" in msg for msg in self.messages))
        self.tap("Yes - run rate sweep")
        self.tap("Verify with filament marks")
        self.assertTrue(any("99 mm upstream" in msg for msg in self.messages))
        for _ in range(2):
            self.tap("Mark ready - run trial")
            self.tap("Save 30.0 mm gap")
        result = self.flow.get_status(0)["guided_check"]
        self.assertEqual(result["rate_sweep"]["length_mm"], 69)
        self.assertEqual([row["travel_mm"] for row in result["filament_marks"]], [69, 69])
        self.assertEqual([length for length, _ in self.moves], [5, 69, 5] + [69] * 11)
        self.tap("Finish")
        self.send(self.launch)
        self.tap("T2")
        self.assertEqual(self.flow.guide.result["length_mm"], 30)

    def test_length_limits_and_changed_setup(self):
        self.extruder.max_e_dist = 25.5
        self.extruder.max_e_accel = 1.5  # 6 mm/s needs strictly more than 24 mm
        self.tap("T2")
        self.assertEqual(self.flow.guide.result["length_mm"], 25)
        self.assertIn("// action:prompt_text Trial length 25 mm. Allowed range 25 to 25 mm.", self.messages)
        self.assertEqual([label for label, _ in self.flow.guide.page[2]], ["Run baseline trial"])
        self.extruder.max_e_dist = 24.9
        self.tap("Run baseline trial")
        self.assertFalse(self.moves)
        self.tap("Check again")
        self.assertTrue(any("No whole-mm trial length" in msg for msg in self.messages))

    def test_volumetric_targets_use_selected_tool_area(self):
        self.config.get.side_effect = {"guide_flow_rates_mm3_s": "5,10"}.get
        self.flow = EncoderFlow(self.config)
        self.send(self.launch)
        self.extruder.filament_area = 2.5
        self.tap("T2")
        self.assertTrue(any("5.00 mm³/s target" in msg for msg in self.messages))
        self.tap("Run baseline trial")
        self.tap("Yes - run rate sweep")
        self.assertTrue(any("10.00 mm³/s target" in msg for msg in self.messages))
        self.assertEqual([feed for _, feed in self.moves], [120, 120, 120, 120, 240, 120, 240, 120])
        self.tap("Finish")
        self.send(self.launch)
        self.tool = 1
        self.extruder.filament_area = 4
        self.tap("T1")
        self.tap("Run baseline trial")
        self.assertEqual(self.moves[-1], (30, 75))

    def test_legacy_rate_units_and_conflicting_settings(self):
        self.config.get.side_effect = {"guide_rates": "3,4,5"}.get
        self.flow = EncoderFlow(self.config)
        self.send(self.launch)
        self.extruder.filament_area = 3
        self.tap("T2")
        self.assertTrue(any("9.00 mm³/s target" in msg for msg in self.messages))
        self.tap("Run baseline trial")
        self.assertEqual(self.moves[-1], (30, 180))
        self.config.get.side_effect = {"guide_rates": "2,4", "guide_flow_rates_mm3_s": "5,10"}.get
        with self.assertRaisesRegex(ValueError, "Choose one"):
            EncoderFlow(self.config)

    def test_cold_unhomed_setup_uses_stock_sequence_once(self):
        self.tool = 1
        self.homed_axes = "xy"
        self.hotend.update(target=0., temperature=20., can_extrude=False)
        self.tap("T2")
        self.assertFalse(self.scripts)
        start = self.button("Prepare T2 at 215 C")
        self.send(start)
        self.send(start)
        self.assertEqual(self.scripts[:9], [
            "C5_HOME_FOR_PRINT", "M400", "AFC_SELECT_TOOL TOOL=extruder2", "M400",
            "C5_CHECK_LOAD_TOOL T=2", "C5_MOVE_TO_PURGE_BUCKET", "M400",
            "C5_AUTO_NOZZLE_Z T=2 HOTEND=215 BED=60 FIRST_LAYER_HEIGHT=0.20", "C5_VERIFY_NOZZLE_Z",
        ])
        self.assertIn("SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=215", self.scripts)
        self.assertEqual(self.moves, [])
        self.button("Run baseline trial")
        self.tap("Finish")
        self.assertEqual(self.hotend["target"], 0.)

    def test_prepared_axes_and_tool_skip_homing_and_pickup(self):
        self.changer.print_z_baseline[2] = None
        self.tap("T2")
        self.tap("Prepare T2 at 220 C")
        self.assertNotIn("C5_HOME_FOR_PRINT", self.scripts)
        self.assertFalse(any(cmd.startswith("AFC_SELECT_TOOL") for cmd in self.scripts))
        self.assertIn("C5_AUTO_NOZZLE_Z T=2 HOTEND=220 BED=60 FIRST_LAYER_HEIGHT=0.20", self.scripts)
        self.tap("Finish")
        self.assertEqual(self.hotend["target"], 220.)

    def test_setup_stops_for_print_sensor_and_failed_pickup(self):
        self.tool = 0
        self.tap("T2")
        self.active_print = True
        self.tap("Prepare T2 at 220 C")
        self.active_print = False
        self.sensor_error = "Dock sensors conflict"
        self.tap("Check again")
        self.assertFalse(self.scripts)
        self.sensor_error = None
        self.tap("Check again")
        self.pickup_ok = False
        self.tap("Prepare T2 at 220 C")
        self.assertEqual(self.scripts, ["AFC_SELECT_TOOL TOOL=extruder2", "M400", "C5_CHECK_LOAD_TOOL T=2"])
        self.button("Check again")

    def test_wait_interruption_restores_only_guides_own_target(self):
        self.hotend.update(target=0., temperature=20., can_extrude=False)
        self.tap("T2")
        self.printer.wait_while.side_effect = CommandError("Command interrupted")
        self.tap("Prepare T2 at 215 C")
        self.assertEqual(self.hotend["target"], 0.)
        self.tap("Check again")
        self.printer.wait_while.side_effect = self.wait_for_heat
        self.tap("Prepare T2 at 215 C")
        self.hotend["target"] = 180.
        self.tap("Finish")
        self.assertEqual(self.hotend["target"], 180.)

    def test_setup_requires_filament_and_a_material_target(self):
        self.afc["tool_start_status"] = False
        self.tap("T2")
        self.assertTrue(any("sensor is empty" in msg for msg in self.messages))
        self.afc.update(tool_start_status=True, load_temp=0.)
        self.hotend["target"] = 0.
        self.tap("Check again")
        self.assertTrue(any("material's extrusion temperature" in msg for msg in self.messages))
        self.assertFalse(self.scripts)

    def test_changed_plan_requires_new_confirmation_and_keeps_user_target(self):
        self.homed_axes = ""
        self.hotend.update(target=100., temperature=100.)
        self.tap("T2")
        old = self.button("Prepare T2 at 215 C")
        self.hotend["target"] = 230.
        self.send(old)
        self.assertFalse(self.scripts)
        self.tap("Prepare T2 at 230 C")
        self.tap("Finish")
        self.assertEqual(self.hotend["target"], 230.)

    def test_failed_home_never_moves_to_dock_or_heats(self):
        self.homed_axes = ""
        self.tap("T2")

        def failed_home(script):
            if script == "C5_HOME_FOR_PRINT":
                self.scripts.append(script)
            else:
                self.run_script(script)

        self.gcode.run_script_from_command.side_effect = failed_home
        self.tap("Prepare T2 at 220 C")
        self.assertEqual(self.scripts, ["C5_HOME_FOR_PRINT", "M400"])
        self.button("Check again")

    def test_finish_during_new_print_keeps_heater_target(self):
        self.hotend.update(target=0., temperature=20., can_extrude=False)
        self.tap("T2")
        self.tap("Prepare T2 at 215 C")
        self.active_print = True
        self.tap("Finish")
        self.assertEqual(self.hotend["target"], 215.)
