"""Entry point: GUI by default; `python -m mirrorvoice <cmd>` for headless use.

  gui                      control panel (default)
  cli                      terminal-style front end (coloured log + subtitle bar)
  run [--key value ...]    headless engine using saved settings (overrides by flag)
  devices                  list audio devices
  download                 download models for the current settings
  update                   check GitHub Releases and install a newer version
  diagnose [--with-text]   write the 诊断包 (machine, settings, figures per meeting) and say where it is
"""
from __future__ import annotations

import argparse
import signal
import sys
import time


def _cmd_run(args) -> None:
    from .config import Settings
    from .engine import Engine

    s = Settings.load()
    for kv in args.set or []:
        k, v = kv.split("=", 1)
        cur = getattr(s, k)
        setattr(s, k, type(cur)(v) if not isinstance(cur, bool) else v.lower() in ("1", "true", "yes"))

    def emit(kind, **d):
        if kind != "level":
            print(time.strftime("%H:%M:%S"), kind, d, flush=True)

    eng = Engine(emit)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    eng.start(s)
    try:
        while eng.running:
            time.sleep(0.3)
    except KeyboardInterrupt:
        pass
    finally:
        eng.stop()


def _cmd_devices(_args) -> None:
    from .audio import list_devices

    print("输入:", list_devices("input"))
    print("输出:", list_devices("output"))


def _cmd_download(_args) -> None:
    from . import models
    from .config import Settings

    for m in models.required(Settings.load().quality):
        last = [0]

        def p(title, done, total):
            if done - last[0] > 50 << 20 or done >= total:
                print(f"{title}: {done >> 20}/{total >> 20} MB", flush=True)
                last[0] = done
        models.download(m, p)
    print("done")


def _mb(n: int) -> str:
    return f"{n / 1048576:.1f} MB" if n < 100 << 20 else f"{n >> 20} MB"


def _cmd_update(_args) -> None:
    from . import __version__, updater

    try:
        rel = updater.check()
    except Exception as e:  # noqa: BLE001 — network/certificate problems: one readable line
        sys.exit(f"检查更新失败：{getattr(e, 'reason', e)}")
    if rel is None:
        print(f"已是最新版本 v{__version__}")
        return
    kind = "补丁" if rel.kind == "patch" else "安装包"
    print(f"发现新版本 v{rel.version}（当前 v{__version__}），开始下载{kind} {rel.asset_name}（{_mb(rel.size)}）")
    last = [-10]

    def p(done, total):
        pct = int(100 * done / max(total, 1))
        if pct >= last[0] + 10 or done == total:
            last[0] = pct
            print(f"  {pct}%  {_mb(done)}/{_mb(total)}", flush=True)
    try:
        path = updater.download(rel, p)
    except updater.UpdateBusy as e:
        sys.exit(str(e))
    if not updater.can_self_install():
        print(f"已下载到 {path}（从源码运行，请手动安装）")
        return
    updater.install(path, rel)
    print("正在安装，完成后会自动重新打开翻了么")


def _cmd_diagnose(args) -> None:
    from . import diagnose

    path = diagnose.build(with_text=args.with_text)
    print(f"诊断包已生成：{path}")
    print("包含对话内容（原始日志、最近的会议记录、术语表）" if args.with_text
          else "不含对话内容：日志里说过的话都已替换成长度。需要分析翻译质量时加 --with-text")


def _utf8_console() -> None:
    """Windows consoles default to a legacy code page (cp1252/cp936): printing Chinese crashed."""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:  # noqa: BLE001 — no console (windowed exe)
            pass
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


def main() -> None:
    _utf8_console()
    try:
        from .updater import take_over

        take_over()  # Windows, right after a patch: the app that installed it is still closing (wait for it first)
    except Exception:  # noqa: BLE001
        pass
    try:
        from .updater import cleanup_downloads

        cleanup_downloads()
    except Exception:  # noqa: BLE001 — housekeeping must never block startup
        pass
    try:
        from . import patches

        patches.cleanup()
    except Exception:  # noqa: BLE001
        pass
    if len(sys.argv) == 1 or sys.argv[1] in ("gui", "cli") or sys.argv[1].startswith("-psn"):
        from .ui.app import run_gui

        sys.exit(run_gui())
    p = argparse.ArgumentParser(prog="mirrorvoice")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--set", action="append", help="override a setting, e.g. --set mic=外置麦克风")
    r.set_defaults(fn=_cmd_run)
    sub.add_parser("devices").set_defaults(fn=_cmd_devices)
    sub.add_parser("download").set_defaults(fn=_cmd_download)
    sub.add_parser("update").set_defaults(fn=_cmd_update)
    d = sub.add_parser("diagnose")
    d.add_argument("--with-text", action="store_true", help="include what was said (raw log, meeting records, glossary)")
    d.set_defaults(fn=_cmd_diagnose)
    a = p.parse_args()
    from .patches import confirm_boot

    confirm_boot()  # a command-line start that got this far started fine
    a.fn(a)


if __name__ == "__main__":
    main()
