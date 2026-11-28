# OpenCreator Creator 5 Pro stock wheel feed-rate measurements.

import copy
import math
import statistics
import uuid
from functools import partial


TOOL_COUNT = 4
SETTLE_SECONDS = 0.5
TEMPERATURE_TOLERANCE = 5.0
GCODE_STATE = "OC_ENCODER_FLOW"
CREATOR5_COMMANDS = (
    "C5_CHECK_LOAD_TOOL", "C5_VERIFY_NOZZLE_Z", "C5_MOVE_TO_PURGE_BUCKET",
)


def _parse_rates(value, error, name="RATES", unit="filament mm/s"):
    try:
        rates = [round(float(item), 3) for item in value.split(",")]
    except (ValueError, OverflowError):
        raise error("%s must be a comma-separated list in %s" % (name, unit))
    if not 1 <= len(rates) <= 8 or any(
        not math.isfinite(rate) or rate <= 0 for rate in rates
    ):
        raise error("Specify one to eight positive values for %s in %s" % (name, unit))
    if len(set(rates)) != len(rates):
        raise error("%s must be distinct at 0.001 %s precision" % (name, unit))
    return sorted(rates)


def _trial_rates(rates, repeats):
    if len(rates) == 1:
        return rates * repeats
    reference, *test_rates = rates
    sequence = [reference]
    for _ in range(repeats):
        sequence.extend(test_rates)
        sequence.append(reference)
        test_rates.reverse()
    return sequence


def _summarize(trials, rates, length, scale, filament_area):
    reference = [row["counts"] for row in trials if row["rate_mm_s"] == rates[0]]
    reference_median = statistics.median(reference)
    by_rate = []
    for rate in rates:
        counts = [row["counts"] for row in trials if row["rate_mm_s"] == rate]
        median = statistics.median(counts)
        entry = {
            "rate_mm_s": rate,
            "nominal_rate_mm3_s": rate * filament_area,
            "trials": len(counts),
            "median_counts": median,
            "min_counts": min(counts),
            "max_counts": max(counts),
            "counts_per_commanded_mm": median / length,
            "one_count_percent": 100.0 / median,
            "percent_of_reference": (100.0 * median / reference_median
                                     if len(rates) > 1 else None),
        }
        if scale is not None:
            delivered = median * scale
            if not math.isfinite(100.0 * delivered / length):
                raise ValueError("MM_PER_COUNT produced a non-finite delivery estimate")
            entry["estimated_filament_mm"] = delivered
            entry["estimated_delivery_percent"] = 100.0 * delivered / length
        by_rate.append(entry)
    return by_rate


