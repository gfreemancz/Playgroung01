import collections
import dataclasses
import difflib
import json
import math
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, scrolledtext

STARTED_AT = time.perf_counter()


def console(text):
    # sys.stdout is None under pythonw.exe.
    if sys.stdout is not None:
        print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


console("Voice Commander starting: loading audio libraries...")

import keyboard  # noqa: E402
import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402

# faster_whisper is slow to import; it is loaded on the transcriber thread after the window opens.
WhisperModel = None


# ============================================================
# Configuration
# ============================================================

CONFIG_FILE = Path(__file__).resolve().with_name("commands.json")

SAMPLE_RATE = 16000
CHANNELS = 1
# Average time per command on this PC: tiny.en ~0.5 s, base.en ~1 s, small.en ~2.5 s.
# Listing the command phrases in the prompt keeps the small models accurate.
DEFAULT_MODEL_NAME = "tiny.en"

# Continuous listening cuts the audio into utterances: a 50 ms block counts as speech when its
# RMS is at least SPEECH_RMS and NOISE_FACTOR x the tracked background level.
SPEECH_RMS = 0.01
NOISE_FACTOR = 3.0
END_SILENCE_SECONDS = 0.5      # silence that ends an utterance
MIN_SPEECH_SECONDS = 0.2       # shorter bursts (clicks, bumps) are ignored
MAX_UTTERANCE_SECONDS = 6      # long speech is cut and transcribed in pieces
LEVEL_LOG_SECONDS = 2          # mic level summary interval in the detailed log
# Utterances waiting for transcription; older ones are dropped if transcription falls behind.
SEGMENT_QUEUE_LIMIT = 2
# Whisper's encoder scales poorly beyond ~8 threads; keep cores free for capture/GUI/keys.
TRANSCRIBE_CPU_THREADS = max(1, min(8, (os.cpu_count() or 2) - 1))

DEFAULT_PTT_HOTKEY = "f12"
PTT_MIN_SECONDS = 0.3
PTT_MAX_SECONDS = 10
PTT_PREROLL_SECONDS = 0.3
RECORD_BLOCK_FRAMES = SAMPLE_RATE // 20


def normalize_phrase(phrase):
    phrase = re.sub(r"[^\w\s]", " ", phrase.casefold())
    return " ".join(phrase.split())


def load_config(config_file):
    """Return (commands, settings) from either {"settings", "commands"} or a flat command map."""
    with config_file.open("r", encoding="utf-8") as command_file:
        raw = json.load(command_file)

    if not isinstance(raw, dict):
        raise ValueError("The commands file must contain a JSON object.")

    if "commands" in raw and set(raw) <= {"settings", "commands"}:
        settings = parse_settings(raw.get("settings", {}))
        commands = raw["commands"]
        if not isinstance(commands, dict):
            raise ValueError("'commands' must be a JSON object.")
    else:
        settings = parse_settings({})
        commands = raw

    return parse_commands(commands), settings


def parse_settings(raw):
    if not isinstance(raw, dict):
        raise ValueError("'settings' must be a JSON object.")

    unknown = set(raw) - {"push_to_talk_key", "model"}
    if unknown:
        raise ValueError(f"Unknown settings: {', '.join(sorted(unknown))}")

    hotkey = raw.get("push_to_talk_key", DEFAULT_PTT_HOTKEY)
    if hotkey is not None:
        if not isinstance(hotkey, str) or not hotkey.strip():
            raise ValueError("'push_to_talk_key' must be a key name or null.")
        hotkey = hotkey.strip().lower()
        if "+" in hotkey and hotkey != "+":
            raise ValueError("'push_to_talk_key' must be a single key, not a combination.")
        try:
            keyboard.key_to_scan_codes(hotkey)
        except ValueError:
            raise ValueError(f"Unknown push_to_talk_key {hotkey!r}.") from None

    model_name = raw.get("model", DEFAULT_MODEL_NAME)
    if not isinstance(model_name, str) or not model_name.strip():
        raise ValueError("'model' must be a Whisper model name, e.g. \"tiny.en\" or \"small\".")

    return {"push_to_talk_key": hotkey, "model": model_name.strip()}


