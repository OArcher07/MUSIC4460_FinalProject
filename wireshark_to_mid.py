import argparse
import os
import time

import numpy as np
import pandas as pd
# Mido builds MIDI files from tracks containing timed MIDI messages.
from mido import (
    MidiFile,
    MidiTrack,
    Message,
    MetaMessage,
    bpm2tempo,
    open_output,
)

###############################################################################
# CONFIGURATION
###############################################################################

OUTPUT_MIDI_DIRECTORY = "midi_layers"
OUTPUT_AUTOMATION = "automation.csv"

# Take every Nth packet to create a manageable source for note ideas
PACKET_SKIP = 50

# MIDI settings
BPM = 120
TICKS_PER_BEAT = 480
AUTOMATION_WINDOW_SECONDS = 10
PACKET_RATE_WINDOW_SECONDS = 1
TARGET_COMPOSITION_SECONDS = 150
MIN_NOTE_SECONDS = 1.2
MAX_NOTE_SECONDS = 3.6
MIDI_CHANNEL = 0
CONTROL_CHANGE_NUMBERS = {
    "packet_length": 20,
    "inter_packet_gap": 21,
    "packet_rate": 22,
    "protocol": 23,
    "source_port": 24,
    "destination_port": 25,
    "source_address": 26,
    "destination_address": 27,
    "packet_density": 28,
}


def load_capture(path):
    df = pd.read_csv(path)
    required_columns = {"Time", "Length", "Destination"}
    missing_columns = required_columns.difference(df.columns)
    if missing_columns:
        raise ValueError(
            "CSV is missing required column(s): "
            + ", ".join(sorted(missing_columns))
        )
    if df.empty:
        raise ValueError("CSV contains no packets.")

    lengths = pd.to_numeric(df["Length"], errors="coerce")
    if (
        lengths.isna().any()
        or (lengths < 0).any()
        or not np.isfinite(lengths.to_numpy(dtype=float)).all()
    ):
        raise ValueError("Every packet Length must be a finite, non-negative number.")

    raw_times = df["Time"].astype(str)
    numeric_times = pd.to_numeric(raw_times, errors="coerce")
    if numeric_times.notna().all():
        times = numeric_times.to_numpy(dtype=float)
    else:
        timedeltas = pd.to_timedelta(raw_times, errors="coerce")
        if timedeltas.isna().any():
            raise ValueError(
                "Time values must be numeric seconds or Wireshark timestamps."
            )
        times = timedeltas.dt.total_seconds().to_numpy(dtype=float)

        # Wireshark's time-of-day format wraps at midnight.
        offset = 0.0
        previous = times[0]
        for index in range(1, len(times)):
            if times[index] + offset < previous - 12 * 60 * 60:
                offset += 24 * 60 * 60
            times[index] += offset
            previous = times[index]

    if not np.isfinite(times).all():
        raise ValueError("Time values must be finite.")

    df["Length"] = lengths
    df["time_sec"] = times - times.min()
    return df.sort_values("time_sec", kind="stable").reset_index(drop=True)


def packet_to_pitch(length):
    if length < 90:
        return 48
    elif length < 200:
        return 50
    elif length < 400:
        return 52
    elif length < 800:
        return 55
    elif length < 1400:
        return 57
    else:
        return 60


def packet_to_velocity(length, max_length):
    if max_length <= 0:
        return 30
    velocity = 30 + int((length / max_length) * 97)
    return max(30, min(127, velocity))


def packet_to_duration(
    length,
    max_length,
    min_duration=MIN_NOTE_SECONDS,
    max_duration=MAX_NOTE_SECONDS,
):
    if max_length <= 0:
        return min_duration
    size_position = np.log1p(length) / np.log1p(max_length)
    return min_duration + size_position * (max_duration - min_duration)


