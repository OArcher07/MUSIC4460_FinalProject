# Wireshark to MIDI

Convert a Wireshark packet-export CSV into several MIDI layers and a CSV of
packet-density automation data.

## Requirements

Python 3 and the packages listed in `requirements.txt` are required. From this
folder, install them with:

```bash
python3 -m pip install -r requirements.txt
```

## Prepare the capture

Export the Wireshark capture as a CSV that includes these columns:

- `Time` — packet time in seconds or a Wireshark timestamp
- `Length` — packet length as a non-negative number
- `Destination` — packet destination

## Enable the macOS IAC MIDI bus

1. Open **Audio MIDI Setup** (find it with Spotlight).
2. Choose **Window → Show MIDI Studio**.
3. Double-click **IAC Driver**.
4. Check **Device is online** and make sure both **IAC Driver Bus 1** and
   **IAC Driver Bus 2** are available.
5. In Reaktor or your DAW, route Bus 1 and Bus 2 to separate FM4 instances or
   tracks, and enable both buses as MIDI inputs. Use MIDI Learn to assign the
   incoming control changes to the FM4 controls on each instance.

Playback routes **Pad** and **Texture** to Bus 1. **Main Traffic**, **Scan**,
and **Glitch** go to Bus 2. These assignments are configured in `LAYER_PORTS`
in the script.

The IAC Driver is a virtual MIDI connection on the Mac; no network MIDI
software or external MIDI cable is needed.

## Run

Pass the CSV path as the script's positional argument:

```bash
python3 wireshark_to_mid.py "/path/to/capture.csv"
```

Paths relative to the current folder work too:

```bash
python3 wireshark_to_mid.py wireshark.csv
```

To play the generated arrangement using the two-bus layer routing:

```bash
python3 wireshark_to_mid.py wireshark.csv --play
```

To send every layer to one port instead, use `--midi-port`:

```bash
python3 wireshark_to_mid.py wireshark.csv --midi-port "IAC Driver Bus 1"
```

During playback, the CLI shows the number and percentage of packets processed.
It also prints each layer's destination bus. `--midi-port` overrides the
per-layer routing, including when used together with `--play`.

During port playback, packet properties are sent as MIDI Control Change messages
on MIDI channel 1 on both buses:

| CC | Packet property |
| --- | --- |
| 61 | Packet length |
| 47 | Inverse time since the previous packet (shorter gap = higher value) |
| 40 | Packet count in the preceding one-second window |
| 4 | Packet density per ten-second window |

Numeric properties are scaled to 0–127 over the capture. CC 4 carries the
density value already written to `automation.csv`. These are the CC numbers
assigned in FM4: CC 61 to Operator 1 Out, CC 47 to LFO Rate, CC 40 to Amp Amt,
and CC 4 to Chorus/Flanger Mix. These assignments keep packet-by-packet
movement separate from the slower density automation. The control-change
numbers are defined by `CONTROL_CHANGE_NUMBERS` in the script. With `--play`,
all four controls are sent to both buses and sampled every 20 ms. Smoothing is
independent per bus: 2.5 seconds on Bus 1 and 1 second on Bus 2. These values
are set in `PORT_SETTINGS`; change them there to adjust each instance's
response. CC smoothing does not add a playback tail.
Note velocities are scaled to 70% by `NOTE_VELOCITY_SCALE`, preserving their
relative differences while lowering the overall level. Notes in detected
Network collapse sections receive an additional 20% scale from
`NETWORK_COLLAPSE_VELOCITY_SCALE`.
Note duration responds more strongly to packet size through
`DURATION_SIZE_CURVE_POWER` (2.0), and onset times receive reproducible jitter
of up to 50 ms through `NOTE_TIMING_JITTER_SECONDS`. Set the jitter to zero to
disable it. Ten-second windows with packet counts below the capture median are
stretched by `SLOW_SECTION_STRETCH_FACTOR` (1.5x): notes in those windows last
longer, and the timing of notes, controls, automation, and snapshot changes is
expanded together. This can make the composition longer than 150 seconds.

The arrangement also adds dynamic breathing around high packet-density periods,
rapid or large packet-control changes, and snapshot transitions. A smoothed
breath curve can omit up to 40% of note onsets and reduce the velocity of
remaining notes by up to 35% in the heaviest sections. This affects both the
generated MIDI files and live playback. Adjust `BREATH_MAX_NOTE_DROP`,
`BREATH_MAX_VELOCITY_REDUCTION`, `BREATH_EVENT_TAIL_SECONDS`,
`BREATH_SNAPSHOT_WINDOW_SECONDS`, and `BREATH_SMOOTHING_SECONDS` to change the
amount and timing of the effect.

Before playback, the script analyzes the capture in ten-second windows and
prints the detected snapshot sections. A burst of unique destinations selects
**Port scan**; otherwise, unusually high packet counts select **Network
intrusion**, low or zero counts select **Network collapse**, and other windows
select **Normal traffic**. The initial **Init** snapshot is sent before the
section changes. Snapshot slots 108–112 are sent as MIDI Program Change values
107–111 because Mido uses zero-based program numbers. Reaktor must be configured
to respond to Program Change messages.
The CLI also reports the active snapshot and MIDI program number as playback
switches sections, and reports changed dial values at most once per second.
Snapshot program changes are sent to both buses. At each section change, Bus 2
fades down using CC 104, its active notes are released, and it fades back up
after the Program Change. The fade takes one second in each direction; adjust
`SNAPSHOT_FADE_SECONDS` to change it. Bus 1 is not faded and its notes are
allowed to ring. The existing 200 ms Program Change pause remains, and playback
timing resumes after the fades and pause so scheduled events do not bunch up.
Map CC 104 to the Bus 2 volume control in Reaktor.

List MIDI output ports Python can use with:

```bash
python3 -c "import mido; print(mido.get_output_names())"
```

To test a CC and bind it to one FM4 control, activate MIDI Learn for that
control, then run the test for its CC. The program waits three seconds and
alternates the value so you can see the control respond:

```bash
python3 wireshark_to_mid.py --midi-port "IAC Driver Bus 1" --learn-cc 61
```

Repeat with `--learn-cc 47`, `--learn-cc 40`, and `--learn-cc 4` for the other
controls. To test the snapshot fade volume assignment, run:

```bash
python3 wireshark_to_mid.py --midi-port "IAC Driver Bus 2" --learn-cc 104
```

After learning the controls, run the CSV playback command above.

## Output

The script creates or overwrites:

- `midi_layers/pad.mid`
- `midi_layers/texture.mid`
- `midi_layers/traffic.mid`
- `midi_layers/scan.mid`
- `midi_layers/glitch.mid`
- `automation.csv`

The MIDI layer files and `automation.csv` are written for reference. When
`--play` or `--midi-port` is provided, the script plays the arrangement and
sends packet-driven control changes to Reaktor in real time; press Ctrl+C to
stop playback. `--play` uses the configured two-bus routing, while
`--midi-port` sends all layers to the specified port. The automation CSV
contains packet counts and scaled density values for each time window.

The script replays an exported capture; it does not stream packets live from Wireshark.