def parse_commands(commands):
    if not isinstance(commands, dict):
        raise ValueError("Commands must be a JSON object.")

    normalized_commands = {}

    for phrase, action in commands.items():
        if not isinstance(phrase, str) or not phrase.strip():
            raise ValueError("Every command must have a non-empty phrase.")

        normalized_phrase = normalize_phrase(phrase)
        if normalized_phrase in normalized_commands:
            raise ValueError(
                f"Duplicate command phrase after normalization: {phrase!r}"
            )

        if not isinstance(action, dict):
            raise ValueError(f"Action for {phrase!r} must be an object.")

        action_types = set(action).intersection({"keys", "sequence"})
        if len(action_types) != 1 or len(action) != 1:
            raise ValueError(
                f"Action for {phrase!r} must contain exactly one of "
                "'keys' or 'sequence'."
            )

        if "keys" in action:
            if not isinstance(action["keys"], str) or not action["keys"].strip():
                raise ValueError(f"'keys' for {phrase!r} must be a non-empty string.")
        else:
            sequence = action["sequence"]
            if not isinstance(sequence, list) or not sequence:
                raise ValueError(f"'sequence' for {phrase!r} must be a non-empty list.")

            held_keys = set()
            for index, step in enumerate(sequence):
                context = f"step {index + 1} for {phrase!r}"
                if not isinstance(step, dict):
                    raise ValueError(f"{context} must be an object.")

                operations = set(step).intersection({"press", "down", "up"})
                if len(operations) != 1:
                    raise ValueError(
                        f"{context} must contain exactly one of 'press', 'down', or 'up'."
                    )

                operation = operations.pop()
                if not set(step).issubset({operation, "delay"}):
                    raise ValueError(f"{context} contains an unsupported field.")

                key = step[operation]
                if not isinstance(key, str) or not key.strip():
                    raise ValueError(f"The key in {context} must be a non-empty string.")

                if "delay" in step:
                    delay_ms = step["delay"]
                    if (
                        isinstance(delay_ms, bool)
                        or not isinstance(delay_ms, (int, float))
                        or delay_ms < 0
                        or (isinstance(delay_ms, float) and not math.isfinite(delay_ms))
                    ):
                        raise ValueError(
                            f"The delay in {context} must be a finite, non-negative number."
                        )

                normalized_key = key.casefold()
                if operation == "down":
                    if normalized_key in held_keys:
                        raise ValueError(f"{context} presses an already-held key.")
                    held_keys.add(normalized_key)
                elif operation == "up":
                    if normalized_key not in held_keys:
                        raise ValueError(f"{context} releases a key that is not held.")
                    held_keys.remove(normalized_key)

            if held_keys:
                raise ValueError(
                    f"Sequence for {phrase!r} leaves keys held: "
                    f"{', '.join(sorted(held_keys))}."
                )

        normalized_commands[normalized_phrase] = (phrase, action)

    return normalized_commands


def describe_input_device():
    device = sd.query_devices(kind="input")
    host_api = sd.query_hostapis(device["hostapi"])["name"]
    return (
        f"#{device['index']} {device['name']} ({host_api}, "
        f"{device['max_input_channels']} ch, "
        f"default {device['default_samplerate']:.0f} Hz)"
    )


class MicrophoneStream:
    """Keeps one input stream open; opening a stream per recording costs ~1 s of audio."""

    STALL_SECONDS = 3.0

    def __init__(self):
        self.stream = None
        self.blocks = queue.Queue()
        self.last_block_time = 0.0

    @property
    def is_open(self):
        return self.stream is not None

    def open(self):
        self.blocks = queue.Queue()
        stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="float32",
            blocksize=RECORD_BLOCK_FRAMES,
            callback=self._callback,
        )
        try:
            stream.start()
        except Exception:
            stream.close()
            raise
        self.last_block_time = time.monotonic()
        self.stream = stream

    def _callback(self, indata, frames, time_info, status):
        self.last_block_time = time.monotonic()
        self.blocks.put(indata.copy())

    def read(self, timeout):
        try:
            return self.blocks.get(timeout=timeout)
        except queue.Empty:
            return None

    def clear(self):
        while self.read(timeout=0) is not None:
            pass

    def stalled(self):
        return time.monotonic() - self.last_block_time > self.STALL_SECONDS

    def close(self):
        stream, self.stream = self.stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()


def execute_action(action, log=print, debug=None):
    debug = debug or (lambda _text: None)
    if "keys" in action:
        shortcut = action["keys"]
        log(f"Executing shortcut: {shortcut}")
        keyboard.press_and_release(shortcut)
        return

    held_keys = {}
    try:
        log("Executing sequence")

        for step in action["sequence"]:
            if "press" in step:
                key = step["press"]
                debug(f" PRESS {key}")
                keyboard.press_and_release(key)
            elif "down" in step:
                key = step["down"]
                debug(f" DOWN {key}")
                keyboard.press(key)
                held_keys[key.casefold()] = key
            elif "up" in step:
                key = step["up"]
                debug(f" UP {key}")
                keyboard.release(key)
                held_keys.pop(key.casefold(), None)

            delay_ms = step.get("delay", 0)
            if delay_ms > 0:
                debug(f" WAIT {delay_ms} ms")
                time.sleep(delay_ms / 1000.0)
    finally:
        for key in reversed(list(held_keys.values())):
            debug(f" RELEASE {key} (still held at end)")
            keyboard.release(key)


