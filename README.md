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
4. Check **Device is online**. The default **IAC Driver Bus 1** is the port
   used in the run command below.
5. In Reaktor's MIDI input settings, enable **IAC Driver Bus 1**. Open FM4 and
   use MIDI Learn to assign the incoming control changes to its controls.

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

To also play the generated arrangement through the macOS IAC MIDI port:

```bash
python3 wireshark_to_mid.py wireshark.csv --midi-port "IAC Driver Bus 1"
```

During port playback, packet properties are sent as MIDI Control Change messages
on channel 1:

| CC | Packet property |
| --- | --- |
| 20 | Packet length |
| 21 | Inverse time since the previous packet (shorter gap = higher value) |
| 22 | Packet count in the preceding one-second window |
| 28 | Packet density per ten-second window |

Numeric properties are scaled to 0–127 over the capture. CC 28 carries the
density value already written to `automation.csv`. A suggested FM4 MIDI Learn
mapping is CC 20 to Operator 1 Out, CC 21 to LFO Rate, CC 22 to Amp Amt, and
CC 28 to Chorus/Flanger Mix. These assignments keep packet-by-packet movement
separate from the slower density automation. The control-change numbers are
defined by `CONTROL_CHANGE_NUMBERS` in the script.

List MIDI output ports Python can use with:

```bash
python3 -c "import mido; print(mido.get_output_names())"
```

To test a CC and bind it to one FM4 control, activate MIDI Learn for that
control, then run the test for its CC. The program waits three seconds and
alternates the value so you can see the control respond:

```bash
python3 wireshark_to_mid.py --midi-port "IAC Driver Bus 1" --learn-cc 20
```

Repeat with `--learn-cc 21`, `--learn-cc 22`, and `--learn-cc 28` for the other
controls. After learning them, run the CSV playback command above.

## Output

The script creates or overwrites:

- `midi_layers/pad.mid`
- `midi_layers/texture.mid`
- `midi_layers/traffic.mid`
- `midi_layers/scan.mid`
- `midi_layers/glitch.mid`
- `automation.csv`

The MIDI layer files and `automation.csv` are written for reference. When
`--midi-port` is provided, the script plays the combined arrangement and sends
packet-driven control changes to Reaktor in real time; press Ctrl+C to stop
playback. The automation CSV contains packet counts and scaled density values
for each time window.

The script replays an exported capture; it does not stream packets live from
Wireshark.
