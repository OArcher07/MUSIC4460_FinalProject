import zlib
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
NOTE_VELOCITY_SCALE = 0.5
DNS_BLIP_SECONDS = 0.1
DNS_BLIP_GAP_SECONDS = 0.14
TLS_CHORD_VELOCITY_SCALE = 0.6
NETWORK_COLLAPSE_VELOCITY_SCALE = 0.2
DURATION_SIZE_CURVE_POWER = 2.0
NOTE_TIMING_JITTER_SECONDS = 0.05
NOTE_TIMING_JITTER_SEED = 42
BREATH_MAX_NOTE_DROP = 0.4
BREATH_MAX_VELOCITY_REDUCTION = 0.35
BREATH_EVENT_TAIL_SECONDS = 1.5
BREATH_SNAPSHOT_WINDOW_SECONDS = 2.0
BREATH_SMOOTHING_SECONDS = 0.35
SLOW_SECTION_STRETCH_FACTOR = 1.5

# MIDI settings
BPM = 120
TICKS_PER_BEAT = 480
AUTOMATION_WINDOW_SECONDS = 10
PACKET_RATE_WINDOW_SECONDS = 1
CONTROL_UPDATE_INTERVAL_SECONDS = 0.02
CONTROL_SMOOTHING_SECONDS = 0.75
CONTROL_STATUS_INTERVAL_SECONDS = 1.0
PROGRAM_CHANGE_PAUSE_SECONDS = 0.5
SNAPSHOT_VOLUME_CC = 104
SNAPSHOT_FADE_SECONDS = 1.0
SNAPSHOT_FADE_STEP_SECONDS = 0.02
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

