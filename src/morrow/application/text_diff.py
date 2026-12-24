"""Git-compatible line boundaries for workspace history and patch delivery."""

from difflib import unified_diff


def _lf_lines(text):
    lines = text.split("\n")
    return [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def unified_text_lines(before, after, fromfile, tofile):
    for line in unified_diff(_lf_lines(before), _lf_lines(after), fromfile=fromfile, tofile=tofile):
        yield line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
