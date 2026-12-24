"""Interactive secrets for the Ubuntu installer. Never fall back to echoed input."""

import sys


def masked_input(prompt: str) -> str:
    import termios
    import tty

    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise EOFError("需要交互终端")
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    chars = []
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        print(prompt, end="", file=sys.stderr, flush=True)
        while True:
            char = sys.stdin.read(1)
            if char in ("", "\x04"):
                raise EOFError
            if char in ("\n", "\r"):
                return "".join(chars)
            if char in ("\b", "\x7f", "\x15"):
                count = len(chars) if char == "\x15" else min(1, len(chars))
                if count:
                    del chars[-count:]
                    print("\b \b" * count, end="", file=sys.stderr, flush=True)
            elif char.isprintable():
                chars.append(char)
                print("*", end="", file=sys.stderr, flush=True)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, original)
        print(file=sys.stderr)


if __name__ == "__main__":
    if sys.stdout.isatty():
        sys.exit("仅供安装脚本捕获输入，不能直接输出到终端。")
    try:
        print(masked_input(sys.argv[1]))
    except (EOFError, KeyboardInterrupt):
        sys.exit("输入已取消。")
