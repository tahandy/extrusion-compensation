# OpenCreator Extrusion Compensation

Version 0.4.0 targets Creator 5 Pro with OpenCreator/Kalico running on the tunnel SBC. It measures forward filament delivery through the stock `fm_ex0`–`fm_ex3` wheels during hot, E-only extrusions. Each count is a delivered electrical state transition. The wheel measures filament travel upstream of the nozzle. The guide can prepare the selected tool and reports delivery relative to the slow reference.

## Plugin layout

| Path | Role |
| --- | --- |
| `opencreator-plugin.json` | Root manifest for the `extrusion-compensation` plugin on a Creator 5 Pro SBC install. |
| `klippy/oc_encoder_flow.py` | Klippy module that registers the G-code commands and exposes the `oc_encoder_flow` status object. |
| `config/extrusion-compensation.cfg` | Klipper config containing `[oc_encoder_flow]`, which loads the module. |
| `grumpyscreen/extrusion-check.cfg` | Launcher entry for the printer's touchscreen configuration. |

`oc-plugin` links the module under `klippy/plugins/` on Kalico and includes the config as `plugins/extrusion-compensation.cfg` alongside `printer.cfg`. Moonraker queries the Klipper status object through its existing printer object API.

## Install on the Orange Pi

Run `oc-plugin` **on the Orange Pi** as the user who runs Klipper. If the command is absent, use the official manager from `opencreator-fs`.

```bash
git clone --depth 1 https://github.com/FlashForge-C5-Modding-Group/opencreator-fs.git \
  "$HOME/opencreator-fs-plugin-manager"
oc-plugin() {
  python3 "$HOME/opencreator-fs-plugin-manager/fs/usr/data/opencreator/plugin-manager/oc_plugin.py" "$@"
}
```

The manager defaults to `~/klipper` and `~/printer_data/config`. For a custom installation, get the actual `klipper_path` and `config_file` using `curl -fsS http://127.0.0.1:7125/printer/info`, then set `OC_KLIPPER_DIR` and `OC_CONFIG_DIR` to the checkout and the active config's parent directory.

If the development build is already installed under the old ID, run `oc-plugin remove encoder-flow --no-restart` before installing this one. Both builds load the same Klippy module.

For a local install, copy the checkout or unzip the package on the Pi. With the printer idle, change into the folder containing `opencreator-plugin.json` and run the following commands.

```bash
oc-plugin install "$PWD" --no-restart
oc-plugin list
```

For an updateable install, use the Git URL instead of the local-folder command. Substitute your repository URL and branch name.

```bash
repo_url='https://github.com/OWNER/REPO.git'
oc-plugin install "$repo_url" --ref main --no-restart
oc-plugin list
```

Run `RESTART` in Fluidd or Mainsail and then `OC_FLOW_WHEELS`. Check all four values at rest and before/after moving filament through one wheel. Settled counts should hold at rest and increase on the corresponding tool. The earlier `OC_WHEEL_COUNTS` diagnostic can coexist with the plugin.

After a Git install, restart Moonraker while idle to load the generated `oc-plugin-extrusion-compensation` entry in Fluidd or Mainsail's update manager.

## Guided extrusion check

After installing this version and restarting Klipper, open **Macros → EXTRUSION_CHECK** in Fluidd (1.27 or later) or Mainsail (2.9 or later). The same command works in their consoles. Opening the guide or choosing a tool only displays instructions and checks readiness.

For **GrumpyScreen**, add the two lines from [the launcher file](grumpyscreen/extrusion-check.cfg) to the active GrumpyScreen configuration on the **printer** and restart GrumpyScreen. Open **Macros → Extrusion check**. On a tunneled install, point the screen at the SBC's Moonraker. OpenCreator lists the possible touchscreen config locations in its [SBC guide](https://opencreatorcfw.github.io/rpi-klipper/#change-grumpyscreen-to-tunneled-ip).