LAYER_PORTS = {
    "Pad Layer": "IAC Driver Bus 1",
    "Texture Layer": "IAC Driver Bus 1",
    "Main Traffic Layer": "IAC Driver Bus 2",
    "Scan Layer": "IAC Driver Bus 2",
    "Glitch Layer": "IAC Driver Bus 2",
}
DEFAULT_PORT_SETTINGS = {
    "flush_on_snapshot": True,
    "fade_on_snapshot": False,
    "smoothing_seconds": CONTROL_SMOOTHING_SECONDS,
    "controls": None,
    "send_program_change": True,
}
PORT_SETTINGS = {
    "IAC Driver Bus 1": {
        "flush_on_snapshot": True,
        "fade_on_snapshot": True,
        "smoothing_seconds": 2.5,
    },
    "IAC Driver Bus 2": {
        "fade_on_snapshot": True,
        "smoothing_seconds": 1.0,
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
        times = timedeltas.dt.total_seconds().to_numpy(dtype=float, copy=True)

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


def packet_to_pitch(length, destination):
    if length >= 1400:
        base = 36  # Pad
    elif length >= 800:
        base = 43  # Texture
    elif length >= 200:
        base = 48  # Main traffic
    elif length >= 90:
        base = 55  # Scan
    else:
        base = 60  # Glitch
    scale = [0, 2, 5, 7, 9]
    return base + scale[zlib.crc32(str(destination).encode()) % len(scale)]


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


def build_breath_curve(
    df,
    automation,
    timeline_scale,
    snapshot_sections,
    slow_windows,
    target_end_time,
):
    if (
        BREATH_EVENT_TAIL_SECONDS <= 0
        or BREATH_SNAPSHOT_WINDOW_SECONDS <= 0
        or BREATH_SMOOTHING_SECONDS <= 0
    ):
        raise ValueError("Breath timing settings must be greater than zero.")
    sample_interval = 0.1
    ticks_per_second = BPM / 60 * TICKS_PER_BEAT
    packet_ticks, packet_controls = prepare_packet_controls(
        df, timeline_scale, slow_windows
    )
    packet_times = packet_ticks / ticks_per_second
    capture_end_time = float(
        stretch_capture_times(
            [float(df["time_sec"].max())],
            timeline_scale,
            slow_windows,
        )[0]
    )
    automation_times = automation["time_sec"].to_numpy(dtype=float)
    snapshot_times = np.array(
        [section["start_time_sec"] for section in snapshot_sections],
        dtype=float,
    )
    curve_end_time = max(
        float(packet_times[-1]) if len(packet_times) else 0,
        float(automation_times[-1]) if len(automation_times) else 0,
        float(snapshot_times[-1]) if len(snapshot_times) else 0,
        target_end_time,
    )
    curve_end_time += 3 * max(
        BREATH_EVENT_TAIL_SECONDS,
        BREATH_SNAPSHOT_WINDOW_SECONDS,
        BREATH_SMOOTHING_SECONDS,
    )
    sample_times = np.arange(0, curve_end_time + sample_interval, sample_interval)
    breath = np.zeros(len(sample_times), dtype=float)

    if len(automation_times) > 1:
        density_values = automation["control_value_0_127"].to_numpy(dtype=float)
        lower_density, upper_density = np.quantile(
            density_values, [0.75, 0.95]
        )
        if upper_density > lower_density:
            density_at_samples = np.interp(
                sample_times,
                automation_times,
                density_values,
                left=density_values[0],
                right=density_values[-1],
            )
            density_at_samples[sample_times > capture_end_time] = 0
            density_breath = np.clip(
                (density_at_samples - lower_density)
                / (upper_density - lower_density),
                0,
                1,
            )
            breath = np.maximum(breath, density_breath)

    if len(packet_times) > 1 and packet_controls:
        largest_changes = np.zeros(len(packet_times) - 1, dtype=float)
        for values in packet_controls.values():
            largest_changes = np.maximum(
                largest_changes,
                np.abs(np.diff(np.asarray(values, dtype=float))),
            )
        packet_gaps = np.diff(packet_times)
        change_strengths = (
            np.clip(largest_changes / 48, 0, 1)
            * np.clip(0.5 / np.maximum(packet_gaps, 0.001), 0, 1)
        )
        change_samples = np.zeros(len(sample_times), dtype=float)
        sample_indexes = np.searchsorted(sample_times, packet_times[1:])
        sample_indexes = np.clip(sample_indexes, 0, len(sample_times) - 1)
        np.maximum.at(change_samples, sample_indexes, change_strengths)

        decay = np.exp(-sample_interval / BREATH_EVENT_TAIL_SECONDS)
        recent_change = 0.0
        for index, event_strength in enumerate(change_samples):
            recent_change = max(event_strength, recent_change * decay)
            breath[index] = max(breath[index], recent_change)

    for snapshot_time in snapshot_times:
        snapshot_breath = np.exp(
            -np.abs(sample_times - snapshot_time)
            / BREATH_SNAPSHOT_WINDOW_SECONDS
        )
        breath = np.maximum(breath, snapshot_breath)

    smoothing_radius = max(
        1, int(np.ceil(3 * BREATH_SMOOTHING_SECONDS / sample_interval))
    )
    offsets = np.arange(-smoothing_radius, smoothing_radius + 1) * sample_interval
    smoothing_kernel = np.exp(
        -0.5 * (offsets / BREATH_SMOOTHING_SECONDS) ** 2
    )
    smoothing_kernel /= smoothing_kernel.sum()
    padded_breath = np.pad(
        breath, smoothing_radius, mode="edge"
    )
    smoothed_breath = np.convolve(
        padded_breath, smoothing_kernel, mode="valid"
    )
    return sample_times, np.clip(smoothed_breath, 0, 1)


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
    slow_windows,
    target_end_time,
    breath_curve,
):
    if DURATION_SIZE_CURVE_POWER <= 0:
        raise ValueError("DURATION_SIZE_CURVE_POWER must be greater than zero.")
    if NOTE_TIMING_JITTER_SECONDS < 0:
        raise ValueError("NOTE_TIMING_JITTER_SECONDS cannot be negative.")
    if not 0 <= BREATH_MAX_NOTE_DROP <= 1:
        raise ValueError("BREATH_MAX_NOTE_DROP must be between 0 and 1.")
    if not 0 <= BREATH_MAX_VELOCITY_REDUCTION <= 1:
        raise ValueError(
            "BREATH_MAX_VELOCITY_REDUCTION must be between 0 and 1."
        )

    # A Mido file holds one or more tracks; ticks_per_beat sets their timing resolution.
    midi = MidiFile(ticks_per_beat=TICKS_PER_BEAT)
    track = MidiTrack()
    midi.tracks.append(track)
    # MIDI tempo is stored as microseconds per beat, which bpm2tempo converts.
    track.append(MetaMessage("set_tempo", tempo=bpm2tempo(BPM), time=0))

    events = []
    note_ideas = []
    rng = np.random.default_rng(timing_seed)
    playback_note_times = stretch_capture_times(
        notes_df["time_sec"].to_numpy(),
        timeline_scale,
        slow_windows,
    )
    collapse_windows = {
        window
        for section in snapshot_sections
        if section["snapshot"] == "network_collapse"
        for window in range(section["start_window"], section["end_window"])
    }
    for row, playback_note_time in zip(
        notes_df.itertuples(index=False), playback_note_times
    ):
        pitch = packet_to_pitch(row.Length, row.Destination)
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
        if capture_window in slow_windows:
            duration *= SLOW_SECTION_STRETCH_FACTOR
        jitter = rng.uniform(
            -NOTE_TIMING_JITTER_SECONDS,
            NOTE_TIMING_JITTER_SECONDS,
        )
        window_start = float(
            stretch_capture_times(
                [capture_window * AUTOMATION_WINDOW_SECONDS],
                timeline_scale,
                slow_windows,
            )[0]
        )
        window_end = float(
            stretch_capture_times(
                [(capture_window + 1) * AUTOMATION_WINDOW_SECONDS],
                timeline_scale,
                slow_windows,
            )[0]
        )
        note_time = min(
            max(window_start, float(playback_note_time) + jitter),
            max(window_start, window_end - 60 / (BPM * TICKS_PER_BEAT)),
        )
        breath_level = float(
            np.interp(note_time, breath_curve[0], breath_curve[1])
        )
        if rng.random() < BREATH_MAX_NOTE_DROP * breath_level:
            continue
        velocity = max(
            1,
            round(
                velocity
                * (1 - BREATH_MAX_VELOCITY_REDUCTION * breath_level)
            ),
        )
        # Protocol decides the gesture: each voice is
        # (delay in seconds, pitch, velocity, duration in seconds).
        protocol = str(getattr(row, "Protocol", "")).upper()
        if protocol == "DNS":
            # Two quick notes, rising a fifth.
            voices = [
                (0.0, pitch, velocity, DNS_BLIP_SECONDS),
                (DNS_BLIP_GAP_SECONDS, pitch + 7, velocity, DNS_BLIP_SECONDS),
            ]
        elif protocol.startswith("TLS"):
            # A soft open chord: root, fifth, octave.
            soft = max(1, round(velocity * TLS_CHORD_VELOCITY_SCALE))
            voices = [
                (0.0, pitch + interval, soft, duration)
                for interval in (0, 7, 12)
            ]
        else:
            voices = [(0.0, pitch, velocity, duration)]

        # Mido note_on and note_off messages start and stop each MIDI note.
        for delay, voice_pitch, voice_velocity, voice_duration in voices:
            voice_time = note_time + delay
            start_tick = round(voice_time * BPM / 60 * TICKS_PER_BEAT)
            end_tick = round(
                (voice_time + voice_duration) * BPM / 60 * TICKS_PER_BEAT
            )
            events.append(
                (start_tick, 1, Message("note_on", note=voice_pitch, velocity=voice_velocity))
            )
            events.append(
                (end_tick, 0, Message("note_off", note=voice_pitch, velocity=0))
            )
            note_ideas.append(
                {
                    "time_sec": voice_time,
                    "length_bytes": row.Length,
                    "pitch": voice_pitch,
                    "velocity": voice_velocity,
                    "duration_sec": voice_duration,
                }
            )

    previous_tick = 0
    # Mido message times are delta ticks since the prior message, not absolute ticks.
    for tick, _, message in sorted(events, key=lambda event: (event[0], event[1])):
        message.time = tick - previous_tick
        track.append(message)
        previous_tick = tick

    target_end_tick = round(target_end_time * BPM / 60 * TICKS_PER_BEAT)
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


def prepare_packet_controls(df, timeline_scale, slow_windows):
    ticks_per_second = BPM / 60 * TICKS_PER_BEAT
    packet_times = df["time_sec"].to_numpy(dtype=float)
    packet_ticks = np.rint(
        stretch_capture_times(packet_times, timeline_scale, slow_windows)
        * ticks_per_second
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


def get_port_settings(port_name):
    return {**DEFAULT_PORT_SETTINGS, **PORT_SETTINGS.get(port_name, {})}


def resolve_layer_ports(layer_labels, midi_port=None):
    if midi_port:
        return {label: midi_port for label in layer_labels}
    missing = [label for label in layer_labels if label not in LAYER_PORTS]
    if missing:
        raise ValueError("LAYER_PORTS has no entry for: " + ", ".join(missing))
    return {label: LAYER_PORTS[label] for label in layer_labels}


def send_snapshot_volume_fade(ports, start_value, end_value):
    steps = max(
        1, round(SNAPSHOT_FADE_SECONDS / SNAPSHOT_FADE_STEP_SECONDS)
    )
    delay = SNAPSHOT_FADE_SECONDS / steps
    for step in range(steps + 1):
        value = round(
            start_value + (end_value - start_value) * step / steps
        )
        for port in ports:
            port.send(
                Message(
                    "control_change",
                    channel=MIDI_CHANNEL,
                    control=SNAPSHOT_VOLUME_CC,
                    value=value,
                )
            )
        if step < steps:
            time.sleep(delay)


def play_midi(
    note_ideas_by_layer,
    layer_labels,
    df,
    timeline_scale,
    automation,
    layer_ports,
    snapshot_sections,
    slow_windows,
):
    ticks_per_second = BPM / 60 * TICKS_PER_BEAT
    if CONTROL_UPDATE_INTERVAL_SECONDS <= 0:
        raise ValueError("CONTROL_UPDATE_INTERVAL_SECONDS must be greater than zero.")
    if CONTROL_STATUS_INTERVAL_SECONDS <= 0:
        raise ValueError("CONTROL_STATUS_INTERVAL_SECONDS must be greater than zero.")
    if PROGRAM_CHANGE_PAUSE_SECONDS < 0:
        raise ValueError("PROGRAM_CHANGE_PAUSE_SECONDS cannot be negative.")
    if SNAPSHOT_FADE_SECONDS <= 0 or SNAPSHOT_FADE_STEP_SECONDS <= 0:
        raise ValueError("Snapshot fade timing settings must be greater than zero.")

    port_names = sorted({layer_ports[label] for label in layer_labels})
    settings = {name: get_port_settings(name) for name in port_names}
    for name, port_settings in settings.items():
        if port_settings["smoothing_seconds"] <= 0:
            raise ValueError(
                f"smoothing_seconds for {name} must be greater than zero."
            )

    control_interval_ticks = max(
        1, round(CONTROL_UPDATE_INTERVAL_SECONDS * ticks_per_second)
    )
    note_events = []
    for label, notes in zip(layer_labels, note_ideas_by_layer):
        port_name = layer_ports[label]
        for note in notes.itertuples(index=False):
            start_tick = round(note.time_sec * ticks_per_second)
            end_tick = round(
                (note.time_sec + note.duration_sec) * ticks_per_second
            )
            note_events.append(
                (
                    start_tick,
                    2,
                    port_name,
                    Message(
                        "note_on",
                        channel=MIDI_CHANNEL,
                        note=int(note.pitch),
                        velocity=int(note.velocity),
                    ),
                )
            )
            note_events.append(
                (
                    end_tick,
                    0,
                    port_name,
                    Message(
                        "note_off",
                        channel=MIDI_CHANNEL,
                        note=int(note.pitch),
                        velocity=0,
                    ),
                )
            )
    note_events.sort(key=lambda event: (event[0], event[1]))

    packet_ticks, packet_controls = prepare_packet_controls(
        df, timeline_scale, slow_windows
    )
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
    port_state = {}
    for name in port_names:
        allowed_controls = settings[name]["controls"]
        port_state[name] = {
            "smoothed": {
                control: float(value)
                for control, value in target_values.items()
                if allowed_controls is None or control in allowed_controls
            },
            "last_sent": {},
            "pending": {},
        }

    final_event_tick = max(
        note_events[-1][0] if note_events else 0,
        int(packet_ticks[-1]) if len(packet_ticks) else 0,
        density_events[-1][0] if density_events else 0,
        snapshot_events[-1][0] if snapshot_events else 0,
    )
    playback_end_tick = final_event_tick

    ports = {}
    active_notes = {}
    progress_line_open = False
    try:
        for name in port_names:
            ports[name] = open_output(name)

        initial_preset = SNAPSHOT_PRESETS["init"]
        for name in port_names:
            if settings[name]["send_program_change"]:
                ports[name].send(
                    Message(
                        "program_change",
                        channel=MIDI_CHANNEL,
                        program=initial_preset["program"],
                    )
                )
            if settings[name]["fade_on_snapshot"]:
                ports[name].send(
                    Message(
                        "control_change",
                        channel=MIDI_CHANNEL,
                        control=SNAPSHOT_VOLUME_CC,
                        value=127,
                    )
                )
        print(
            f"Using {initial_preset['name']} snapshot "
            f"(slot {initial_preset['slot']}, "
            f"MIDI program {initial_preset['program']}) "
            f"on {len(port_names)} port(s)"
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
                send_snapshot_volume_fade(
                    [ports[n] for n in port_names if settings[n]["fade_on_snapshot"]],
                    127, 0,
                )
                for key, count in list(active_notes.items()):
                    port_name, channel, pitch = key
                    if not settings[port_name]["flush_on_snapshot"]:
                        continue
                    for _ in range(count):
                        ports[port_name].send(
                            Message(
                                "note_off",
                                channel=channel,
                                note=pitch,
                                velocity=0,
                            )
                        )
                    del active_notes[key]
                time.sleep(PROGRAM_CHANGE_PAUSE_SECONDS / 2)
                for name in port_names:
                    if settings[name]["send_program_change"]:
                        ports[name].send(
                            Message(
                                "program_change",
                                channel=MIDI_CHANNEL,
                                program=preset["program"],
                            )
                        )
                time.sleep(PROGRAM_CHANGE_PAUSE_SECONDS / 2)
                send_snapshot_volume_fade(
                    [ports[n] for n in port_names if settings[n]["fade_on_snapshot"]],
                    0, 127,
                )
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
                for name, state in port_state.items():
                    smoothed = state["smoothed"]
                    if elapsed > 0:
                        alpha = 1 - np.exp(
                            -elapsed / settings[name]["smoothing_seconds"]
                        )
                        for control in smoothed:
                            smoothed[control] += alpha * (
                                target_values[control] - smoothed[control]
                            )
                    for control, value in smoothed.items():
                        midi_value = int(np.rint(np.clip(value, 0, 127)))
                        if state["last_sent"].get(control) != midi_value:
                            ports[name].send(
                                Message(
                                    "control_change",
                                    channel=MIDI_CHANNEL,
                                    control=control,
                                    value=midi_value,
                                )
                            )
                            state["last_sent"][control] = midi_value
                            state["pending"][control] = midi_value
                last_control_time = now
                control_end_sent = tick >= playback_end_tick
                any_pending = any(
                    state["pending"] for state in port_state.values()
                )
                if any_pending and (
                    now - last_control_report_time
                    >= CONTROL_STATUS_INTERVAL_SECONDS
                    or control_end_sent
                ):
                    if progress_line_open:
                        print()
                        progress_line_open = False
                    elapsed_play = tick / ticks_per_second
                    minutes = int(elapsed_play // 60)
                    for name, state in port_state.items():
                        if not state["pending"]:
                            continue
                        changes = ", ".join(
                            f"{CONTROL_NAMES[control]}={value}"
                            for control, value in state["pending"].items()
                        )
                        print(
                            f"{minutes:02d}:{elapsed_play % 60:05.2f} - "
                            f"[{name.replace('IAC Driver ', '')}] "
                            f"Dial changes: {changes}"
                        )
                        state["pending"].clear()
                    last_control_report_time = now
                next_control_tick = max(
                    next_control_tick + control_interval_ticks,
                    round((now - start_time) * ticks_per_second)
                    + control_interval_ticks,
                )
            else:
                _, _, port_name, message = note_events[note_index]
                note_key = (port_name, message.channel, message.note)
                held = active_notes.get(note_key, 0)
                if message.type == "note_on" and message.velocity > 0:
                    # Release a sounding copy first so voices don't stack.
                    if held:
                        ports[port_name].send(
                            Message(
                                "note_off",
                                channel=message.channel,
                                note=message.note,
                                velocity=0,
                            )
                        )
                    ports[port_name].send(message)
                    active_notes[note_key] = held + 1
                elif held > 1:
                    # A newer note on this pitch is still sounding.
                    active_notes[note_key] = held - 1
                else:
                    ports[port_name].send(message)
                    active_notes.pop(note_key, None)
                note_index += 1
    except KeyboardInterrupt:
        for (port_name, channel, pitch), count in active_notes.items():
            for _ in range(count):
                ports[port_name].send(
                    Message("note_off", channel=channel, note=pitch, velocity=0)
                )
        for name in port_names:
            if name in ports and settings[name]["fade_on_snapshot"]:
                ports[name].send(
                    Message(
                        "control_change",
                        channel=MIDI_CHANNEL,
                        control=SNAPSHOT_VOLUME_CC,
                        value=127,
                    )
                )
        raise
    finally:
        if progress_line_open:
            print()
        for port in ports.values():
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


def stretch_capture_times(capture_times, timeline_scale, slow_windows):
    values = np.atleast_1d(np.asarray(capture_times, dtype=float))
    slow_window_numbers = np.array(sorted(slow_windows), dtype=int)
    if slow_window_numbers.size == 0:
        return values * timeline_scale

    current_windows = np.floor(
        values / AUTOMATION_WINDOW_SECONDS
    ).astype(int)
    completed_slow_windows = np.searchsorted(
        slow_window_numbers, current_windows, side="left"
    )
    in_slow_window = np.isin(current_windows, slow_window_numbers)
    partial_slow_window = np.where(
        in_slow_window,
        values - current_windows * AUTOMATION_WINDOW_SECONDS,
        0,
    )
    extra_capture_time = (
        completed_slow_windows * AUTOMATION_WINDOW_SECONDS
        + partial_slow_window
    )
    return (
        values
        + extra_capture_time * (SLOW_SECTION_STRETCH_FACTOR - 1)
    ) * timeline_scale


def identify_snapshot_sections(df, timeline_scale):
    (
        metrics,
        volume_cutoff,
        quiet_cutoff,
        median_packet_count,
        destination_cutoff,
    ) = analyze_capture_windows(df)
    slow_windows = set(
        metrics.index[
            metrics["packet_count"] < median_packet_count
        ].astype(int)
    )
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

        start_capture_time = window * AUTOMATION_WINDOW_SECONDS
        end_capture_time = (window + 1) * AUTOMATION_WINDOW_SECONDS
        start_time = float(
            stretch_capture_times(
                [start_capture_time], timeline_scale, slow_windows
            )[0]
        )
        end_time = float(
            stretch_capture_times(
                [end_capture_time], timeline_scale, slow_windows
            )[0]
        )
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
            float(
                stretch_capture_times(
                    [float(df["time_sec"].max())],
                    timeline_scale,
                    slow_windows,
                )[0]
            ),
        )
    return sections, slow_windows


def build_midi_layers(df):
    # Pad + Texture play through the pad instance (Bus 1), so their notes
    # need to be long enough for the slow attack to open up.
    # Traffic, Scan and Glitch play through the original FM4 (Bus 2).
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
            "min_duration": 4.0,   # was 2.0
            "max_duration": 8.0,   # was 6.0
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


def write_automation(df, output_path, timeline_scale, slow_windows):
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
        capture_time = bin_number * AUTOMATION_WINDOW_SECONDS
        rows.append(
            {
                "time_sec": float(
                    stretch_capture_times(
                        [capture_time], timeline_scale, slow_windows
                    )[0]
                ),
                "packet_count": int(packet_count),
                "density_level_0_10": round(intensity * 10, 2),
                "control_value_0_127": round(intensity * 127),
            }
        )
    automation = pd.DataFrame(rows)
    automation.to_csv(output_path, index=False)
    return automation


def main(csv_file, midi_port=None, play=False):
    if PACKET_SKIP < 1:
        raise ValueError("PACKET_SKIP must be at least 1.")
    if AUTOMATION_WINDOW_SECONDS <= 0:
        raise ValueError("AUTOMATION_WINDOW_SECONDS must be greater than zero.")
    if SLOW_SECTION_STRETCH_FACTOR < 1:
        raise ValueError("SLOW_SECTION_STRETCH_FACTOR must be at least 1.")

    df = load_capture(csv_file)
    layers = build_midi_layers(df)
    layer_labels = [layer["label"] for layer in layers]
    timeline_scale = calculate_timeline_scale(layers)
    snapshot_sections, slow_windows = identify_snapshot_sections(
        df, timeline_scale
    )
    base_capture_end = float(df["time_sec"].max()) * timeline_scale
    stretched_capture_end = float(
        stretch_capture_times(
            [float(df["time_sec"].max())],
            timeline_scale,
            slow_windows,
        )[0]
    )
    target_end_time = TARGET_COMPOSITION_SECONDS + max(
        0, stretched_capture_end - base_capture_end
    )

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
    print(
        f"Low-packet windows: {len(slow_windows)}; "
        f"local stretch: {SLOW_SECTION_STRETCH_FACTOR:.1f}x"
    )

    os.makedirs(OUTPUT_MIDI_DIRECTORY, exist_ok=True)
    max_length = float(df["Length"].max())
    automation = write_automation(
        df, OUTPUT_AUTOMATION, timeline_scale, slow_windows
    )
    breath_curve = build_breath_curve(
        df,
        automation,
        timeline_scale,
        snapshot_sections,
        slow_windows,
        target_end_time,
    )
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
            slow_windows,
            target_end_time,
            breath_curve,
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

    if midi_port or play:
        layer_ports = resolve_layer_ports(layer_labels, midi_port)
        print(
            "Playing to: "
            + "; ".join(
                f"{label} -> {port}" for label, port in layer_ports.items()
            )
            + f" (approximately {target_end_time:.1f} seconds before "
            "snapshot pauses)."
        )
        print(
            "  CC 61: packet length; CC 47: inverse inter-packet gap; "
            "CC 40: one-second packet rate; CC 4: 10-second packet density."
        )
        play_midi(
            note_ideas_by_layer,
            layer_labels,
            df,
            timeline_scale,
            automation,
            layer_ports,
            snapshot_sections,
            slow_windows,
        )

    print("Wireshark capture mapped to aligned MIDI layers")
    print(f"  Packets analyzed: {len(df):,}")
    print(f"  Capture duration: {df['time_sec'].max():.1f} seconds")
    print(f"  Packet rhythm stretch: {timeline_scale:.2f}x")
    print(f"  Base composition target: {TARGET_COMPOSITION_SECONDS} seconds")
    print(f"  Target plus slow-section stretch: {target_end_time:.1f} seconds")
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
        help="Send every layer to this single MIDI output port.",
    )
    parser.add_argument(
        "--play",
        action="store_true",
        help="Play layers using the per-layer ports configured in LAYER_PORTS.",
    )
    parser.add_argument(
        "--learn-cc",
        type=int,
        choices=tuple(CONTROL_CHANGE_NUMBERS.values()) + (SNAPSHOT_VOLUME_CC,),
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
        main(args.csv_file, args.midi_port, args.play)