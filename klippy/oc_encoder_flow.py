# OpenCreator Creator 5 Pro stock wheel feed-rate measurements.

import copy
import math
import statistics


TOOL_COUNT = 4
SETTLE_SECONDS = 0.5
TEMPERATURE_TOLERANCE = 5.0
GCODE_STATE = "OC_ENCODER_FLOW"
CREATOR5_COMMANDS = (
    "C5_CHECK_LOAD_TOOL", "C5_VERIFY_NOZZLE_Z", "C5_MOVE_TO_PURGE_BUCKET",
)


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
        }

    def cmd_wheels(self, gcmd):
        selected = gcmd.get_int("TOOL", None, minval=0, maxval=TOOL_COUNT - 1)
        counts = self._counts()
        for tool in range(TOOL_COUNT) if selected is None else (selected,):
            count = counts[tool]
            status = ("transitions=%d" % count if count is not None
                      else "wheel counter unavailable")
            gcmd.respond_info("T%d fm_ex%d: %s" % (tool, tool, status))

    def _rates(self, gcmd):
        values = gcmd.get("RATES").split(",")
        try:
            rates = [round(float(value), 3) for value in values]
        except (ValueError, OverflowError):
            raise gcmd.error("RATES must be a comma-separated list in filament mm/s")
        if not 1 <= len(rates) <= 8 or any(
            not math.isfinite(rate) or rate <= 0 for rate in rates
        ):
            raise gcmd.error("Specify one to eight positive RATES in filament mm/s")
        if len(set(rates)) != len(rates):
            raise gcmd.error("RATES must be distinct at 0.001 mm/s precision")
        return sorted(rates)

    def _run_gcode(self, command):
        self.gcode.run_script_from_command(command)

    def _ready_hotend(self, gcmd, tool):
        message, state = self.printer.get_state_message()
        if state != "ready":
            raise gcmd.error("Printer is not ready: %s" % message)
        now = self.reactor.monotonic()
        print_state = self.printer.lookup_object("print_stats").get_status(now)["state"]
        paused = self.printer.lookup_object("pause_resume").get_status(now)["is_paused"]
        sd_active = self.printer.lookup_object("virtual_sdcard").is_active()
        if print_state in ("printing", "paused") or paused or sd_active:
            raise gcmd.error("Finish or cancel the print before running an encoder sweep")
        self._run_gcode("C5_CHECK_LOAD_TOOL T=%d" % tool)
        extruder = self.printer.lookup_object("toolhead").get_extruder()
        status = extruder.get_status(now)
        if not status["can_extrude"] or status["target"] <= 0:
            raise gcmd.error("Preheat the loaded T%d hotend to its material temperature" % tool)
        if abs(status["temperature"] - status["target"]) > TEMPERATURE_TOLERANCE:
            raise gcmd.error("Wait for T%d to stabilize within %.0f C of its target"
                             % (tool, TEMPERATURE_TOLERANCE))
        afc_tool = self.printer.lookup_object("AFC_extruder extruder%d" % tool, None)
        if afc_tool is not None and not afc_tool.get_status(now).get("tool_start_status"):
            raise gcmd.error("T%d filament is absent at the AFC tool-start sensor" % tool)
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
            raise gcmd.error("T%d wheel showed no usable forward-test counts at %.3f mm/s" % (tool, rate))
        _, final_hotend = self._ready_hotend(gcmd, tool)
        trial["hotend_end_c"] = final_hotend["temperature"]
        gcmd.respond_info("T%d %.3f mm/s: %d transitions" % (tool, rate, deltas[tool]))

    def cmd_sweep(self, gcmd):
        if self.run is not None and self.run["state"] == "running":
            raise gcmd.error("An encoder sweep is already running")
        options = {"TOOL", "RATES", "LENGTH", "REPEATS", "PRIME", "MM_PER_COUNT"}
        unknown = gcmd.get_command_parameters().keys() - options
        if unknown:
            raise gcmd.error("Unknown sweep parameter: %s" % ", ".join(sorted(unknown)))
        tool = gcmd.get_int("TOOL", minval=0, maxval=TOOL_COUNT - 1)
        rates = self._rates(gcmd)
        length = round(gcmd.get_float("LENGTH", 40.0, minval=0.001), 3)
        repeats = gcmd.get_int("REPEATS", 2, minval=1, maxval=5)
        prime = round(gcmd.get_float("PRIME", 5.0, minval=0.0), 3)
        scale = gcmd.get_float("MM_PER_COUNT", None, above=0.0)
        if not all(math.isfinite(value) for value in (length, prime, scale or 0.0)):
            raise gcmd.error("LENGTH, PRIME and MM_PER_COUNT must be finite")

        if self._counts()[tool] is None:
            raise gcmd.error("T%d wheel counter unavailable; run OC_FLOW_WHEELS" % tool)
        commands = self.gcode.get_status(self.reactor.monotonic())["commands"]
        if any(command not in commands for command in CREATOR5_COMMANDS):
            raise gcmd.error("This Kalico build lacks the required Creator 5 tool and purge commands")
        toolchanger = self.printer.lookup_object("creator5_toolchanger")
        if getattr(toolchanger, "rotation_pending", None) is not None:
            raise gcmd.error("Finish the OpenCreator extruder rotation calibration first")
        extruder, _ = self._ready_hotend(gcmd, tool)
        if max(length, prime) > extruder.max_e_dist:
            raise gcmd.error("LENGTH and PRIME must fit the active tool's %.3f mm E-only limit"
                             % extruder.max_e_dist)
        if rates[-1] > extruder.max_e_velocity:
            raise gcmd.error("RATES exceed the active tool's %.3f mm/s E-only limit"
                             % extruder.max_e_velocity)
        toolhead = self.printer.lookup_object("toolhead")
        motion = toolhead.get_status(self.reactor.monotonic())
        cruise_accel = motion["max_accel"] * (1.0 - motion["minimum_cruise_ratio"])
        if rates[-1] ** 2 >= length * min(cruise_accel, extruder.max_e_accel):
            raise gcmd.error("Increase LENGTH so the fastest trial has a cruise segment")
        self._run_gcode("C5_VERIFY_NOZZLE_Z")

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
            message = "%.3f mm/s (%.2f mm³/s nominal): %.1f counts [range %d–%d]" % (
                row["rate_mm_s"], row["nominal_rate_mm3_s"], row["median_counts"],
                row["min_counts"], row["max_counts"],
            )
            if row["percent_of_reference"] is not None:
                message += ", %.1f%% of slow reference" % row["percent_of_reference"]
            if scale is not None:
                message += ", %.1f%% estimated filament delivery" % row["estimated_delivery_percent"]
            gcmd.respond_info(message)


def load_config(config):
    return EncoderFlow(config)
