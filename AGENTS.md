# Repository Guidelines

## Project Structure & Module Organization
DouyinLiveRecorder is a Python 3.10+ application. All capture logic lives in `src/` (spider, stream, room, utils, logger, `http_clients`, `javascript`). `main.py` drives the CLI recorder, `demo.py` is the quick harness for tinkering, and `msg_push.py` handles notification workflows. Config files stay in `config/` with automated backups in `backup_config/`; runtime logs and recorder output land in `logs/` and `downloads/` respectively. Docker manifests, the FFmpeg installer, and lightweight UI assets remain at the repo root so packaging stays simple.

## Build, Test, and Development Commands
- `python -m venv .venv && source .venv/bin/activate` — create and enter a local environment.
- `uv sync` or `pip install -r requirements.txt` — install project dependencies.
- `python ffmpeg_install.py` — fetch FFmpeg on Linux/macOS hosts that lack it.
- `python main.py` or `uv run main.py` — run the watcher; execute `python demo.py` for module-level smoke tests.
- `docker build -t douyin-live-recorder:latest . && docker-compose up -d` — build and start the containerized stack; stop with `docker-compose stop`.

## Coding Style & Naming Conventions
Use 4-space indentation, `snake_case` for functions/modules, `PascalCase` for classes, and descriptive config keys (e.g., `douyin_proxy_addr`). Prefer type hints, early returns, and `loguru` logging with contextual fields. The repo does not enforce a formatter, but running `ruff --fix` or `black` locally keeps diffs minimal and readable.

## Testing Guidelines
There is no dedicated `tests/` package yet. Validate parser or platform tweaks with `python demo.py`, then run `python main.py` against sample entries in `config/URL_config.ini` to ensure recording, slicing, and notifications still work. Attach relevant snippets from `logs/latest.log`, and confirm freshly generated files under `downloads/<platform>/` play correctly before opening a PR.

## Commit & Pull Request Guidelines
Follow the conventional prefixes already in history (`feat:`, `fix:`, `docs:`, `chore:`). Keep subjects under ~70 characters and describe rationale plus rollback hints in the body when needed. PRs should link issues, summarize behavior changes, list the commands you executed (install, `python main.py`, docker build, etc.), and include screenshots or payload snippets whenever UI strings or push templates change. Update `README.md` or sample configs whenever defaults or flags shift.

## Security & Configuration Tips
Never commit real cookies, proxy credentials, or webhook URLs; rely on environment variables or ignored overrides. Document new options via comments in `config/config.ini`, and route sensitive proxy or throttling logic through `proxy.py` or helper modules so reviewers can reason about the impact quickly.