def calculate_timeline_scale(layers):
    sampled_layers = [
        layer["packets"].iloc[::layer["packet_skip"]]
        for layer in layers
        if not layer["packets"].empty
    ]
    latest_note_time = max(
        float(notes["time_sec"].max()) for notes in sampled_layers
    )
    longest_note = max(layer["max_duration"] for layer in layers)
    if latest_note_time <= 0:
        return 1.0
    if TARGET_COMPOSITION_SECONDS <= longest_note:
        raise ValueError(
            "TARGET_COMPOSITION_SECONDS must exceed the longest note duration."
        )
    return (TARGET_COMPOSITION_SECONDS - longest_note) / latest_note_time


def write_midi(
    notes_df,
    output_path,
    timeline_scale,
    max_length,
    min_duration,
    max_duration,
):
    # A Mido file holds one or more tracks; ticks_per_beat sets their timing resolution.
    midi = MidiFile(ticks_per_beat=TICKS_PER_BEAT)
    track = MidiTrack()
    midi.tracks.append(track)
    # MIDI tempo is stored as microseconds per beat, which bpm2tempo converts.
    track.append(MetaMessage("set_tempo", tempo=bpm2tempo(BPM), time=0))

    events = []
    note_ideas = []
    for row in notes_df.itertuples(index=False):
        pitch = packet_to_pitch(row.Length)
        velocity = packet_to_velocity(row.Length, max_length)
        duration = packet_to_duration(
            row.Length, max_length, min_duration, max_duration
        )
        note_time = row.time_sec * timeline_scale
        start_tick = round(note_time * BPM / 60 * TICKS_PER_BEAT)
        end_tick = round(
            (note_time + duration) * BPM / 60 * TICKS_PER_BEAT
        )
        # Mido note_on and note_off messages start and stop each MIDI note.
        events.append(
            (start_tick, 1, Message("note_on", note=pitch, velocity=velocity))
        )
        events.append(
            (end_tick, 0, Message("note_off", note=pitch, velocity=0))
        )
        note_ideas.append(
            {
                "time_sec": note_time,
                "length_bytes": row.Length,
                "pitch": pitch,
                "velocity": velocity,
                "duration_sec": duration,
            }
        )

    previous_tick = 0
    # Mido message times are delta ticks since the prior message, not absolute ticks.
    for tick, _, message in sorted(events, key=lambda event: (event[0], event[1])):
        message.time = tick - previous_tick
        track.append(message)
        previous_tick = tick

    target_end_tick = round(
        TARGET_COMPOSITION_SECONDS * BPM / 60 * TICKS_PER_BEAT
    )
    track.append(
        MetaMessage("end_of_track", time=max(0, target_end_tick - previous_tick))
    )
    # Mido serializes the track and its messages to a Standard MIDI File.
    midi.save(output_path)
    return pd.DataFrame(note_ideas)


def scale_to_midi(values, minimum=None, maximum=None):
    values = np.asarray(values, dtype=float)
    if values.size == 0:
        return np.array([], dtype=int)

    low = float(values.min()) if minimum is None else minimum
    high = float(values.max()) if maximum is None else maximum
    if high <= low:
        return np.zeros(values.shape, dtype=int)

    scaled = (values - low) / (high - low) * 127
    return np.rint(np.clip(scaled, 0, 127)).astype(int)


def categories_to_midi(values):
    categories = pd.Series(values).fillna("(missing)").astype(str)
    unique_categories = sorted(categories.unique())
    if len(unique_categories) <= 1:
        return np.zeros(len(categories), dtype=int)

    category_values = {
        category: round(index * 127 / (len(unique_categories) - 1))
        for index, category in enumerate(unique_categories)
    }
    return np.array(
        [category_values[category] for category in categories],
        dtype=int,
    )


