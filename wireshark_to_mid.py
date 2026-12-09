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
NOTE_VELOCITY_SCALE = 0.7
NETWORK_COLLAPSE_VELOCITY_SCALE = 0.2
DURATION_SIZE_CURVE_POWER = 2.0
NOTE_TIMING_JITTER_SECONDS = 0.05
NOTE_TIMING_JITTER_SEED = 42

# MIDI settings
BPM = 120
TICKS_PER_BEAT = 480
AUTOMATION_WINDOW_SECONDS = 10
PACKET_RATE_WINDOW_SECONDS = 1
CONTROL_UPDATE_INTERVAL_SECONDS = 0.02
CONTROL_SMOOTHING_SECONDS = 0.75
CONTROL_STATUS_INTERVAL_SECONDS = 1.0
PROGRAM_CHANGE_PAUSE_SECONDS = 0.2
TARGET_COMPOSITION_SECONDS = 150
MIN_NOTE_SECONDS = 1.2
MAX_NOTE_SECONDS = 3.6
MIDI_CHANNEL = 0
CONTROL_CHANGE_NUMBERS = {
    "packet_length": 61,
    "inter_packet_gap": 47,
    "packet_rate": 40,
    "packet_density": 4,
}
CONTROL_NAMES = {
    CONTROL_CHANGE_NUMBERS["packet_length"]: "Packet length",
    CONTROL_CHANGE_NUMBERS["inter_packet_gap"]: "Inter-packet gap",
    CONTROL_CHANGE_NUMBERS["packet_rate"]: "Packet rate",
    CONTROL_CHANGE_NUMBERS["packet_density"]: "Packet density",
}
SNAPSHOT_PRESETS = {
    "init": {"slot": 108, "program": 107, "name": "Init"},
    "port_scan": {"slot": 109, "program": 108, "name": "Port scan"},
    "normal_traffic": {"slot": 110, "program": 109, "name": "Normal traffic"},
    "network_intrusion": {
        "slot": 111,
        "program": 110,
        "name": "Network intrusion",
    },
    "network_collapse": {
        "slot": 112,
        "program": 111,
        "name": "Network collapse",
    },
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


def packet_to_velocity(length, max_length, section_scale=1.0):
    if not 0 < NOTE_VELOCITY_SCALE <= 1:
        raise ValueError("NOTE_VELOCITY_SCALE must be greater than 0 and at most 1.")
    if not 0 < section_scale <= 1:
        raise ValueError("section_scale must be greater than 0 and at most 1.")
    if max_length <= 0:
        velocity = 30
    else:
        velocity = 30 + int((length / max_length) * 97)
    return max(
        1,
        min(127, round(velocity * NOTE_VELOCITY_SCALE * section_scale)),
    )


def packet_to_duration(
    length,
    max_length,
    min_duration=MIN_NOTE_SECONDS,
    max_duration=MAX_NOTE_SECONDS,
):
    if max_length <= 0:
        return min_duration
    size_position = np.log1p(length) / np.log1p(max_length)
    size_position **= DURATION_SIZE_CURVE_POWER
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
    snapshot_sections,
    timing_seed,
):
    if DURATION_SIZE_CURVE_POWER <= 0:
        raise ValueError("DURATION_SIZE_CURVE_POWER must be greater than zero.")
    if NOTE_TIMING_JITTER_SECONDS < 0:
        raise ValueError("NOTE_TIMING_JITTER_SECONDS cannot be negative.")

    # A Mido file holds one or more tracks; ticks_per_beat sets their timing resolution.
    midi = MidiFile(ticks_per_beat=TICKS_PER_BEAT)
    track = MidiTrack()
    midi.tracks.append(track)
    # MIDI tempo is stored as microseconds per beat, which bpm2tempo converts.
    track.append(MetaMessage("set_tempo", tempo=bpm2tempo(BPM), time=0))

    events = []
    note_ideas = []
    rng = np.random.default_rng(timing_seed)
    collapse_windows = {
        window
        for section in snapshot_sections
        if section["snapshot"] == "network_collapse"
        for window in range(section["start_window"], section["end_window"])
    }
    for row in notes_df.itertuples(index=False):
        pitch = packet_to_pitch(row.Length)
        capture_window = int(
            np.floor(row.time_sec / AUTOMATION_WINDOW_SECONDS)
        )
        section_scale = (
            NETWORK_COLLAPSE_VELOCITY_SCALE
            if capture_window in collapse_windows
            else 1.0
        )
        velocity = packet_to_velocity(row.Length, max_length, section_scale)
        duration = packet_to_duration(
            row.Length, max_length, min_duration, max_duration
        )
        jitter = rng.uniform(
            -NOTE_TIMING_JITTER_SECONDS,
            NOTE_TIMING_JITTER_SECONDS,
        )
        note_time = min(
            max(0, row.time_sec * timeline_scale + jitter),
            TARGET_COMPOSITION_SECONDS - duration,
        )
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


