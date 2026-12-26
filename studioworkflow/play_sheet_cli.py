"""Review existing PNG captures without starting Play or opening a workspace."""

from pathlib import Path


def register(commands):
    sheet = commands.add_parser("play-sheet", allow_abbrev=False,
                                help="compare existing PNGs in a self-contained HTML sheet without running Play")
    sheet.add_argument("images", metavar="PNG", type=Path, nargs="+",
                       help="PNG files in display order, absolute or relative to --root")
    sheet.add_argument("--output", metavar="FILE.html", type=Path, required=True,
                       help="new HTML file, absolute or relative to --root")
    sheet.add_argument("--label", action="append", help="optional caption, repeat once per PNG in order")
    sheet.add_argument("--columns", type=int, default=2, help="images per row (default 2)")


def execute(args):
    from .play_sheet import render

    root = args.root.expanduser().absolute()
    images = [root / path.expanduser() for path in args.images]
    return render(images, root / args.output.expanduser(), labels=args.label, columns=args.columns)
