"""Command line: `python -m serin_mock serve|dump`.

serve   run a mock controller until interrupted
dump    write fixtures/wire/<shape>/common.json and replay.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
from pathlib import Path

from .fixtures import FIXTURES_DIR, SHAPES, load_fixture
from .state import Controller

# Members that move with the clock. `dump` fixes the boot's random values
# and rounds the clock, so the committed files are stable.
FIXED_NONCE = "0123456789abcdef"


def stable(message: dict[str, object]) -> dict[str, object]:
    out = dict(message)
    if "now_us" in out:
        out["now_us"] = 0
    if "adm_ms" in out:
        out["adm_ms"] = 300000
    age = out.get("age_us")
    if isinstance(age, int):
        out["age_us"] = round(age / 1_000_000) * 1_000_000
    return out


def dump(out_dir: Path) -> list[Path]:
    """Write the wire documents of each fixture; return the files written."""
    written = []
    for shape in SHAPES:
        controller = Controller(load_fixture(shape))
        controller.epoch, controller.boot_nonce = 1, FIXED_NONCE
        folder = out_dir / shape
        folder.mkdir(parents=True, exist_ok=True)
        common = folder / "common.json"
        common.write_text(json.dumps(controller.common(), indent=2) + "\n", encoding="utf-8")
        replay = folder / "replay.jsonl"
        lines = []
        for n, message in enumerate(controller.replay(), start=1):
            framed: dict[str, object] = {"t": message["t"], "n": n}
            framed.update((k, v) for k, v in stable(message).items() if k != "t")
            lines.append(json.dumps(framed, separators=(",", ":")))
        replay.write_text("\n".join(lines) + "\n", encoding="utf-8")
        txt = folder / "txt.json"
        txt.write_text(json.dumps(controller.txt(), indent=2) + "\n", encoding="utf-8")
        written += [common, replay, txt]
    return written


async def serve(args: argparse.Namespace) -> None:
    from .server import start_mock

    mock = await start_mock(
        args.fixture,
        host=args.host,
        port=args.port,
        heartbeat_s=args.heartbeat,
        generation_s=args.generation,
        command_delay_s=args.command_delay,
    )
    c = mock.controller
    print(f"Serin mock controller: {mock.url}  fixture={args.fixture}  auth={c.auth_mode}")
    if c.auth_mode == "token":
        password = mock.server.auth.password
        print("password-free" if password is None else f"password: {password}")
    print(f"TXT: {json.dumps(c.txt())}")
    try:
        await asyncio.Event().wait()
    finally:
        await mock.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="serin-mock", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve", help="run a mock controller")
    s.add_argument("--fixture", default="hub", help="hub, single, or a fixture file")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--heartbeat", type=float, default=30.0, help="seconds between heartbeats")
    s.add_argument("--generation", type=float, default=300.0, help="admission generation, s")
    s.add_argument("--command-delay", type=float, default=0.2, help="seconds a command takes")
    d = sub.add_parser("dump", help="write the wire documents of the fixtures")
    d.add_argument("--out", type=Path, default=FIXTURES_DIR / "wire")
    args = parser.parse_args(argv)
    if args.command == "dump":
        for path in dump(args.out):
            print(path)
        return
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(args))


if __name__ == "__main__":
    main()