class EncoderFlow:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.run = None
        self.gcode.register_command(
            "OC_FLOW_WHEELS", self.cmd_wheels,
            desc="Read Creator 5 filament wheel counters (optional TOOL=0..3)",
        )
        self.gcode.register_command(
            "OC_FLOW_SWEEP", self.cmd_sweep,
            desc="Measure an already-hot, loaded tool at multiple filament feed rates",
        )
        self.guide = ExtrusionGuide(self, config)

    def _counts(self):
        counts = []
        for tool in range(TOOL_COUNT):
            wheel_name = "filament_motion_sensor fm_ex%d" % tool
            wheel = self.printer.lookup_object(wheel_name, None)
            count = getattr(wheel, "pulse_count", None)
            counts.append(count if type(count) is int and count >= 0 else None)
        return counts

    def get_status(self, eventtime):
        transitions = {"T%d" % tool: count for tool, count in enumerate(self._counts())}
        return {
            "transitions": transitions,
            "last_sweep": copy.deepcopy(self.run),
            "guided_check": copy.deepcopy(self.guide.result),
        }

    def cmd_wheels(self, gcmd):
        selected = gcmd.get_int("TOOL", None, minval=0, maxval=TOOL_COUNT - 1)
        counts = self._counts()
        for tool in range(TOOL_COUNT) if selected is None else (selected,):
            count = counts[tool]
            status = ("transitions=%d" % count if count is not None
                      else "wheel counter unavailable")
            gcmd.respond_info("T%d fm_ex%d: %s" % (tool, tool, status))

    def _run_gcode(self, command):
        self.gcode.run_script_from_command(command)

    def check_idle(self, gcmd):
        message, state = self.printer.get_state_message()
        if state != "ready":
            raise gcmd.error("Printer is not ready: %s" % message)
        if self.print_active():
            raise gcmd.error("Finish or cancel the print before running an encoder sweep")

    def print_active(self):
        now = self.reactor.monotonic()
        print_state = self.printer.lookup_object("print_stats").get_status(now)["state"]
        paused = self.printer.lookup_object("pause_resume").get_status(now)["is_paused"]
        sd_active = self.printer.lookup_object("virtual_sdcard").is_active()
        return print_state in ("printing", "paused") or paused or sd_active

    def check_filament(self, gcmd, tool):
        afc_tool = self.printer.lookup_object("AFC_extruder extruder%d" % tool, None)
        if afc_tool is None:
            return {}
        status = afc_tool.get_status(self.reactor.monotonic())
        if not status.get("tool_start_status"):
            raise gcmd.error("Load filament in T%d. Its AFC tool-start sensor is empty." % tool)
        return status

    def _ready_hotend(self, gcmd, tool):
        self.check_idle(gcmd)
        self._run_gcode("C5_CHECK_LOAD_TOOL T=%d" % tool)
        extruder = self.printer.lookup_object("toolhead").get_extruder()
        status = extruder.get_status(self.reactor.monotonic())
        if not status["can_extrude"] or status["target"] <= 0:
            raise gcmd.error("Preheat the loaded T%d hotend to its material temperature" % tool)
        if abs(status["temperature"] - status["target"]) > TEMPERATURE_TOLERANCE:
            raise gcmd.error("Wait for T%d to stabilize within %.0f C of its target"
                             % (tool, TEMPERATURE_TOLERANCE))
        self.check_filament(gcmd, tool)
        return extruder, status

    def _settle(self):
        self._run_gcode("M400")
        self.reactor.pause(self.reactor.monotonic() + SETTLE_SECONDS)

    def _measure(self, gcmd, tool, rate, length):
        _, hotend = self._ready_hotend(gcmd, tool)
        before = self._counts()
        self.reactor.pause(self.reactor.monotonic() + SETTLE_SECONDS)
        if before != self._counts():
            raise gcmd.error("Wheel counters changed at rest; check for filament movement or late reports")
        self._run_gcode("G1 E%.3f F%.3f" % (length, 60.0 * rate))
        self._settle()
        after = self._counts()
        deltas = [
            end - start if start is not None and end is not None else None
            for start, end in zip(before, after)
        ]
        trial = {
            "rate_mm_s": rate,
            "nominal_rate_mm3_s": rate * self.run["filament_area_mm2"],
            "counts": deltas[tool],
            "wheel_deltas": deltas,
            "hotend_c": hotend["temperature"],
            "target_c": hotend["target"],
        }
        self.run["trials"].append(trial)
        other_tools = [delta for index, delta in enumerate(deltas) if index != tool]
        if any(delta not in (None, 0) for delta in other_tools):
            raise gcmd.error("Another tool's wheel moved during the T%d trial" % tool)
        if deltas[tool] is None or deltas[tool] <= 0:
            raise gcmd.error("T%d wheel showed no usable forward-test counts at %.3g mm³/s target flow"
                             % (tool, trial["nominal_rate_mm3_s"]))
        _, final_hotend = self._ready_hotend(gcmd, tool)
        trial["hotend_end_c"] = final_hotend["temperature"]
        gcmd.respond_info("T%d target %.2f mm³/s (%.3f filament mm/s): %d transitions"
                          % (tool, trial["nominal_rate_mm3_s"], rate, deltas[tool]))

    def cmd_sweep(self, gcmd):
        options = {"TOOL", "RATES", "LENGTH", "REPEATS", "PRIME", "MM_PER_COUNT"}
        unknown = gcmd.get_command_parameters().keys() - options
        if unknown:
            raise gcmd.error("Unknown sweep parameter: %s" % ", ".join(sorted(unknown)))
        tool = gcmd.get_int("TOOL", minval=0, maxval=TOOL_COUNT - 1)
        rates = _parse_rates(gcmd.get("RATES"), gcmd.error)
        length = round(gcmd.get_float("LENGTH", 40.0, minval=0.001), 3)
        repeats = gcmd.get_int("REPEATS", 2, minval=1, maxval=5)
        prime = round(gcmd.get_float("PRIME", 5.0, minval=0.0), 3)
        scale = gcmd.get_float("MM_PER_COUNT", None, above=0.0)
        if not all(math.isfinite(value) for value in (length, prime, scale or 0.0)):
            raise gcmd.error("LENGTH, PRIME and MM_PER_COUNT must be finite")
        self.run_sweep(gcmd, tool, rates, length, repeats, prime, scale)

    def check_hardware(self, gcmd, tool):
        if self._counts()[tool] is None:
            raise gcmd.error("T%d wheel counter unavailable; run OC_FLOW_WHEELS" % tool)
        commands = self.gcode.get_status(self.reactor.monotonic())["commands"]
        if any(command not in commands for command in CREATOR5_COMMANDS):
            raise gcmd.error("This Kalico build lacks the required Creator 5 tool and purge commands")
        toolchanger = self.printer.lookup_object("creator5_toolchanger")
        if getattr(toolchanger, "rotation_pending", None) is not None:
            raise gcmd.error("Finish the OpenCreator extruder rotation calibration first")
        return toolchanger

    def check_tool(self, gcmd, tool):
        self.check_hardware(gcmd, tool)
        extruder, hotend = self._ready_hotend(gcmd, tool)
        self._run_gcode("C5_VERIFY_NOZZLE_Z")
        return extruder, hotend

    def trial_length_limits(self, gcmd, extruder, fastest, prime):
        if prime > extruder.max_e_dist:
            raise gcmd.error("PRIME exceeds the active tool's %.3f mm E-only limit" % extruder.max_e_dist)
        if fastest > extruder.max_e_velocity:
            raise gcmd.error("Target flow exceeds the active tool's %.2f mm³/s E-only limit "
                             "(%.3f filament mm/s)" % (extruder.max_e_velocity * extruder.filament_area,
                                                        extruder.max_e_velocity))
        toolhead = self.printer.lookup_object("toolhead")
        motion = toolhead.get_status(self.reactor.monotonic())
        cruise_accel = motion["max_accel"] * (1.0 - motion["minimum_cruise_ratio"])
        accel = min(cruise_accel, extruder.max_e_accel)
        if accel <= 0:
            raise gcmd.error("The active motion limits leave no cruise segment")
        # A cruise segment requires a length strictly above this lower bound.
        return fastest ** 2 / accel, extruder.max_e_dist

    def check_ready(self, gcmd, tool, fastest, length, prime):
        extruder, hotend = self.check_tool(gcmd, tool)
        minimum, maximum = self.trial_length_limits(gcmd, extruder, fastest, prime)
        if length > maximum:
            raise gcmd.error("LENGTH exceeds the active tool's %.3f mm E-only limit" % maximum)
        if length <= minimum:
            raise gcmd.error("Increase LENGTH so the fastest trial has a cruise segment")
        return extruder, hotend

    def run_sweep(self, gcmd, tool, rates, length, repeats, prime, scale=None,
                  expected_target=None):
        if self.run is not None and self.run["state"] == "running":
            raise gcmd.error("An encoder sweep is already running")
        extruder, hotend = self.check_ready(gcmd, tool, rates[-1], length, prime)
        if expected_target is not None and hotend["target"] != expected_target:
            raise gcmd.error("Hotend target changed from %g C to %g C."
                             % (expected_target, hotend["target"]))
        sequence = _trial_rates(rates, repeats)
        area = extruder.filament_area
        self.run = {
            "state": "running",
            "tool": tool,
            "started_at_eventtime": self.reactor.monotonic(),
            "length_mm": length,
            "prime_mm": prime,
            "mm_per_count": scale,
            "filament_area_mm2": area,
            "reference_rate_mm_s": rates[0] if len(rates) > 1 else None,
            "planned_rates_mm_s": sequence,
            "trials": [],
            "by_rate": [],
        }
        gcmd.respond_info("T%d encoder sweep: %d trials, %.1f mm total commanded filament"
                          % (tool, len(sequence), length * len(sequence) + prime))
        try:
            self._run_gcode("SAVE_GCODE_STATE NAME=" + GCODE_STATE)
            try:
                self._run_gcode("M83\nM220 S100\nM221 S100")
                self._run_gcode("C5_MOVE_TO_PURGE_BUCKET")
                self._settle()
                if prime:
                    self._ready_hotend(gcmd, tool)
                    self._run_gcode("G1 E%.3f F%.3f" % (prime, 60.0 * rates[0]))
                    self._settle()
                for rate in sequence:
                    self._measure(gcmd, tool, rate, length)
            finally:
                if self.printer.get_state_message()[1] == "ready":
                    self._run_gcode("RESTORE_GCODE_STATE NAME=" + GCODE_STATE + " MOVE=0")
            try:
                self.run["by_rate"] = _summarize(self.run["trials"], rates, length, scale, area)
            except ValueError as exc:
                raise gcmd.error(str(exc)) from exc
            self.run["state"] = "complete"
        except Exception as exc:
            self.run["state"] = "failed"
            self.run["error"] = str(exc)
            raise

        for row in self.run["by_rate"]:
            message = "%.2f mm³/s target (%.3f filament mm/s): %.1f counts [range %d–%d]" % (
                row["nominal_rate_mm3_s"], row["rate_mm_s"], row["median_counts"],
                row["min_counts"], row["max_counts"],
            )
            if row["percent_of_reference"] is not None:
                message += ", %.1f%% of slow reference" % row["percent_of_reference"]
            if scale is not None:
                message += ", %.1f%% estimated filament delivery" % row["estimated_delivery_percent"]
            gcmd.respond_info(message)
        return self.run