def command_prompt(commands):
    """Prompt listing the command phrases, which biases Whisper towards recognizing them."""
    return "Commands: " + ", ".join(phrase for phrase, _ in commands.values()) + "."


def transcribe(model, audio, prompt=None, details=None):
    """Return the normalized text; if details is a list, append (text, no_speech, logprob)."""
    segments, _ = model.transcribe(
        audio[:, 0].astype(np.float32, copy=False),
        beam_size=1,
        language="en",
        initial_prompt=prompt,
        without_timestamps=True,
        condition_on_previous_text=False,
    )
    segments = list(segments)
    if details is not None:
        details.extend(
            (segment.text.strip(), segment.no_speech_prob, segment.avg_logprob)
            for segment in segments
        )
    return normalize_phrase(" ".join(segment.text for segment in segments))


def closest_command(text, commands):
    """Return (phrase, similarity 0..1) of the command most similar to text."""
    best = max(
        commands,
        key=lambda known: difflib.SequenceMatcher(None, text, known).ratio(),
        default=None,
    )
    if best is None:
        return None, 0.0
    return commands[best][0], difflib.SequenceMatcher(None, text, best).ratio()

@dataclasses.dataclass
class Segment:
    audio: np.ndarray
    start_frame: int
    end_frame: int
    push_to_talk: bool
    queued_at: float = 0.0

class SegmentQueue:
    """Hands audio from capture to transcription. Continuous windows are dropped oldest-first
    when transcription falls behind; push-to-talk segments are never dropped and go first."""

    def __init__(self, max_continuous):
        self.max_continuous = max_continuous
        self.items = collections.deque()
        self.condition = threading.Condition()

    def put(self, segment):
        dropped = 0
        segment.queued_at = time.perf_counter()
        with self.condition:
            if not segment.push_to_talk:
                continuous = [item for item in self.items if not item.push_to_talk]
                while len(continuous) >= self.max_continuous:
                    self.items.remove(continuous.pop(0))
                    dropped += 1
            self.items.append(segment)
            self.condition.notify()
        return dropped

    def drop_continuous(self):
        with self.condition:
            self.items = collections.deque(item for item in self.items if item.push_to_talk)

    def get(self, timeout):
        with self.condition:
            if not self.condition.wait_for(lambda: self.items, timeout=timeout):
                return None
            for item in self.items:
                if item.push_to_talk:
                    self.items.remove(item)
                    return item
            return self.items.popleft()