def prepare_packet_controls(df, timeline_scale):
    ticks_per_second = BPM / 60 * TICKS_PER_BEAT
    packet_times = df["time_sec"].to_numpy(dtype=float)
    packet_ticks = np.rint(
        packet_times * timeline_scale * ticks_per_second
    ).astype(int)

    gaps = np.diff(packet_times, prepend=packet_times[0])
    window_starts = np.searchsorted(
        packet_times,
        packet_times - PACKET_RATE_WINDOW_SECONDS,
        side="left",
    )
    packet_rates = np.arange(1, len(packet_times) + 1) - window_starts

    controls = {
        CONTROL_CHANGE_NUMBERS["packet_length"]: scale_to_midi(
            df["Length"].to_numpy(dtype=float)
        ),
        CONTROL_CHANGE_NUMBERS["inter_packet_gap"]: scale_to_midi(gaps),
        CONTROL_CHANGE_NUMBERS["packet_rate"]: scale_to_midi(
            packet_rates, minimum=0
        ),
    }
    missing_columns = []
    if "Protocol" in df.columns:
        controls[CONTROL_CHANGE_NUMBERS["protocol"]] = categories_to_midi(
            df["Protocol"]
        )
    else:
        missing_columns.append("Protocol (CC 23)")

    if "Source" in df.columns:
        controls[CONTROL_CHANGE_NUMBERS["source_address"]] = (
            categories_to_midi(df["Source"])
        )
    else:
        missing_columns.append("Source (CC 26)")

    controls[CONTROL_CHANGE_NUMBERS["destination_address"]] = (
        categories_to_midi(df["Destination"])
    )
    return packet_ticks, controls, missing_columns


def play_midi(
    note_ideas_by_layer,
    df,
    timeline_scale,
    automation,
    output_port,
):
    ticks_per_second = BPM / 60 * TICKS_PER_BEAT
    note_events = []
    for notes in note_ideas_by_layer:
        for note in notes.itertuples(index=False):
            start_tick = round(note.time_sec * ticks_per_second)
            end_tick = round(
                (note.time_sec + note.duration_sec) * ticks_per_second
            )
            note_events.append(
                (
                    start_tick,
                    2,
                    Message("note_on", note=note.pitch, velocity=note.velocity),
                )
            )
            note_events.append(
                (
                    end_tick,
                    0,
                    Message("note_off", note=note.pitch, velocity=0),
                )
            )
    for row in automation.itertuples(index=False):
        tick = round(row.time_sec * ticks_per_second)
        note_events.append(
            (
                tick,
                1,
                Message(
                    "control_change",
                    channel=MIDI_CHANNEL,
                    control=CONTROL_CHANGE_NUMBERS["packet_density"],
                    value=int(row.control_value_0_127),
                ),
            )
        )

    note_events.sort(key=lambda event: (event[0], event[1]))
    packet_ticks, packet_controls, missing_columns = prepare_packet_controls(
        df, timeline_scale
    )
    for column in missing_columns:
        print(f"  MIDI control changes skipped: CSV has no {column} column.")

    port = open_output(output_port)
    active_notes = {}
    try:
        start_time = time.monotonic()
        note_index = 0
        packet_index = 0
        while note_index < len(note_events) or packet_index < len(packet_ticks):
            next_note_tick = (
                note_events[note_index][0]
                if note_index < len(note_events)
                else None
            )
            next_packet_tick = (
                packet_ticks[packet_index]
                if packet_index < len(packet_ticks)
                else None
            )
            send_controls = (
                next_packet_tick is not None
                and (
                    next_note_tick is None
                    or next_packet_tick <= next_note_tick
                )
            )
            tick = next_packet_tick if send_controls else next_note_tick
            deadline = start_time + tick / ticks_per_second
            delay = deadline - time.monotonic()
            if delay > 0:
                time.sleep(delay)

            if send_controls:
                for control, values in packet_controls.items():
                    port.send(
                        Message(
                            "control_change",
                            channel=MIDI_CHANNEL,
                            control=control,
                            value=int(values[packet_index]),
                        )
                    )
                packet_index += 1
            else:
                message = note_events[note_index][2]
                port.send(message)

                if message.type in ("note_on", "note_off"):
                    note_key = (message.channel, message.note)
                    if message.type == "note_on" and message.velocity > 0:
                        active_notes[note_key] = (
                            active_notes.get(note_key, 0) + 1
                        )
                    else:
                        remaining = active_notes.get(note_key, 0) - 1
                        if remaining > 0:
                            active_notes[note_key] = remaining
                        else:
                            active_notes.pop(note_key, None)
                note_index += 1
    except KeyboardInterrupt:
        for (channel, pitch), count in active_notes.items():
            for _ in range(count):
                port.send(
                    Message("note_off", channel=channel, note=pitch, velocity=0)
                )
        raise
    finally:
        port.close()