class ExtrusionGuide:
    prime = 5
    repeats = 2

    def __init__(self, flow, config):
        self.flow = flow
        feed_rates = config.get("guide_rates", None)
        flow_rates = config.get("guide_flow_rates_mm3_s", None)
        if feed_rates is not None and flow_rates is not None:
            raise config.error("Choose one of guide_rates and guide_flow_rates_mm3_s")
        self.use_volumetric_rates = feed_rates is None
        if self.use_volumetric_rates:
            targets = "1,5,10,15" if flow_rates is None else flow_rates
            self.configured_rates = _parse_rates(targets, config.error, "guide_flow_rates_mm3_s", "mm³/s")
        else:
            self.configured_rates = _parse_rates(feed_rates, config.error, "guide_rates")
        if len(self.configured_rates) < 2:
            raise config.error("The guide needs a slow reference and at least one test rate")
        self.page = None
        self.token = None
        self.result = None
        self.heater_change = None
        flow.gcode.register_command("_OC_FLOW_GUIDE", self.open)
        flow.gcode.register_command("_OC_FLOW_CHOICE", self.choose)

    def _show(self, title, lines, buttons=(), finish=True):
        self.token = uuid.uuid4().hex
        self.page = (title, lines, buttons, finish)
        self._display()

    def _display(self):
        title, lines, buttons, finish = self.page
        send = self.flow.gcode.respond_raw
        send("// action:prompt_begin Extrusion check - " + title)
        for line in lines:
            send("// action:prompt_text " + " ".join(line.splitlines()))
        for index, (label, _) in enumerate(buttons):
            send("// action:prompt_button %s|_OC_FLOW_CHOICE PAGE=%s N=%d|primary"
                 % (label, self.token, index))
        if finish:
            send("// action:prompt_footer_button Finish|_OC_FLOW_CHOICE PAGE=%s N=%d|secondary"
                 % (self.token, len(buttons)))
        send("// action:prompt_show")

    def open(self, gcmd):
        if self.page is not None:
            self._display()
            return
        self._show("Select tool", [
            "Choose a loaded tool. The guide checks its setup before offering any motion.",
        ], [("T%d" % tool, partial(self._select, tool=tool)) for tool in range(TOOL_COUNT)])

    def choose(self, gcmd):
        # Moonraker broadcasts prompts to every client. Consume each choice once,
        # before a readiness check or a move can yield to the reactor.
        if self.page is None or gcmd.get("PAGE", "").lower() != self.token:
            gcmd.respond_info("That extrusion check page has expired. Reopen EXTRUSION_CHECK.")
            return
        _, _, buttons, finish = self.page
        index = gcmd.get_int("N", minval=0)
        if index >= len(buttons) + int(finish):
            raise gcmd.error("Invalid extrusion check choice")
        self.token = None
        self.flow.gcode.respond_raw("// action:prompt_end")
        if index == len(buttons):
            self.page = None
            self._restore_heat()
            return
        try:
            buttons[index][1](gcmd)
        except self.flow.printer.command_error as exc:
            self._restore_heat()
            if self.result["rate_sweep"] is None:
                instruction = "Correct the issue and recheck before starting a new baseline trial."
                retry = self._review_setup
            else:
                instruction = "Correct the issue and restore the sweep target of %g C." % self.result["target_c"]
                retry = self._check_mark_setup
            self._show("Check setup", [
                "T%d - %s" % (self.result["tool"], exc),
                instruction,
            ], [("Check again", retry), ("Back to controls", self._hide)])
        except Exception:
            self.page = None
            self._restore_heat()
            raise

    def _hide(self, gcmd):
        # choose() closed this prompt. Keep its contents for the launcher and
        # invalidate any buttons still visible on another screen.
        self.token = uuid.uuid4().hex

    def _select(self, gcmd, tool):
        self.result = {"tool": tool, "length_mm": 30, "rate_sweep": None, "filament_marks": []}
        self._review_setup(gcmd)

    def _setup_state(self, gcmd):
        tool = self.result["tool"]
        self.flow.check_idle(gcmd)
        if self.flow.run is not None and self.flow.run["state"] == "running":
            raise gcmd.error("Wait for the current encoder sweep to finish")
        changer = self.flow.check_hardware(gcmd, tool)
        now = self.flow.reactor.monotonic()
        status = changer.get_status(now)
        if status["busy"] or status["sensor_error"]:
            raise gcmd.error(status["sensor_error"] or "Wait for the toolchanger to finish moving")
        head = self.flow.printer.lookup_object("toolhead").get_status(now)
        heater_name = "extruder" if tool == 0 else "extruder%d" % tool
        extruder = self.flow.printer.lookup_object(heater_name)
        hotend = extruder.get_status(now)
        filament = self.flow.check_filament(gcmd, tool)
        # Use the selected head's target or its AFC material setting. A cold
        # head with unknown material needs an operator-supplied target.
        heater = extruder.get_heater()
        minimum = max(150., heater.min_extrude_temp)
        target = hotend["target"]
        if target < minimum:
            # OpenCreator uses 150..320 C for AFC material load presets.
            target = filament.get("load_temp")
            if not isinstance(target, (int, float)) or target > 320.:
                target = 0.
        if not minimum <= target <= heater.max_temp:
            raise gcmd.error("Set T%d to its material's extrusion temperature, then check again." % tool)
        return {
            "name": heater_name, "target": target, "original": hotend["target"],
            "hot": hotend["can_extrude"] and abs(hotend["temperature"] - target) <= TEMPERATURE_TOLERANCE,
            "homed": all(axis in head["homed_axes"] for axis in "xyz"),
            "mounted": status["active_tool"] == tool and head["extruder"] == heater_name,
            "has_z": changer.print_z_baseline[tool] is not None,
        }

    def _review_setup(self, gcmd):
        state = self._setup_state(gcmd)
        if state["homed"] and state["mounted"] and state["has_z"]:
            # A changed, previously applied offset is a fault. Let OpenCreator
            # report it instead of overwriting it during automatic preparation.
            if state["hot"] and state["original"] == state["target"]:
                self._prepare(gcmd)
                return
            self.flow._run_gcode("C5_VERIFY_NOZZLE_Z")
        tool = self.result["tool"]
        commands = self.flow.gcode.get_status(self.flow.reactor.monotonic())["commands"]
        required = ["C5_AUTO_NOZZLE_Z", "C5_HOME_FOR_PRINT", "AFC_SELECT_TOOL", "SET_HEATER_TEMPERATURE"]
        missing = [name for name in required if name not in commands]
        if missing:
            raise gcmd.error("Automatic setup requires " + ", ".join(missing))
        steps = []
        if not state["homed"]:
            steps.append("Home XYZ using OpenCreator's head recovery sequence.")
        if not state["mounted"] or not state["homed"]:
            steps.append("Pick up T%d using the toolchanger's bed clearance." % tool)
        steps.extend([
            "Park at the purge bucket, check nozzle Z and bring T%d to %g C." % (tool, state["target"]),
            "Confirm the material temperature. Fit an empty build plate and clear the docks and bucket.",
        ])
        self._show("Prepare T%d" % tool, steps, [
            ("Prepare T%d at %g C" % (tool, state["target"]), partial(self._prepare_machine, reviewed=state)),
            ("Back to controls", self._hide),
        ])

    def _prepare_machine(self, gcmd, reviewed):
        tool = self.result["tool"]
        state = self._setup_state(gcmd)
        if any(state[key] != reviewed[key] for key in ("target", "original", "homed", "mounted", "has_z")):
            self._review_setup(gcmd)
            return
        self._show("Preparing T%d" % tool, ["Wait for tool setup and temperature to settle."], finish=False)
        run = self.flow._run_gcode
        if not state["homed"]:
            run("C5_HOME_FOR_PRINT")
            run("M400")
            state = self._setup_state(gcmd)
            if not state["homed"]:
                raise gcmd.error("OpenCreator did not confirm XYZ homing")
            if state["target"] != reviewed["target"] or state["original"] != reviewed["original"]:
                raise gcmd.error("The nozzle target changed during homing. Review it and check again.")
        if not state["mounted"]:
            run("AFC_SELECT_TOOL TOOL=" + state["name"])
            run("M400")
        run("C5_CHECK_LOAD_TOOL T=%d" % tool)
        self.flow.check_idle(gcmd)
        self.flow.check_filament(gcmd, tool)
        changer = self.flow.printer.lookup_object("creator5_toolchanger")
        has_z = changer.print_z_baseline[tool] is not None
        if has_z:
            run("C5_VERIFY_NOZZLE_Z")
        # The native route establishes safe machine Z before any XY travel.
        # C5_LOWER_BED is the print-end parking move, not toolchange clearance.
        run("C5_MOVE_TO_PURGE_BUCKET")
        run("M400")
        target = reviewed["target"]
        now = self.flow.reactor.monotonic()
        extruder = self.flow.printer.lookup_object(state["name"])
        actual = extruder.get_status(now)["target"]
        if actual != reviewed["original"]:
            raise gcmd.error("The nozzle target changed during preparation. Review it and check again.")
        if not has_z or reviewed["original"] != target:
            bed = self.flow.printer.lookup_object("heater_bed").get_status(now)["target"]
            run("C5_AUTO_NOZZLE_Z T=%d HOTEND=%g BED=%g FIRST_LAYER_HEIGHT=0.20" % (tool, target, bed))
        run("C5_VERIFY_NOZZLE_Z")
        self.flow.check_idle(gcmd)
        if extruder.get_status(self.flow.reactor.monotonic())["target"] != actual:
            raise gcmd.error("The nozzle target changed during preparation. Review it and check again.")
        if actual != target:
            self.heater_change = (state["name"], actual, target)
            run("SET_HEATER_TEMPERATURE HEATER=%s TARGET=%g" % (state["name"], target))

        def waiting_for_heat(eventtime):
            self.flow.check_idle(gcmd)
            hotend = extruder.get_status(eventtime)
            if hotend["target"] != target:
                raise gcmd.error("Nozzle target changed during the temperature wait")
            return abs(hotend["temperature"] - target) > TEMPERATURE_TOLERANCE

        self.flow.printer.wait_while(waiting_for_heat)
        self._prepare(gcmd)

    def _restore_heat(self):
        if self.heater_change is None:
            return
        name, previous, applied = self.heater_change
        self.heater_change = None
        if self.flow.printer.get_state_message()[1] == "ready" and not self.flow.print_active():
            now = self.flow.reactor.monotonic()
            extruder = self.flow.printer.lookup_object(name)
            if extruder.get_status(now)["target"] == applied:
                self.flow._run_gcode("SET_HEATER_TEMPERATURE HEATER=%s TARGET=%g" % (name, previous))

    @property
    def length(self):
        return self.result["length_mm"]

    @property
    def mark_distance(self):
        return self.length + 30

    def _flow_label(self, rate):
        nominal = rate * self.result["filament_area_mm2"]
        return ("%.2f" % nominal if nominal >= 0.1 else "%.3g" % nominal) + " mm³/s"

    def _prepare(self, gcmd, length=None):
        tool = self.result["tool"]
        extruder, hotend = self.flow.check_tool(gcmd, tool)
        area = extruder.filament_area
        self.rates = ([rate / area for rate in self.configured_rates]
                      if self.use_volumetric_rates else self.configured_rates)
        minimum, maximum = self.flow.trial_length_limits(gcmd, extruder, self.rates[-1], self.prime)
        shortest, longest = math.floor(minimum) + 1, math.floor(maximum)
        if shortest > longest:
            raise gcmd.error("No whole-mm trial length fits the tool limits at these target rates")
        length = min(max(self.length if length is None else length, shortest), longest)
        self.result.pop("baseline_counts", None)
        self.result.update(length_mm=length, filament_area_mm2=area, target_c=hotend["target"])
        buttons = [("Run baseline trial", self._baseline)]
        for delta in (-10, -1, 1, 10):
            if shortest <= length + delta <= longest:
                buttons.append(("%+d mm" % delta, partial(self._prepare, length=length + delta)))
        self._show("Choose trial length", [
            "T%d at %.1f C (target %g C)." % (tool, hotend["temperature"], hotend["target"]),
            "Trial length %d mm. Allowed range %d to %d mm." % (length, shortest, longest),
            "Clear the bucket. Watch the %d mm prime and %d mm baseline at %s target flow."
            % (self.prime, length, self._flow_label(self.rates[0])),
        ], buttons)

    def _run(self, gcmd, rates, repeats, prime):
        self._show("Running", [
            "T%d is moving to the bucket and extruding. Watch the purge." % self.result["tool"],
        ], finish=False)
        return self.flow.run_sweep(gcmd, self.result["tool"], rates, self.length,
                                   repeats, prime, expected_target=self.result["target_c"])

    def _baseline(self, gcmd):
        run = self._run(gcmd, self.rates[:1], 1, self.prime)
        counts = run["trials"][0]["counts"]
        self.result.update(baseline_counts=counts, rate_sweep=None, filament_marks=[])
        sequence = _trial_rates(self.rates, self.repeats)
        self._show("Inspect purge", [
            "T%d: %d wheel counts. Did filament purge normally?" % (run["tool"], counts),
            "%d trials of %d mm plus prime use %d mm. Target flows are %s."
            % (len(sequence), self.length, len(sequence) * self.length + self.prime,
               ", ".join(self._flow_label(rate) for rate in self.rates)),
            "Continue only if these flows suit this material.",
        ], [("Yes - run rate sweep", self._sweep), ("Poor purge - check setup", self._poor_purge)])

    def _poor_purge(self, gcmd):
        self._show("Inspect feed path", [
            "Check the loaded filament, nozzle and material temperature, then repeat the baseline trial.",
        ], [("Check again", self._review_setup), ("Back to controls", self._hide)])

    def _sweep(self, gcmd):
        run = self._run(gcmd, self.rates, self.repeats, self.prime)
        self.result["rate_sweep"] = run
        reference, *faster = run["by_rate"]
        suspect = next((row for row in faster
                        if reference["min_counts"] - row["max_counts"] >= 2), None)
        self.result["mark_rate_mm_s"] = (suspect or faster[-1])["rate_mm_s"]
        lines = [
            "%s target, %.1f%% of slow, %.1f counts (%d-%d)."
            % (self._flow_label(row["rate_mm_s"]), row["percent_of_reference"], row["median_counts"],
               row["min_counts"], row["max_counts"])
            for row in run["by_rate"]
        ]
        if suspect:
            lines.append("At %s both repeats fell at least two counts below every slow trial."
                         % self._flow_label(suspect["rate_mm_s"]))
        else:
            lines.append("No tested rate met the repeatable-drop threshold.")
        lines.append("When finished, use the printer controls to cool and dock.")
        self._show("Wheel results", lines, [("Verify with filament marks", self._start_marks)])

    def _start_marks(self, gcmd):
        self.result["filament_marks"] = []
        self._mark_prompt(gcmd)

    def _mark_rate(self):
        return self.result["mark_rate_mm_s"] if self.result["filament_marks"] else self.rates[0]

    def _check_mark_setup(self, gcmd):
        _, hotend = self.flow.check_ready(gcmd, self.result["tool"], self._mark_rate(), self.length, 0)
        if hotend["target"] != self.result["target_c"]:
            raise gcmd.error("Mark trials require the same target as the rate sweep")
        self._mark_prompt(gcmd)

    def _mark_prompt(self, gcmd):
        self._show("Mark filament", [
            "Mark T%d filament %d mm upstream of a fixed reference. Use a fresh mark for each trial."
            % (self.result["tool"], self.mark_distance),
            "Clear the bucket. This trial commands %d mm at %s target flow, with zero prime."
            % (self.length, self._flow_label(self._mark_rate())),
        ], [("Mark ready - run trial", self._marked_trial)])

    def _marked_trial(self, gcmd):
        rate = self._mark_rate()
        run = self._run(gcmd, [rate], 1, 0)
        counts = run["trials"][0]["counts"]
        self._enter_gap(gcmd, rate, counts, (self.mark_distance - self.length) * 10)

    def _enter_gap(self, gcmd, rate, counts, tenths):
        # Integer tenths keep repeated adjustments exact on button-only clients.
        buttons = [
            (label, partial(self._enter_gap, rate=rate, counts=counts, tenths=tenths + delta))
            for label, delta in (("-1 mm", -10), ("-0.1 mm", -1), ("+0.1 mm", 1), ("+1 mm", 10))
            if 0 <= tenths + delta <= self.mark_distance * 10
        ]
        gap = tenths / 10.
        buttons.append(("Save %.1f mm gap" % gap,
                        partial(self._save_mark, rate=rate, counts=counts, gap=gap)))
        self._show("Measure remaining gap", [
            "Measure from the fixed point to the mark. Adjust the value to your ruler reading.",
            "Remaining gap %.1f mm" % gap,
        ], buttons)

    def _save_mark(self, gcmd, rate, counts, gap):
        marks = self.result["filament_marks"]
        marks.append({"rate_mm_s": rate, "nominal_rate_mm3_s": rate * self.result["filament_area_mm2"],
                      "counts": counts, "gap_mm": gap,
                      "travel_mm": round(self.mark_distance - gap, 1)})
        if len(marks) == 1:
            self._mark_prompt(gcmd)
            return
        slow, fast = marks
        self._show("Measured filament travel", [
            "%s target, %.1f mm travel (%d counts)."
            % (self._flow_label(row["rate_mm_s"]), row["travel_mm"], row["counts"])
            for row in marks
        ] + [
            "Fast minus slow: %+.1f mm. Compare the difference with your ruler precision."
            % (fast["travel_mm"] - slow["travel_mm"]),
            "These readings measure upstream feed. Verify nozzle output before adjusting slicer flow.",
            "When finished, use the printer controls to cool and dock.",
        ])


def load_config(config):
    return EncoderFlow(config)