class VoiceEngine:
    """Capture and transcription run in separate threads so the microphone is read without gaps.

    CTranslate2 (inside faster-whisper) releases the GIL while decoding, so transcription runs
    on other CPU cores in parallel with capture. Capture cuts speech into utterances, so
    silence is never transcribed and a command is transcribed exactly once.
    """

    def __init__(
        self, commands, messages, action_runner, model_name=DEFAULT_MODEL_NAME, verbose=None
    ):
        self.commands = commands
        self.model_name = model_name
        self.messages = messages
        self.action_runner = action_runner
        # Set = detailed logging; shared with the GUI checkbox.
        self.verbose = verbose or threading.Event()
        self.listening = threading.Event()
        self.ptt = threading.Event()
        self.stopping = threading.Event()
        self.model_ready = threading.Event()
        self.segments = SegmentQueue(max_continuous=SEGMENT_QUEUE_LIMIT)
        self.threads = [
            threading.Thread(target=self.capture_loop, name="audio-capture", daemon=True),
            threading.Thread(target=self.transcribe_loop, name="transcriber", daemon=True),
        ]

    def start(self):
        for thread in self.threads:
            thread.start()

    def is_alive(self):
        return any(thread.is_alive() for thread in self.threads)

    def log(self, text):
        self.messages.put(("log", text))

    def debug(self, text):
        if self.verbose.is_set():
            self.messages.put(("log", f"[detail] {text}"))

    def log_input_device(self):
        try:
            self.log(f"Input device: {describe_input_device()}")
        except Exception as error:
            self.log(f"Input device: unavailable ({error})")

    # ---------------------------------------------------------------- capture thread

    def capture_loop(self):
        mic = MicrophoneStream()
        try:
            while not self.model_ready.wait(timeout=0.1):
                if self.stopping.is_set():
                    return
            open_error = None
            while not self.stopping.is_set():
                if not mic.is_open:
                    try:
                        mic.open()
                    except Exception as error:
                        if str(error) != open_error:
                            self.log(f"Cannot open microphone (retrying): {error}")
                            open_error = str(error)
                        self.stopping.wait(2.0)
                        continue
                    open_error = None
                    self.log_input_device()

                try:
                    self.capture_from(mic)
                except RuntimeError as error:
                    self.log(f"Recording error: {error} Reopening microphone.")
                    mic.close()
                    self.stopping.wait(1.0)
        except Exception as error:
            self.messages.put(("fatal", f"Audio capture stopped: {error}"))
        finally:
            self.messages.put(("ptt", False))
            try:
                mic.close()
            except Exception as error:
                self.log(f"Error closing microphone: {error}")

    def capture_from(self, mic):
        preroll_frames = int(PTT_PREROLL_SECONDS * SAMPLE_RATE)
        ptt_max_frames = int(PTT_MAX_SECONDS * SAMPLE_RATE)
        end_silence_frames = int(END_SILENCE_SECONDS * SAMPLE_RATE)
        max_utterance_frames = int(MAX_UTTERANCE_SECONDS * SAMPLE_RATE)
        min_speech_frames = int(MIN_SPEECH_SECONDS * SAMPLE_RATE)

        history = collections.deque()  # newest blocks covering the pre-roll
        history_frames = 0
        total_frames = 0
        noise_floor = SPEECH_RMS / NOISE_FACTOR
        utterance = None  # dict while continuous listening is collecting speech
        ptt_chunks = None
        ptt_start = 0
        ptt_wait_release = False
        level_frames = int(LEVEL_LOG_SECONDS * SAMPLE_RATE)
        level_count = 0
        level_sum = 0.0
        level_peak = 0.0

        def finish_ptt(reason):
            nonlocal ptt_chunks, ptt_wait_release
            self.messages.put(("ptt", False))
            chunks, ptt_chunks = ptt_chunks, None
            if reason == "stopping":
                return
            if reason == "limit":
                self.log(f"Push-to-talk: {PTT_MAX_SECONDS} s limit reached.")
                ptt_wait_release = True
            spoken = (total_frames - ptt_start) / SAMPLE_RATE
            if spoken < PTT_MIN_SECONDS:
                self.log("Push-to-talk: too short, ignored.")
                return
            self.log(f"Push-to-talk: captured {spoken:.1f} s.")
            audio = np.concatenate(chunks, axis=0)
            self.segments.put(Segment(audio, total_frames - len(audio), total_frames, True))
            self.debug(
                f"Queued push-to-talk segment {len(audio) / SAMPLE_RATE:.2f} s "
                f"(incl. {PTT_PREROLL_SECONDS} s pre-roll, queue {len(self.segments.items)})."
            )

        def finish_utterance(reason):
            nonlocal utterance
            current, utterance = utterance, None
            speech = current["speech_frames"] / SAMPLE_RATE
            if current["speech_frames"] < min_speech_frames:
                self.debug(
                    f"Ignored {speech:.2f} s sound burst (shorter than {MIN_SPEECH_SECONDS} s "
                    f"of speech, peak RMS {current['peak']:.4f})."
                )
                return
            audio = np.concatenate(current["chunks"], axis=0)
            dropped = self.segments.put(
                Segment(audio, total_frames - len(audio), total_frames, False)
            )
            self.debug(
                f"Speech end ({reason}): segment {len(audio) / SAMPLE_RATE:.2f} s, "
                f"speech {speech:.2f} s, peak RMS {current['peak']:.4f}, "
                f"queue {len(self.segments.items)}."
            )
            self.log(f"Speech detected ({len(audio) / SAMPLE_RATE:.1f} s), transcribing...")
            if dropped:
                self.log(
                    f"Transcription is falling behind; skipped {dropped} utterance(s). "
                    "A smaller \"model\" in the config would be faster."
                )

        try:
            while not self.stopping.is_set():
                if not self.ptt.is_set():
                    ptt_wait_release = False
                if ptt_chunks is not None and not self.ptt.is_set():
                    finish_ptt("released")
                elif ptt_chunks is None and self.ptt.is_set() and not ptt_wait_release:
                    self.messages.put(("ptt", True))
                    self.debug("Push-to-talk pressed; continuous speech in progress discarded.")
                    self.segments.drop_continuous()
                    utterance = None
                    ptt_chunks = list(tail_blocks(history, preroll_frames))
                    ptt_start = total_frames

                if mic.stalled():
                    raise RuntimeError("Input device stopped delivering audio.")
                block = mic.read(timeout=0.05)
                if block is None:
                    continue

                preroll = list(tail_blocks(history, preroll_frames))
                total_frames += len(block)
                history.append(block)
                history_frames += len(block)
                while history_frames - len(history[0]) >= preroll_frames:
                    history_frames -= len(history.popleft())

                if ptt_chunks is not None:
                    ptt_chunks.append(block)
                    if total_frames - ptt_start >= ptt_max_frames:
                        finish_ptt("limit")
                    continue

                rms = float(np.sqrt(np.mean(np.square(block))))
                threshold = max(SPEECH_RMS, NOISE_FACTOR * noise_floor)
                is_speech = rms >= threshold

                if self.verbose.is_set():
                    level_count += len(block)
                    level_sum += rms * len(block)
                    level_peak = max(level_peak, rms)
                    if level_count >= level_frames:
                        self.debug(
                            f"Mic level: avg RMS {level_sum / level_count:.4f}, "
                            f"peak {level_peak:.4f}, noise floor {noise_floor:.4f}, "
                            f"speech threshold {threshold:.4f}."
                        )
                        level_count, level_sum, level_peak = 0, 0.0, 0.0

                if utterance is None:
                    if not is_speech:
                        # Track background level so a noisy room doesn't count as speech.
                        noise_floor += 0.05 * (rms - noise_floor)
                        continue
                    if not self.listening.is_set():
                        continue
                    self.debug(
                        f"Speech start: RMS {rms:.4f} >= threshold {threshold:.4f} "
                        f"(noise floor {noise_floor:.4f})."
                    )
                    utterance = {
                        "chunks": preroll + [block],
                        "speech_frames": 0,
                        "silence_frames": 0,
                        "peak": 0.0,
                    }

                if not self.listening.is_set():
                    utterance = None
                    continue

                if utterance["chunks"][-1] is not block:
                    utterance["chunks"].append(block)
                utterance["peak"] = max(utterance["peak"], rms)
                if is_speech:
                    utterance["speech_frames"] += len(block)
                    utterance["silence_frames"] = 0
                else:
                    utterance["silence_frames"] += len(block)

                utterance_frames = sum(len(chunk) for chunk in utterance["chunks"])
                if utterance["silence_frames"] >= end_silence_frames:
                    finish_utterance(f"{END_SILENCE_SECONDS} s silence")
                elif utterance_frames >= max_utterance_frames:
                    finish_utterance(f"{MAX_UTTERANCE_SECONDS} s limit")
        finally:
            if ptt_chunks is not None:
                finish_ptt("stopping")

    # ------------------------------------------------------------ transcription thread

    def load_model(self):
        global WhisperModel
        if WhisperModel is None:
            self.messages.put(("status", "Loading speech recognition library..."))
            self.log("Loading speech recognition library (faster-whisper)...")
            started = time.perf_counter()
            from faster_whisper import WhisperModel as loaded_class

            WhisperModel = loaded_class
            self.log(f"Library loaded ({time.perf_counter() - started:.1f} s).")
            if self.stopping.is_set():
                return None

        self.messages.put(("status", f"Loading model '{self.model_name}'..."))
        self.log(f"Loading model '{self.model_name}' ({TRANSCRIBE_CPU_THREADS} CPU threads)...")
        started = time.perf_counter()
        options = dict(device="cpu", compute_type="int8", cpu_threads=TRANSCRIBE_CPU_THREADS)
        try:
            # Skips the online update check, which costs seconds (more behind a proxy).
            model = WhisperModel(self.model_name, local_files_only=True, **options)
        except Exception:
            self.messages.put(("status", f"Downloading model '{self.model_name}'..."))
            self.log(
                f"Model '{self.model_name}' not cached yet, downloading "
                "(one-time, may take minutes)..."
            )
            model = WhisperModel(self.model_name, **options)
        self.log(f"Model loaded ({time.perf_counter() - started:.1f} s).")
        return model

    def transcribe_loop(self):
        try:
            model = self.load_model()
            if model is None or self.stopping.is_set():
                return
            self.model_ready.set()
            self.messages.put(("ready", None))
            self.log(f"Ready - startup took {time.perf_counter() - STARTED_AT:.1f} s.")

            while not self.stopping.is_set():
                segment = self.segments.get(timeout=0.1)
                if segment is None:
                    continue
                if not segment.push_to_talk and not self.listening.is_set():
                    self.debug("Discarded queued speech: listening was disabled.")
                    continue

                kind = "push-to-talk" if segment.push_to_talk else "continuous"
                self.debug(
                    f"Transcribing {len(segment.audio) / SAMPLE_RATE:.2f} s {kind} segment "
                    f"(waited {time.perf_counter() - segment.queued_at:.2f} s in queue)."
                )
                details = [] if self.verbose.is_set() else None
                started = time.perf_counter()
                try:
                    recognized_text = transcribe(
                        model, segment.audio, command_prompt(self.commands), details
                    )
                except Exception as error:
                    self.log(f"Transcription error: {error}")
                    continue
                for text, no_speech, logprob in details or ():
                    self.debug(
                        f"Whisper raw: {text!r} (no-speech prob {no_speech:.2f}, "
                        f"avg log-prob {logprob:.2f})"
                    )
                if details == []:
                    self.debug("Whisper returned no segments (treated as non-speech).")
                self.handle_text(recognized_text, segment, time.perf_counter() - started)
        except Exception as error:
            self.stopping.set()
            self.messages.put(("fatal", str(error)))

    def handle_text(self, recognized_text, segment, elapsed):
        if not recognized_text:
            self.log(f"Heard nothing ({elapsed:.1f} s).")
            return

        self.log(f"Heard: {recognized_text} ({elapsed:.1f} s)")
        command = self.commands.get(recognized_text)
        if command is None:
            self.log("No matching command.")
            if self.verbose.is_set():
                phrase, similarity = closest_command(recognized_text, self.commands)
                if phrase is not None:
                    self.debug(
                        f"Closest command: {phrase!r} ({similarity:.0%} similar). "
                        "Commands must match exactly; add this wording as another phrase "
                        "in the config if it keeps happening."
                    )
            return
        if self.stopping.is_set() or not (segment.push_to_talk or self.listening.is_set()):
            self.debug("Match ignored: listening disabled or app closing.")
            return

        phrase, action = command
        self.log(f"Matched: {phrase}")
        self.action_runner.submit(phrase, action, source="Voice")


