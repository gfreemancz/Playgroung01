# Voice Commander

`commander.py` is a small desktop app that turns **spoken phrases into keyboard shortcuts**.
It listens to the microphone, transcribes speech **offline** with
[faster-whisper](https://github.com/SYSTRAN/faster-whisper) (OpenAI Whisper models running on the CPU),
and when the recognized text matches a configured phrase it sends the configured key
presses to the application that currently has focus.

Commands and settings are defined in [`commands.json`](commands.json), which must be in the
same folder as the script.

## Features

- **Two listening modes**
  - **Continuous listening**: an energy-based voice activity detector splits the microphone stream
    into utterances. It tracks the background noise level, ignores short clicks/bumps, and ends an
    utterance after 0.5 s of silence (maximum 6 s). Only speech is transcribed.
  - **Push-to-talk**: hold a global hotkey (default `F12`, configurable) in any application, or hold
    the on-screen button. Includes 0.3 s pre-roll, minimum 0.3 s and maximum 10 s of recording.
    Push-to-talk audio is always transcribed first and is never dropped.
- **Actions**
  - `keys`: a single shortcut such as `ctrl+c`.
  - `sequence`: a list of `press` / `down` / `up` steps with optional delays in milliseconds,
    for example holding `shift` while pressing `w` for one second. Keys still held when a sequence
    ends or fails are always released.
- **Accuracy helpers**: Whisper is prompted with the list of command phrases, which biases
  recognition towards them. Phrases are matched exactly after normalization (lower-case,
  punctuation removed, whitespace collapsed).
- **GUI (tkinter)**: start/stop listening, push-to-talk button, *Reload config* (no restart needed
  for commands or hotkey), *Test commands* window, and a log with an optional
  *Detailed log* mode (mic levels, raw Whisper output with probabilities, closest command for
  unmatched text, individual key steps).
- **Command tester**: on Windows the tester window does not take focus, so you can focus the
  target app and click a button to fire its action without speaking.
- **Robustness**: the microphone stream stays open and is reopened automatically if the device
  disappears or stalls. Capture, transcription, and action execution each run on their own thread,
  so long key sequences never block listening. If transcription falls behind, older continuous
  utterances are dropped.
- **Fast startup**: the window opens before the slow `faster_whisper` import. The model is loaded
  from the local cache without an online check and downloaded only the first time.

## Requirements

- **Python 3.9 or newer** (required by `faster-whisper`; tested with Python 3.11)
- A microphone
- Mainly intended for **Windows** (the non-activating tester window uses the Win32 API). It also
  runs on Linux with the notes below. On macOS the `keyboard` package has only limited support.

## Python module dependencies

### Third-party packages (install with pip)

| Module | pip package | Used for |
|---|---|---|
| `faster_whisper` | `faster-whisper` | Offline speech-to-text using Whisper models on CTranslate2 (CPU, int8) |
| `sounddevice` | `sounddevice` | Microphone capture (PortAudio bindings) |
| `numpy` | `numpy` | Audio buffers, RMS level calculation |
| `keyboard` | `keyboard` | Sending key presses and the global push-to-talk hotkey |

`faster-whisper` also installs its own dependencies automatically: `ctranslate2`,
`huggingface_hub`, `tokenizers`, `onnxruntime`, `av`, and `tqdm`. `sounddevice` installs `cffi`.

### Standard library modules (no installation needed)

`collections`, `dataclasses`, `difflib`, `json`, `math`, `os`, `queue`, `re`, `sys`,
`threading`, `time`, `pathlib`, `ctypes` (Windows only), and `tkinter` (`messagebox`, `scrolledtext`).

> `tkinter` is part of the standard library but is a separate system package on some Linux
> distributions (see below).

### Installation commands

Optional: create a virtual environment first:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # Windows PowerShell
# source .venv/bin/activate         # Linux / macOS
```

Install all third-party dependencies with one command:

```powershell
python -m pip install --upgrade pip
python -m pip install faster-whisper sounddevice numpy keyboard
```

Or install them one at a time:

```powershell
python -m pip install faster-whisper
python -m pip install sounddevice
python -m pip install numpy
python -m pip install keyboard
```

Linux only, for system libraries that pip does not install (Debian/Ubuntu example):

```bash
sudo apt install python3-tk libportaudio2
```

## Usage

1. Install the dependencies (see above).
2. Edit `commands.json` (see [Configuration](#configuration)).
3. Run the script from any folder:

   ```powershell
   python commander.py
   ```

   Or run it without a console window on Windows:

   ```powershell
   pythonw commander.py
   ```

   On Linux the `keyboard` package needs root: `sudo python3 commander.py`.

4. **First start:** the selected Whisper model is downloaded once from Hugging Face
   (`tiny.en` is about 75 MB) and cached in `~/.cache/huggingface/hub`. Later starts work offline.
   The status line shows *Loading...* / *Downloading...* until the model is ready.
5. When ready, either:
   - click **Start listening** and speak a command phrase, or
   - **hold the push-to-talk key** (from `commands.json`, e.g. `F9`) in any application, say the
     phrase, and release the key.
6. Focus the target application and say the command. The matched action is sent to the window
   that has focus.

### GUI controls

| Control | Description |
|---|---|
| **Start / Stop listening** | Turns continuous listening on or off (push-to-talk always works) |
| **Hold to talk (KEY)** | On-screen push-to-talk button. It moves focus to Voice Commander, so prefer the hotkey |
| **Reload config** | Re-reads `commands.json`. Command and hotkey changes apply immediately; a model change needs a restart. If the new file is invalid, the previous config is kept |
| **Test commands** | Opens a window with one button per command for running actions without speaking |
| **Detailed log** | Shows extra diagnostic output in the log |
| **Exit** | Stops threads safely (releases held keys) and closes the app |

### Tips

- Unmatched text is logged as `Heard: ...` / `No matching command.` Turn on **Detailed log**
  to see the closest command. If Whisper keeps hearing a different wording, add it as another phrase.
- If the log says *Transcription is falling behind*, use a smaller model.
- Typical time per command on a normal PC: `tiny.en` ~0.5 s, `base.en` ~1 s, `small.en` ~2.5 s.

## Configuration

`commands.json` has two optional top-level sections:

```json
{
    "settings": {
        "push_to_talk_key": "f9",
        "model": "tiny.en"
    },
    "commands": {
        "copy":  { "keys": "ctrl+c" },
        "paste": { "keys": "ctrl+v" },
        "comment": {
            "sequence": [
                { "press": "ctrl+k", "delay": 100 },
                { "press": "ctrl+c" }
            ]
        },
        "sprint forward": {
            "sequence": [
                { "down": "shift" },
                { "press": "w", "delay": 1000 },
                { "up": "shift" }
            ]
        }
    }
}
```

A flat object of commands without `settings` / `commands` is also accepted. In that case the
default settings are used.

### `settings`

| Key | Default | Description |
|---|---|---|
| `push_to_talk_key` | `"f12"` | A single key name from the `keyboard` package (e.g. `"f9"`, `"scroll lock"`). Combinations such as `ctrl+x` are not allowed. Use `null` to disable the hotkey |
| `model` | `"tiny.en"` | Whisper model name, e.g. `tiny.en`, `base.en`, `small.en`, `small`, `medium`, `large-v3` |

### `commands`

Each key is the **spoken phrase**, and each value is an object with **exactly one** of these fields:

- `"keys"`: a shortcut string in `keyboard` syntax, e.g. `"ctrl+shift+s"`, `"alt+tab"`, `"enter"`.
- `"sequence"`: a non-empty list of steps. Each step has exactly one of:
  - `"press"`: press and release a key or shortcut,
  - `"down"`: hold a key down,
  - `"up"`: release a key held by an earlier `down`,

  plus an optional `"delay"` (milliseconds, non-negative) to wait after the step.

Validation rules (checked on load and reload):

- Phrases must be unique after normalization (`"Copy!"` and `"copy"` count as duplicates).
- A sequence cannot `down` a key that is already held or `up` a key that is not held.
- Every key held with `down` must be released with `up` before the sequence ends.

## How it works (overview)

```
Microphone ─► MicrophoneStream (sounddevice, 16 kHz mono, 50 ms blocks)
                 │
                 ▼
   capture thread: VAD / push-to-talk ─► SegmentQueue (PTT first, drops oldest continuous)
                                             │
                                             ▼
   transcriber thread: faster-whisper (CPU, int8, prompt = command list)
                                             │  normalized text, exact phrase match
                                             ▼
   ActionRunner thread ─► keyboard.press / release ─► focused application
                                             │
   tkinter GUI (main thread) ◄── message queue (log, status, ready, ptt, fatal)
```

Main components in `commander.py`:

- `load_config` / `parse_settings` / `parse_commands`: read and validate `commands.json`.
- `MicrophoneStream`: keeps one input stream open and detects stalls.
- `VoiceEngine`: capture thread (speech detection, push-to-talk) and transcription thread
  (model loading, Whisper, command matching).
- `SegmentQueue`: bounded queue between the capture and transcription threads.
- `ActionRunner`: runs actions one at a time on a separate thread.
- `CommanderApp` / `CommandTestWindow`: tkinter user interface.

## Troubleshooting

| Problem | Possible fix |
|---|---|
| `Cannot load commands.json` dialog at startup | Fix the JSON syntax or the validation error shown in the message |
| `Cannot open microphone (retrying)` | Connect or enable a microphone and check Windows microphone privacy settings. The app retries automatically |
| `Push-to-talk hotkey ... unavailable` | Use another key name. On Linux, run as root |
| Keys are not received by some applications | Applications running as administrator ignore input from non-elevated processes. Run Voice Commander as administrator too |
| Model download fails behind a proxy | Set `HTTPS_PROXY`, or copy the model into the Hugging Face cache manually |
| Commands are recognized slowly or skipped | Use a smaller `model` (e.g. `tiny.en`) |