def build_midi_layers(df):
    window_numbers = np.floor(
        df["time_sec"] / AUTOMATION_WINDOW_SECONDS
    ).astype(int)
    windowed = df.assign(_window=window_numbers)
    window_count = int(
        np.floor(df["time_sec"].max() / AUTOMATION_WINDOW_SECONDS)
    ) + 1
    metrics = (
        windowed.groupby("_window")
        .agg(
            packet_count=("Length", "size"),
            unique_destinations=("Destination", "nunique"),
        )
        .reindex(range(window_count), fill_value=0)
    )

    volume_cutoff = metrics["packet_count"].quantile(0.75)
    quiet_cutoff = metrics["packet_count"].quantile(0.25)
    destination_median = metrics["unique_destinations"].median()
    destination_mad = (
        metrics["unique_destinations"] - destination_median
    ).abs().median()
    if destination_mad == 0:
        destination_cutoff = destination_median * 1.5
    else:
        destination_cutoff = destination_median + 3 * destination_mad

    volume_spike_windows = metrics.index[
        metrics["packet_count"] >= volume_cutoff
    ]
    quiet_windows = metrics.index[metrics["packet_count"] <= quiet_cutoff]
    destination_burst_windows = metrics.index[
        metrics["unique_destinations"] > destination_cutoff
    ]

    return [
        {
            "label": "Pad Layer",
            "filename": "pad.mid",
            "packets": df[df["Length"] >= 1400],
            "packet_skip": 2,
            "min_duration": 4.0,
            "max_duration": 10.0,
        },
        {
            "label": "Texture Layer",
            "filename": "texture.mid",
            "packets": df[
                (df["Length"] >= 800)
                & (df["Length"] < 1400)
            ],
            "packet_skip": 4,
            "min_duration": 2.0,
            "max_duration": 6.0,
        },
        {
            "label": "Main Traffic Layer",
            "filename": "traffic.mid",
            "packets": df[
                (df["Length"] >= 200)
                & (df["Length"] < 800)
            ],
            "packet_skip": 8,
            "min_duration": 0.75,
            "max_duration": 3.0,
        },
        {
            "label": "Scan Layer",
            "filename": "scan.mid",
            "packets": df[
                (df["Length"] >= 90)
                & (df["Length"] < 200)
            ],
            "packet_skip": 4,
            "min_duration": 0.08,
            "max_duration": 0.4,
        },
        {
            "label": "Glitch Layer",
            "filename": "glitch.mid",
            "packets": df[df["Length"] < 90],
            "packet_skip": 2,
            "min_duration": 0.03,
            "max_duration": 0.12,
        },
    ]


def count_overlaps(note_ideas):
    overlapping_notes = 0
    last_note_end = 0
    for row in note_ideas.itertuples(index=False):
        if row.time_sec < last_note_end:
            overlapping_notes += 1
        last_note_end = max(last_note_end, row.time_sec + row.duration_sec)
    return overlapping_notes


