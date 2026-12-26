"""Inspect the Play queue and preview or apply changes to its limits."""


def register(commands):
    control = commands.add_parser("play-control", allow_abbrev=False,
                                  help="inspect the Play queue or change its limits (dry run without --confirm)")
    control.add_argument("--action", choices=("status", "pause", "resume", "configure", "reset"), default="status",
                         help="show status (default), pause or resume new Plays on this machine, configure limits, "
                              "or reset budgets (removes all task limits in this project unless --task is given)")
    control.add_argument("--limit", type=int, metavar="N", help="configure concurrent Plays across projects (1-16)")
    control.add_argument("--task", metavar="ID", help="select a task in this project for status, configure or reset")
    control.add_argument("--budget", type=int, metavar="N",
                         help="configure total Plays for --task (0-1000000), preserving the count already used")
    control.add_argument("--confirm", action="store_true", help="apply the requested change")


def execute(args):
    from .play_queue import control

    options = {key: value for key in ("limit", "task", "budget") if (value := getattr(args, key)) is not None}
    return control(args.root.resolve(), args.action, confirm=args.confirm, **options)