def tail_blocks(blocks, frame_count):
    """Return the newest blocks that together cover at least frame_count frames."""
    selected = []
    covered = 0
    for block in reversed(blocks):
        if covered >= frame_count:
            break
        selected.append(block)
        covered += len(block)
    return reversed(selected)

class ActionRunner(threading.Thread):
    """Runs voice and test actions one at a time, so long sequences never block listening."""

    def __init__(self, messages, verbose=None):
        super().__init__(name="action-runner", daemon=True)
        self.messages = messages
        self.verbose = verbose or threading.Event()
        self.requests = queue.Queue()

    def submit(self, phrase, action, source="Test"):
        self.requests.put((phrase, action, source))

    def stop(self):
        self.requests.put(None)

    def log(self, text):
        self.messages.put(("log", text))

    def debug(self, text):
        if self.verbose.is_set():
            self.messages.put(("log", f"[detail] {text}"))

    def run(self):
        while True:
            request = self.requests.get()
            if request is None:
                return
            phrase, action, source = request
            if source == "Test":
                self.log(f"Test: {phrase}")
            started = time.perf_counter()
            try:
                execute_action(action, log=self.log, debug=self.debug)
            except Exception as error:
                self.log(f"{source} action failed for {phrase!r}: {error}")
            else:
                self.debug(
                    f"{source} action {phrase!r} done in {time.perf_counter() - started:.2f} s."
                )