1. Select the loaded tool, T0–T3. If it already passes readiness checks, the guide goes straight to trial length. Otherwise, fit an empty build plate, clear the docks and purge bucket, check the displayed material temperature and tap **Prepare T… at … C**. OpenCreator homes missing axes with its attached-head recovery routine, selects the physical tool through AFC, and uses the toolchanger's configured Z clearance for travel. The guide parks at the bucket, applies the stock nozzle-Z correction when needed, verifies it, and waits for the tool to reach temperature. The first extrusion starts only when you request the baseline trial.
2. Each new check starts at **30 mm per trial**. Use the **±1 mm** and **±10 mm** buttons to change it. The screen shows the whole-mm range allowed by the active tool's motion limits and starts at the nearest allowed length if 30 mm falls outside that range. Clear the bucket, tap **Run baseline trial**, and watch the 5 mm prime and slow extrusion. **Poor purge** takes you back to preparation.
3. Review the target flows in **mm³/s** and total filament length before tapping **Yes - run rate sweep**. The default order is **1 → 5 → 10 → 15 → 1 → 15 → 10 → 5 → 1 mm³/s**. With the 5 mm prime, these nine trials consume 275 mm at 30 mm per trial or 365 mm at 40 mm per trial. The results show median counts, count ranges, and percentages of the median 1 mm³/s reference. The carriage stays at the purge bucket.
4. Optionally tap **Verify with filament marks**. Both trials use your selected length. Place each fresh mark 30 mm farther upstream than the commanded travel (70 mm from the reference for a 40 mm trial), then tap **Mark ready - run trial**. Measure the remaining gap, adjust the displayed number, and save it. The guide compares the slow rate with the first faster rate whose two counts are both at least two transitions below the lowest slow count. If none qualify, it offers the fastest rate for comparison. The result shows the measured travel at both target flows.
5. Tap **Finish**. When the guide raised the nozzle target, it restores the previous target on finish or error if it still owns the setting and the printer is idle. Use the normal controls to dock the tool. Dismissing a dialog keeps the guide and its heater setting active. Reopen **EXTRUSION_CHECK** to resume or finish.

Preparation uses the selected nozzle's extrusion target. For a cold or standby nozzle, the guide proposes the selected tool's AFC load temperature. If the material temperature is unknown or unsuitable, set the desired nozzle target in the printer controls and recheck. Preparation preserves the bed heater target, checks the available filament sensor, and stops on conflicting tool sensors, failed pickup, or an invalid nozzle offset. **Check again** reviews the current state before offering any further movement.

The guide uses **1 mm³/s** as its default reference and compares **5, 10, and 15 mm³/s** against it. It converts each volumetric target to a filament speed using the active tool's configured filament cross-sectional area. For 1.75 mm filament, a 30 mm reference trial takes about 72 seconds of extrusion. To customize the targets, set `guide_flow_rates_mm3_s` in the existing `[oc_encoder_flow]` section and restart Klipper. Alternatively, `guide_rates` accepts filament mm/s. Either option overrides the defaults. Supply two to eight distinct rates and the guide uses the slowest as its reference.

## Try a rate sweep

1. Home XYZ, mount the requested tool through OpenCreator, load filament, and heat it to the material's normal extrusion temperature. Verify filament can purge normally. The sweep requires a stable hotend and verifies the current nozzle Z calibration. If it reports that automatic nozzle Z is missing, use your normal OpenCreator preparation procedure or `C5_AUTO_NOZZLE_Z T=0 HOTEND=220 BED=0 FIRST_LAYER_HEIGHT=0.20` with the actual tool, material and bed settings.
2. Run a single short trial from the Fluidd console while attending the printer. It uses OpenCreator's purge-bucket route and then performs forward E-only moves. Verify the bucket is clear and watch the first purge.

   ```gcode
   OC_FLOW_SWEEP TOOL=0 RATES=2 LENGTH=30 REPEATS=1
   ```

3. Run the rates you want to compare, starting within the known operating range of that filament and nozzle. `RATES` is in **filament mm/s**. With 1.75 mm filament, `2,4,6` corresponds to nominal `4.81,9.62,14.43 mm³/s`.

   ```gcode
   OC_FLOW_SWEEP TOOL=0 RATES=2,4,6 LENGTH=30 REPEATS=2
   ```

   This sweeps `2,4,6,2,6,4,2`, using 215 mm of commanded filament including the 5 mm prime. The lowest rate acts as the reference. The console shows the median and count range per rate and the percentage of the median slow-reference delivery. Test moves run to completion before normal queued G-code resumes. The carriage stays at the bucket afterward. Use the normal printer controls for cooldown and docking.

| Parameter | Meaning |
| --- | --- |
| `TOOL` | Required, 0–3. The physical tool and active logical extruder must match. |
| `RATES` | Required, 1–8 distinct comma-separated filament feed rates. One rate runs a standalone measurement. |
| `LENGTH` | Commanded filament millimeters per trial. Defaults to 40. Longer trials improve count resolution and consume more material. |
| `REPEATS` | Number of passes through the requested rates, 1–5. Defaults to 2. Multi-rate sweeps add one extra slow reference trial. |
| `PRIME` | Forward filament millimeters before counting, at the slowest rate. Defaults to 5. Set `0` when measuring an external filament mark. |
| `MM_PER_COUNT` | Optional independently measured scale for this wheel, in millimeters per transition. |

