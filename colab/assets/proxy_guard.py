"""Run the installed Colab CLI without allowing implicit VM allocation."""

import json
import sys

RESULT = "__CPG_RESULT__ "


class ImplicitAllocationDenied(RuntimeError):
    pass


def block_allocations(client_type):
    if not callable(getattr(client_type, "assign", None)):
        raise RuntimeError("Installed Colab CLI has an unsupported allocation API.")

    def deny(*args, **kwargs):
        raise ImplicitAllocationDenied(
            "Implicit Colab allocation refused. Explicitly start the named session first."
        )

    for name in (
        "assign",
        "_get_assignment",
        "_post_assignment",
        "create_runtime",
        "_create_runtime",
    ):
        if callable(getattr(client_type, name, None)):
            setattr(client_type, name, deny)


def main(argv=None):
    from colab_cli.client import Client

    block_allocations(Client)
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["inventory"]:
        from colab_cli.common import state

        payload = {
            "ok": True,
            "named": {
                name: entry.endpoint for name, entry in state.store.list().items()
            },
            "active": [entry.endpoint for entry in state.client.list_assignments()],
        }
        print(RESULT + json.dumps(payload))
    elif len(args) == 2 and args[0] == "release-endpoint":
        from colab_cli.common import state

        state.client.unassign(args[1])
        for name, entry in list(state.store.list().items()):
            if entry.endpoint == args[1]:
                state.store.remove(name)
    elif args and args[0] in {"exec", "ssh"} and "-s" in args:
        if args[0] == "ssh" and "--proxy-mode" not in args:
            raise ValueError("Only the named SSH ProxyCommand is supported.")
        from colab_cli.cli import main as cli_main

        sys.argv = [sys.argv[0], *args]
        cli_main()
    else:
        raise ValueError("An explicit named Colab session is required.")


if __name__ == "__main__":
    try:
        main()
    except (ImplicitAllocationDenied, ImportError, RuntimeError, ValueError) as exc:
        print(f"Colab guard: {exc}", file=sys.stderr)
        sys.exit(1)
