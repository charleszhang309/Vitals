from importlib import import_module
import sys

if __name__ == "__main__":
    if sys.argv[1:] == ["--claude-hook"]:
        if not getattr(sys, "frozen", False):
            from pathlib import Path

            sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from mac_agent.claude_hook import main as claude_hook_main

        raise SystemExit(claude_hook_main())

    if sys.platform == "darwin" and sys.argv[1:] == ["--keyboard-status"]:
        raise SystemExit(import_module("mac_agent.keyboard_policy").print_status())

    if sys.platform == "darwin" and sys.argv[1:] in (
        ["--screen-capture-status"],
        ["--request-screen-capture"],
    ):
        raise SystemExit(import_module("mac_agent.screenshot").permission_main())

    if sys.platform == "darwin" and sys.argv[1:2] == ["--mac-agent"]:
        del sys.argv[1]
        raise SystemExit(import_module("mac_agent.agent").main())

    if sys.argv[1:] == ["--check-caldav"]:
        from caldav import DAVClient
        raise SystemExit(0 if callable(DAVClient) else 1)

    from backend.main import main

    main()