The plugin rejects printing and paused states, checks the physical tool through OpenCreator, and checks the hotend and available tool-start sensor. It rejects rates above the active extruder's E-only velocity limit and lengths that exceed its E-only distance limit. It waits for motion and delayed counter delivery, then stops on no usable counts, a counter changing at rest, or movement on another wheel. Travel and testing use 100% `M220` and `M221` with the original values restored afterward.

## Inspect or export results

Run on the Orange Pi. Use separate output filenames for each material, temperature, or tool that you want to retain.

```bash
curl -fsS 'http://127.0.0.1:7125/printer/objects/query?oc_encoder_flow' \
  > t0-extrusion-compensation.json
```

The `oc_encoder_flow` object exposes live `transitions` for all four wheels and `last_sweep`, including its state, per-trial counts, temperatures, per-wheel deltas, and per-rate summaries. A failed sweep retains the trials collected before the error. The next accepted sweep replaces the previous in-memory result, and a Klipper restart clears it. Moonraker clients can subscribe to the same object with `printer.objects.subscribe`.

For a guided check, the same JSON includes `guided_check` with the selected tool, `length_mm` per trial, target temperature, baseline count, completed rate sweep and saved ruler measurements. The full rate sweep remains available there during the two mark trials and after **Finish**. Export before selecting a tool for a new guide or restarting Klipper.

Use the spread of the slow trials to check repeatability. Compare it with the change at faster rates and the size of one count (`one_count_percent`). For example, a spread of two counts at a 30-count reference makes a one-count difference inconclusive. The stock firmware samples these inputs at 2 ms and requires two consecutive matching samples for a change. Wheel contact, switch behavior, and lost transitions can each bias results at speed. Validate any apparent roll-off with independent filament marks at the slow and suspect fast rates.

For an absolute scale, prime first, mark the filament against an accessible fixed reference on the feed path, and run a standalone slow trial with `REPEATS=1 PRIME=0`. Measure actual forward travel with a ruler. Divide the measured length by the trial count and repeat to check consistency. Pass that tool's result as `MM_PER_COUNT` on future sweeps. A change in wheel travel establishes a change in upstream feed. Validate deposited or extruded mass separately before using it to change a slicer flow multiplier.

## Iterate and roll back

For a local-folder install, use `oc-plugin remove extrusion-compensation --no-restart` and reinstall the edited folder. For a Git install tracking a branch, publish changes to that branch and run `oc-plugin update extrusion-compensation --no-restart` on the Pi. A committed source checkout on the Pi can serve as the Git origin via `file:///absolute/path/to/checkout`.

After updating from Fluidd or Mainsail, run `oc-plugin sync` on the Pi. When the plugin's Python code changes, restart the **Klipper service** while the printer is idle. The console `RESTART` command can keep the previous Python module in memory. From the Pi, run:

```bash
curl -fsS -X POST 'http://127.0.0.1:7125/machine/services/restart?service=klipper'
```

Wait for Klipper to report ready before opening the guide. To roll back, reinstall with `--ref` set to an earlier tag and restart the service.

Disable with `oc-plugin disable extrusion-compensation --no-restart` and `RESTART`. Use `enable` to restore it or `remove` to uninstall it.

## Upstream references

- [OpenCreator plugin format, linking, and SBC deployment](https://opencreatorcfw.github.io/plugins/)
- [Kalico wheel host counter](https://github.com/FlashForge-C5-Modding-Group/kalico/blob/4528fc13d1b8ebb85a2f7d086a7d75b273ed0384/klippy/extras/filament_motion_sensor.py), [button polling](https://github.com/FlashForge-C5-Modding-Group/kalico/blob/4528fc13d1b8ebb85a2f7d086a7d75b273ed0384/klippy/extras/buttons.py), and [MCU debounce](https://github.com/FlashForge-C5-Modding-Group/kalico/blob/4528fc13d1b8ebb85a2f7d086a7d75b273ed0384/src/buttons.c)
- [Creator 5 toolchanger, purge bucket, and wheel-based rotation calibration](https://github.com/FlashForge-C5-Modding-Group/kalico/blob/4528fc13d1b8ebb85a2f7d086a7d75b273ed0384/klippy/extras/creator5_toolchanger.py)
- [Tunnel stock wheel configuration](https://github.com/FlashForge-C5-Modding-Group/opencreator-tunnel/blob/9b61bd7d0914d6cab04301f968aec13ef8b46879/pi/config/printer.filament.cfg)
