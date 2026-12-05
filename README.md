# AYO!

> **Work in progress.** AYO! is still very buggy. Expect frequent failures and rough edges.

A local macOS dashboard for Claude and Codex sessions. I built AYO! as a side project during my time at Via.

## Build and run

Requires macOS 13 or newer, Python 3.11 or newer, and the Xcode Command Line Tools.

```sh
./build.sh
./bin/ayo!
```

The build writes `build/AYO.app`. The launcher starts the Python server and opens the dashboard in the macOS app. To use a browser window, run `python3 -m ayo.server` from the repository root. The server listens on `127.0.0.1:8777` by default.

The dashboard uses local Claude and Codex session data. Its session view updates local agent hooks and can add a VS Code key binding for focusing approval prompts. The native app icon uses Atomic Marker when installed and falls back to the system font.

## Test

```sh
python3 -m unittest discover -s tests
```

Fira Mono is bundled under the [SIL Open Font License](fonts/OFL.txt). Its upstream source is the [Mozilla Fira repository](https://github.com/mozilla/Fira).
