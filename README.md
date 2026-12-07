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
| 21 | Time since the previous packet |
| 22 | Packet count in the preceding one-second window |
| 23 | Protocol category |
| 26 | Source address category |
| 27 | Destination address category |
| 28 | Packet density per ten-second window |

CC 24 and CC 25 are reserved for source and destination ports; they are not sent
because the current CSV does not contain port columns. Numeric properties are
scaled to 0–127 over the capture. Protocols and addresses are assigned values
based on their sorted categories. CC 28 carries the density value already
written to `automation.csv`. In Reaktor, use MIDI Learn to bind each CC to an
FM4 control. The control-change numbers are defined by
`CONTROL_CHANGE_NUMBERS` in the script.

List MIDI output ports Python can use with:

```bash
python3 -c "import mido; print(mido.get_output_names())"
```

## Output

The script creates or overwrites:

- `midi_layers/pad.mid`
- `midi_layers/texture.mid`
- `midi_layers/traffic.mid`
- `midi_layers/scan.mid`
- `midi_layers/glitch.mid`
- `automation.csv`

The MIDI files can be loaded into a DAW or other MIDI-capable software. When
`--midi-port` is provided, the script also plays the combined arrangement and
sends packet-driven control changes to that port in real time; press Ctrl+C to
stop playback. The automation CSV contains packet counts and scaled density
values for each time window.

The script processes an exported capture; it does not stream packets live from
Wireshark. Enable the IAC Driver in Audio MIDI Setup and select the same port
as an input in Reaktor (or route it through a DAW).