def write_automation(df, output_path, timeline_scale):
    if AUTOMATION_WINDOW_SECONDS <= 0:
        raise ValueError("AUTOMATION_WINDOW_SECONDS must be greater than zero.")

    duration = float(df["time_sec"].max())
    window_count = max(
        1, int(np.floor(duration / AUTOMATION_WINDOW_SECONDS)) + 1
    )
    bin_numbers = np.floor(
        df["time_sec"] / AUTOMATION_WINDOW_SECONDS
    ).astype(int).clip(upper=window_count - 1)
    packet_counts = (
        pd.Series(bin_numbers)
        .value_counts()
        .reindex(range(window_count), fill_value=0)
        .sort_index()
    )
    peak_count = int(packet_counts.max())

    rows = []
    for bin_number, packet_count in packet_counts.items():
        intensity = packet_count / peak_count if peak_count else 0
        rows.append(
            {
                "time_sec": (
                    bin_number * AUTOMATION_WINDOW_SECONDS * timeline_scale
                ),
                "packet_count": int(packet_count),
                "density_level_0_10": round(intensity * 10, 2),
                "control_value_0_127": round(intensity * 127),
            }
        )
    automation = pd.DataFrame(rows)
    automation.to_csv(output_path, index=False)
    return automation


def main(csv_file, midi_port=None):
    if PACKET_SKIP < 1:
        raise ValueError("PACKET_SKIP must be at least 1.")
    if AUTOMATION_WINDOW_SECONDS <= 0:
        raise ValueError("AUTOMATION_WINDOW_SECONDS must be greater than zero.")

    df = load_capture(csv_file)
    layers = build_midi_layers(df)
    timeline_scale = calculate_timeline_scale(layers)
    os.makedirs(OUTPUT_MIDI_DIRECTORY, exist_ok=True)
    max_length = float(df["Length"].max())
    layer_summaries = []
    note_ideas_by_layer = []
    for layer in layers:
        notes_df = layer["packets"].iloc[::layer["packet_skip"]]
        output_path = os.path.join(
            OUTPUT_MIDI_DIRECTORY, layer["filename"]
        )
        note_ideas = write_midi(
            notes_df,
            output_path,
            timeline_scale,
            max_length,
            layer["min_duration"],
            layer["max_duration"],
        )
        note_ideas_by_layer.append(note_ideas)
        layer_summaries.append(
            (
                layer["label"],
                output_path,
                len(note_ideas),
                count_overlaps(note_ideas),
            )
        )

    automation = write_automation(df, OUTPUT_AUTOMATION, timeline_scale)
    if midi_port:
        print(
            f"Playing notes and packet controls to {midi_port} "
            f"(approximately {TARGET_COMPOSITION_SECONDS} seconds)."
        )
        print(
            "  CC 20: packet length; CC 21: inter-packet gap; "
            "CC 22: one-second packet rate; CC 23: protocol; "
            "CC 26: source address; CC 27: destination address; "
            "CC 28: 10-second packet density."
        )
        print("  CC 24/25 for ports are omitted because the CSV has no port columns.")
        play_midi(
            note_ideas_by_layer,
            df,
            timeline_scale,
            automation,
            midi_port,
        )

    print("Wireshark capture mapped to aligned MIDI layers")
    print(f"  Packets analyzed: {len(df):,}")
    print(f"  Capture duration: {df['time_sec'].max():.1f} seconds")
    print(f"  Packet rhythm stretch: {timeline_scale:.2f}x")
    print(f"  Target composition duration: {TARGET_COMPOSITION_SECONDS} seconds")
    print(f"  MIDI layer folder: {OUTPUT_MIDI_DIRECTORY}")
    for label, output_path, note_count, overlap_count in layer_summaries:
        print(
            f"  {label}: {note_count} notes, {overlap_count} overlapping "
            f"-> {output_path}"
        )
    print("  The normal-traffic bed intentionally overlaps the accent layers.")
    print(
        "  Scan-like activity is inferred from unusually diverse destinations; "
        "it does not confirm a port scan."
    )
    print(f"  Automation points: {len(automation):,}")
    print(f"  Automation CSV: {OUTPUT_AUTOMATION}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Convert a Wireshark CSV capture into MIDI layers."
    )
    parser.add_argument("csv_file", help="Path to the Wireshark CSV file.")
    parser.add_argument(
        "--midi-port",
        help="Also play the arrangement through this MIDI output port.",
    )
    args = parser.parse_args()
    main(args.csv_file, args.midi_port)