def make_window_non_activating(window):
    """Let clicks reach the window without taking focus from the app in front."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    GWL_EXSTYLE = -20
    WS_EX_NOACTIVATE = 0x08000000
    WS_EX_TOOLWINDOW = 0x00000080
    SWP_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
    user32.SetWindowLongW.restype = wintypes.LONG
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

    window.update_idletasks()
    hwnd = user32.GetParent(window.winfo_id())
    if not hwnd:
        return False
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
    user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, SWP_FLAGS)
    return True


class CommandTestWindow:
    def __init__(self, root, commands, run_action):
        self.run_action = run_action
        self.window = tk.Toplevel(root)
        self.window.title("Command tester")
        self.window.attributes("-topmost", True)
        self.window.resizable(False, False)

        non_activating = make_window_non_activating(self.window)
        hint = (
            "Focus the target app, then click a command."
            if non_activating
            else "This window takes focus on this platform."
        )
        tk.Label(self.window, text=hint, anchor="w").pack(fill="x", padx=8, pady=(8, 4))
        self.button_frame = tk.Frame(self.window)
        self.button_frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.rebuild(commands)

    def rebuild(self, commands):
        for child in self.button_frame.winfo_children():
            child.destroy()
        for phrase, action in commands.values():
            tk.Button(
                self.button_frame,
                text=f"{phrase}  [{describe_action(action)}]",
                anchor="w",
                takefocus=False,
                command=lambda p=phrase, a=action: self.run_action(p, a),
            ).pack(fill="x", pady=1)

    def exists(self):
        return bool(self.window.winfo_exists())

    def show(self):
        self.window.deiconify()
        self.window.lift()

    def destroy(self):
        self.window.destroy()


def describe_action(action):
    if "keys" in action:
        return action["keys"]
    steps = []
    for step in action["sequence"]:
        for operation in ("press", "down", "up"):
            if operation in step:
                prefix = "" if operation == "press" else f"{operation} "
                steps.append(f"{prefix}{step[operation]}")
    return ", ".join(steps)


class CommanderApp:
    POLL_MS = 100

    def __init__(self, root, commands, settings=None):
        self.root = root
        self.messages = queue.Queue()
        settings = settings or parse_settings({})
        self.verbose = threading.Event()
        self.action_runner = ActionRunner(self.messages, self.verbose)
        self.worker = VoiceEngine(
            commands, self.messages, self.action_runner, settings["model"], self.verbose
        )
        self.test_window = None
        self.closing = False
        self.ready = False
        self.ptt_recording = False
        self.hotkey_hooks = []
        self.ptt_hotkey = settings["push_to_talk_key"]

        root.title("Voice Commander")
        root.minsize(420, 300)
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.status_var = tk.StringVar(value="Starting...")
        tk.Label(root, textvariable=self.status_var, anchor="w").pack(
            fill="x", padx=8, pady=(8, 4)
        )

        buttons = tk.Frame(root)
        buttons.pack(fill="x", padx=8)
        self.toggle_button = tk.Button(
            buttons,
            text="Start listening",
            width=16,
            state="disabled",
            command=self.toggle_listening,
        )
        self.toggle_button.pack(side="left")
        self.ptt_button = tk.Button(
            buttons,
            text=self.ptt_button_text(),
            width=18,
            state="disabled",
        )
        self.ptt_button.pack(side="left", padx=(8, 0))
        self.ptt_button.bind("<ButtonPress-1>", self.on_ptt_button_press)
        self.ptt_button.bind("<ButtonRelease-1>", self.on_ptt_button_release)
        self.reload_button = tk.Button(
            buttons, text="Reload config", width=14, command=self.reload_config
        )
        self.reload_button.pack(side="left", padx=(8, 0))
        self.test_button = tk.Button(
            buttons, text="Test commands", width=14, command=self.open_test_window
        )
        self.test_button.pack(side="left", padx=(8, 0))
        self.exit_button = tk.Button(buttons, text="Exit", width=10, command=self.close)
        self.exit_button.pack(side="right")

        self.verbose_var = tk.BooleanVar(value=False)
        self.verbose_check = tk.Checkbutton(
            root,
            text="Detailed log (audio levels, Whisper output, key steps)",
            variable=self.verbose_var,
            command=self.toggle_verbose,
        )
        self.verbose_check.pack(anchor="w", padx=4, pady=(4, 0))

        self.log_view = scrolledtext.ScrolledText(root, height=14, state="disabled")
        self.log_view.pack(fill="both", expand=True, padx=8, pady=8)

        phrases = ", ".join(phrase for phrase, _ in commands.values())
        self.append_log(f"Loaded {len(commands)} commands: {phrases}")
        self.register_hotkey()
        self.worker.start()
        self.action_runner.start()
        self.root.after(self.POLL_MS, self.process_messages)

    def open_test_window(self):
        if self.closing:
            return
        if self.test_window is not None and self.test_window.exists():
            self.test_window.show()
            return
        self.test_window = CommandTestWindow(
            self.root, self.worker.commands, self.action_runner.submit
        )

    def ptt_button_text(self):
        if self.ptt_hotkey is None:
            return "Hold to talk"
        return f"Hold to talk ({self.ptt_hotkey.upper()})"

    def register_hotkey(self):
        if self.ptt_hotkey is None:
            self.append_log("Push-to-talk hotkey disabled in config; use the on-screen button.")
            return
        try:
            self.hotkey_hooks = [
                keyboard.on_press_key(self.ptt_hotkey, self.on_hotkey_press),
                keyboard.on_release_key(self.ptt_hotkey, self.on_hotkey_release),
            ]
        except Exception as error:
            self.unregister_hotkey()
            self.append_log(f"Push-to-talk hotkey {self.ptt_hotkey!r} unavailable: {error}")
            return
        self.append_log(
            f"Hold {self.ptt_hotkey.upper()} in any app for push-to-talk "
            "(the on-screen button moves focus to this window)."
        )

    def unregister_hotkey(self):
        for hook in self.hotkey_hooks:
            try:
                keyboard.unhook(hook)
            except (KeyError, ValueError):
                pass
        self.hotkey_hooks = []

    # Hotkey callbacks run on the keyboard hook thread; they only touch thread-safe Events.
    def on_hotkey_press(self, _event):
        if self.ready and not self.closing:
            self.worker.ptt.set()

    def on_hotkey_release(self, _event):
        self.worker.ptt.clear()

    def on_ptt_button_press(self, _event):
        if str(self.ptt_button["state"]) == "normal":
            self.worker.ptt.set()

    def on_ptt_button_release(self, _event):
        self.worker.ptt.clear()

    def refresh_status(self):
        if self.closing:
            return
        if self.ptt_recording:
            self.status_var.set("Push-to-talk: recording...")
        elif self.worker.listening.is_set():
            self.status_var.set("Listening...")
        else:
            self.status_var.set("Paused")

    def append_log(self, text):
        console(text)
        self.log_view.configure(state="normal")
        self.log_view.insert("end", f"{time.strftime('%H:%M:%S')} {text}\n")
        self.log_view.see("end")
        self.log_view.configure(state="disabled")

    def toggle_verbose(self):
        if self.verbose_var.get():
            self.verbose.set()
            self.append_log("Detailed logging enabled.")
            self.append_log(f"[detail] Model '{self.worker.model_name}', "
                            f"{TRANSCRIBE_CPU_THREADS} CPU threads.")
            self.append_log(f"[detail] Whisper prompt: {command_prompt(self.worker.commands)}")
        else:
            self.verbose.clear()
            self.append_log("Detailed logging disabled.")

    def toggle_listening(self):
        if self.worker.listening.is_set():
            self.worker.listening.clear()
            self.toggle_button.configure(text="Start listening")
            self.append_log("Listening disabled.")
        else:
            self.worker.listening.set()
            self.toggle_button.configure(text="Stop listening")
            self.append_log("Listening enabled.")
        self.refresh_status()

    def reload_config(self):
        try:
            commands, settings = load_config(CONFIG_FILE)
        except (OSError, ValueError) as error:
            self.append_log(f"Reload failed, keeping previous config: {error}")
            return

        # Rebinding the attribute is atomic, so the worker sees either the old or new set.
        self.worker.commands = commands
        if self.test_window is not None and self.test_window.exists():
            self.test_window.rebuild(commands)
        phrases = ", ".join(phrase for phrase, _ in commands.values())
        self.append_log(f"Reloaded {len(commands)} commands: {phrases}")

        if settings["model"] != self.worker.model_name:
            self.append_log(
                f"Model change to '{settings['model']}' takes effect after restarting the app."
            )

        if settings["push_to_talk_key"] != self.ptt_hotkey:
            self.unregister_hotkey()
            # Avoid a recording stuck "held" because the old key's release is no longer hooked.
            self.worker.ptt.clear()
            self.ptt_hotkey = settings["push_to_talk_key"]
            self.ptt_button.configure(text=self.ptt_button_text())
            self.register_hotkey()

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.unregister_hotkey()
        self.worker.listening.clear()
        self.worker.ptt.clear()
        self.worker.stopping.set()
        self.action_runner.stop()
        if self.test_window is not None and self.test_window.exists():
            self.test_window.destroy()
        self.toggle_button.configure(state="disabled")
        self.ptt_button.configure(state="disabled")
        self.reload_button.configure(state="disabled")
        self.test_button.configure(state="disabled")
        self.exit_button.configure(state="disabled")
        self.status_var.set("Closing... (finishing current step)")
        self.append_log("Shutting down...")

    def process_messages(self):
        while True:
            try:
                kind, payload = self.messages.get_nowait()
            except queue.Empty:
                break

            if kind == "log":
                self.append_log(payload)
            elif kind == "status" and not self.closing:
                self.status_var.set(payload)
            elif kind == "ready" and not self.closing:
                self.ready = True
                self.toggle_button.configure(state="normal")
                self.ptt_button.configure(state="normal")
                self.refresh_status()
            elif kind == "ptt":
                self.ptt_recording = payload
                if not self.closing:
                    self.ptt_button.configure(relief="sunken" if payload else "raised")
                self.refresh_status()
            elif kind == "fatal":
                self.append_log(f"Fatal error: {payload}")
                self.ready = False
                if not self.closing:
                    self.status_var.set("Error - see log")
                    self.toggle_button.configure(state="disabled")
                    self.ptt_button.configure(state="disabled")

        # Both threads may be mid-action holding keys; destroy only once they have finished.
        if self.closing and not self.worker.is_alive() and not self.action_runner.is_alive():
            self.root.destroy()
            return

        self.root.after(self.POLL_MS, self.process_messages)


def main():
    console("Opening window...")
    root = tk.Tk()
    try:
        commands, settings = load_config(CONFIG_FILE)
    except (OSError, ValueError) as error:
        console(f"Cannot load {CONFIG_FILE.name}: {error}")
        root.withdraw()
        messagebox.showerror("Voice Commander", f"Cannot load {CONFIG_FILE.name}:\n{error}")
        root.destroy()
        return

    CommanderApp(root, commands, settings)
    root.mainloop()


if __name__ == "__main__":
    main()