def prepare_packet_controls(df, timeline_scale):
    ticks_per_second = BPM / 60 * TICKS_PER_BEAT
    packet_times = df["time_sec"].to_numpy(dtype=float)
    packet_ticks = np.rint(
        packet_times * timeline_scale * ticks_per_second
    ).astype(int)

    gaps = np.diff(packet_times, prepend=packet_times[0])
    if len(gaps) > 1:
        gaps[0] = float(np.median(gaps[1:]))
    gap_values = 127 - scale_to_midi(gaps)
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
        CONTROL_CHANGE_NUMBERS["inter_packet_gap"]: gap_values,
        CONTROL_CHANGE_NUMBERS["packet_rate"]: scale_to_midi(
            packet_rates, minimum=0
        ),
    }
    return packet_ticks, controls


def play_midi(
    note_ideas_by_layer,
    df,
    timeline_scale,
    automation,
    output_port,
    snapshot_sections,
):
    ticks_per_second = BPM / 60 * TICKS_PER_BEAT
    if CONTROL_UPDATE_INTERVAL_SECONDS <= 0:
        raise ValueError("CONTROL_UPDATE_INTERVAL_SECONDS must be greater than zero.")
    if CONTROL_SMOOTHING_SECONDS <= 0:
        raise ValueError("CONTROL_SMOOTHING_SECONDS must be greater than zero.")
    if CONTROL_STATUS_INTERVAL_SECONDS <= 0:
        raise ValueError("CONTROL_STATUS_INTERVAL_SECONDS must be greater than zero.")
    if PROGRAM_CHANGE_PAUSE_SECONDS < 0:
        raise ValueError("PROGRAM_CHANGE_PAUSE_SECONDS cannot be negative.")

    control_interval_ticks = max(
        1, round(CONTROL_UPDATE_INTERVAL_SECONDS * ticks_per_second)
    )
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
    note_events.sort(key=lambda event: (event[0], event[1]))
    packet_ticks, packet_controls = prepare_packet_controls(df, timeline_scale)
    density_events = [
        (
            round(row.time_sec * ticks_per_second),
            int(row.control_value_0_127),
        )
        for row in automation.itertuples(index=False)
    ]
    snapshot_events = [
        (
            round(section["start_time_sec"] * ticks_per_second),
            section["snapshot"],
        )
        for section in snapshot_sections
    ]
    density_control = CONTROL_CHANGE_NUMBERS["packet_density"]
    target_values = {
        control: int(values[0]) for control, values in packet_controls.items()
    }
    target_values[density_control] = density_events[0][1] if density_events else 0
    smoothed_values = {
        control: float(value) for control, value in target_values.items()
    }
    last_sent_values = {}
    pending_control_values = {}

    final_event_tick = max(
        note_events[-1][0] if note_events else 0,
        int(packet_ticks[-1]) if len(packet_ticks) else 0,
        density_events[-1][0] if density_events else 0,
        snapshot_events[-1][0] if snapshot_events else 0,
    )
    playback_end_tick = final_event_tick

    port = open_output(output_port)
    active_notes = {}
    progress_line_open = False
    try:
        initial_preset = SNAPSHOT_PRESETS["init"]
        port.send(
            Message(
                "program_change",
                channel=MIDI_CHANNEL,
                program=initial_preset["program"],
            )
        )
        print(
            f"Using {initial_preset['name']} snapshot "
            f"(slot {initial_preset['slot']}, "
            f"MIDI program {initial_preset['program']})"
        )
        start_time = time.monotonic()
        last_control_time = start_time
        last_control_report_time = start_time
        note_index = 0
        packet_index = 0
        density_index = 0
        snapshot_index = 0
        next_control_tick = 0
        control_end_sent = False
        last_progress_percent = -1
        while (
            note_index < len(note_events)
            or packet_index < len(packet_ticks)
            or density_index < len(density_events)
            or snapshot_index < len(snapshot_events)
            or not control_end_sent
        ):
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
            next_density_tick = (
                density_events[density_index][0]
                if density_index < len(density_events)
                else None
            )
            next_snapshot_tick = (
                snapshot_events[snapshot_index][0]
                if snapshot_index < len(snapshot_events)
                else None
            )
            events = [
                (tick, priority, event_type)
                for tick, priority, event_type in (
                    (next_packet_tick, 0, "packet"),
                    (next_density_tick, 0, "density"),
                    (next_snapshot_tick, 1, "snapshot"),
                    (next_note_tick, 2, "note"),
                    (
                        min(next_control_tick, playback_end_tick)
                        if not control_end_sent
                        else None,
                        3,
                        "control",
                    ),
                )
                if tick is not None
            ]
            tick, _, event_type = min(events)
            deadline = start_time + tick / ticks_per_second
            delay = deadline - time.monotonic()
            if delay > 0:
                time.sleep(delay)

            if event_type == "packet":
                for control, values in packet_controls.items():
                    target_values[control] = int(values[packet_index])
                packet_index += 1
                progress_percent = packet_index * 100 // len(packet_ticks)
                if progress_percent != last_progress_percent:
                    print(
                        f"\rPacket progress: {packet_index:,}/"
                        f"{len(packet_ticks):,} ({progress_percent}%)",
                        end="",
                        flush=True,
                    )
                    progress_line_open = True
                    last_progress_percent = progress_percent
                if packet_index == len(packet_ticks):
                    print()
                    progress_line_open = False
            elif event_type == "density":
                target_values[density_control] = density_events[density_index][1]
                density_index += 1
            elif event_type == "snapshot":
                snapshot_name = snapshot_events[snapshot_index][1]
                preset = SNAPSHOT_PRESETS[snapshot_name]
                pause_started = time.monotonic()
                for (channel, pitch), count in active_notes.items():
                    for _ in range(count):
                        port.send(
                            Message(
                                "note_off",
                                channel=channel,
                                note=pitch,
                                velocity=0,
                            )
                        )
                active_notes.clear()
                time.sleep(PROGRAM_CHANGE_PAUSE_SECONDS / 2)
                port.send(
                    Message(
                        "program_change",
                        channel=MIDI_CHANNEL,
                        program=preset["program"],
                    )
                )
                time.sleep(PROGRAM_CHANGE_PAUSE_SECONDS / 2)
                start_time += time.monotonic() - pause_started
                if progress_line_open:
                    print()
                    progress_line_open = False
                elapsed = tick / ticks_per_second
                minutes = int(elapsed // 60)
                print(
                    f"{minutes:02d}:{elapsed % 60:05.2f} - Using "
                    f"{preset['name']} snapshot "
                    f"(slot {preset['slot']}, "
                    f"MIDI program {preset['program']})"
                )
                snapshot_index += 1
            elif event_type == "control":
                now = time.monotonic()
                elapsed = now - last_control_time
                if elapsed > 0:
                    alpha = 1 - np.exp(-elapsed / CONTROL_SMOOTHING_SECONDS)
                    for control, target in target_values.items():
                        smoothed_values[control] += alpha * (
                            target - smoothed_values[control]
                        )
                for control, value in smoothed_values.items():
                    midi_value = int(np.rint(np.clip(value, 0, 127)))
                    if last_sent_values.get(control) != midi_value:
                        port.send(
                            Message(
                                "control_change",
                                channel=MIDI_CHANNEL,
                                control=control,
                                value=midi_value,
                            )
                        )
                        last_sent_values[control] = midi_value
                        pending_control_values[control] = midi_value
                last_control_time = now
                control_end_sent = tick >= playback_end_tick
                if pending_control_values and (
                    now - last_control_report_time
                    >= CONTROL_STATUS_INTERVAL_SECONDS
                    or control_end_sent
                ):
                    if progress_line_open:
                        print()
                        progress_line_open = False
                    changes = ", ".join(
                        f"{CONTROL_NAMES[control]}={value}"
                        for control, value in pending_control_values.items()
                    )
                    elapsed = tick / ticks_per_second
                    minutes = int(elapsed // 60)
                    print(
                        f"{minutes:02d}:{elapsed % 60:05.2f} - "
                        f"Dial changes: {changes}"
                    )
                    pending_control_values.clear()
                    last_control_report_time = now
                next_control_tick = max(
                    next_control_tick + control_interval_ticks,
                    round((now - start_time) * ticks_per_second)
                    + control_interval_ticks,
                )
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
        if progress_line_open:
            print()
        port.close()


def test_midi_cc(output_port, control):
    port = open_output(output_port)
    try:
        print(
            f"Activate MIDI Learn for the FM4 control; sending CC {control} "
            "in 3 seconds."
        )
        time.sleep(3)
        for value in (0, 127, 0, 127):
            port.send(
                Message(
                    "control_change",
                    channel=MIDI_CHANNEL,
                    control=control,
                    value=value,
                )
            )
            time.sleep(1)
    finally:
        port.close()


def analyze_capture_windows(df):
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
    median_packet_count = metrics["packet_count"].median()
    destination_median = metrics["unique_destinations"].median()
    destination_mad = (
        metrics["unique_destinations"] - destination_median
    ).abs().median()
    destination_cutoff = (
        destination_median * 1.5
        if destination_mad == 0
        else destination_median + 3 * destination_mad
    )
    return (
        metrics,
        volume_cutoff,
        quiet_cutoff,
        median_packet_count,
        destination_cutoff,
    )


def identify_snapshot_sections(df, timeline_scale):
    (
        metrics,
        volume_cutoff,
        quiet_cutoff,
        median_packet_count,
        destination_cutoff,
    ) = analyze_capture_windows(df)
    sections = []

    for window, row in metrics.iterrows():
        packet_count = int(row.packet_count)
        if row.unique_destinations > destination_cutoff:
            snapshot = "port_scan"
        elif (
            packet_count >= volume_cutoff
            and packet_count > median_packet_count
        ):
            snapshot = "network_intrusion"
        elif (
            packet_count == 0
            or (
                packet_count <= quiet_cutoff
                and packet_count < median_packet_count
            )
        ):
            snapshot = "network_collapse"
        else:
            snapshot = "normal_traffic"

        start_time = window * AUTOMATION_WINDOW_SECONDS * timeline_scale
        end_time = (window + 1) * AUTOMATION_WINDOW_SECONDS * timeline_scale
        if sections and sections[-1]["snapshot"] == snapshot:
            sections[-1]["end_time_sec"] = end_time
            sections[-1]["end_window"] = window + 1
        else:
            sections.append(
                {
                    "snapshot": snapshot,
                    "start_time_sec": start_time,
                    "end_time_sec": end_time,
                    "start_window": window,
                    "end_window": window + 1,
                }
            )

    if sections:
        sections[-1]["end_time_sec"] = max(
            sections[-1]["start_time_sec"],
            float(df["time_sec"].max()) * timeline_scale,
        )
    return sections


def build_midi_layers(df):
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
    snapshot_sections = identify_snapshot_sections(df, timeline_scale)

    def format_time(seconds):
        minutes = int(seconds // 60)
        return f"{minutes:02d}:{seconds % 60:05.2f}"

    print("Detected snapshot sections:")
    for section in snapshot_sections:
        preset = SNAPSHOT_PRESETS[section["snapshot"]]
        print(
            f"  {format_time(section['start_time_sec'])}-"
            f"{format_time(section['end_time_sec'])}: {preset['name']} "
            f"(snapshot {preset['slot']}, MIDI program {preset['program']})"
        )

    os.makedirs(OUTPUT_MIDI_DIRECTORY, exist_ok=True)
    max_length = float(df["Length"].max())
    layer_summaries = []
    note_ideas_by_layer = []
    for layer_index, layer in enumerate(layers):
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
            snapshot_sections,
            NOTE_TIMING_JITTER_SEED + layer_index,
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
            "  CC 61: packet length; CC 47: inverse inter-packet gap; "
            "CC 40: one-second packet rate; CC 4: 10-second packet density."
        )
        play_midi(
            note_ideas_by_layer,
            df,
            timeline_scale,
            automation,
            midi_port,
            snapshot_sections,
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
    parser.add_argument(
        "csv_file",
        nargs="?",
        help="Path to the Wireshark CSV file.",
    )
    parser.add_argument(
        "--midi-port",
        help="Also play the arrangement through this MIDI output port.",
    )
    parser.add_argument(
        "--learn-cc",
        type=int,
        choices=tuple(CONTROL_CHANGE_NUMBERS.values()),
        help="Send a test CC for Reaktor MIDI Learn (requires --midi-port).",
    )
    args = parser.parse_args()
    if args.learn_cc is not None:
        if args.csv_file:
            parser.error("Do not provide a CSV file with --learn-cc.")
        if not args.midi_port:
            parser.error("--learn-cc requires --midi-port.")
        test_midi_cc(args.midi_port, args.learn_cc)
    else:
        if not args.csv_file:
            parser.error("Provide a CSV file unless using --learn-cc.")
        main(args.csv_file, args.midi_port)