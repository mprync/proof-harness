"""What a terminal of a fixed size shows after a program has written to it. Anything it does not know is an error."""
import re
from unicodedata import combining, east_asian_width

# ESC [ numbers letter, a title, or one short sequence.
CODE = re.compile(r"\x1b(?:\[([?>]?)([\d;]*)([@-~])|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][0AB]|([=>78DEM]))")
UNFINISHED = re.compile(r"\x1b(?:\[[?>\d;]*|\][^\x07\x1b]*\x1b?|[()])?\Z")


class Screen:
    def __init__(self, columns, rows):
        self.columns, self.rows = columns, rows
        self.lines = [self.empty() for _ in range(rows)]
        self.row = self.column = 0
        self.kept, self.rest, self.wrote = (0, 0), "", False

    def empty(self):
        return [" "] * self.columns

    def shown(self):
        lines = ["".join(line).rstrip() for line in self.lines]
        while lines and not lines[-1]:
            lines.pop()
        return lines

    def before(self):
        """The line that the cursor is in, up to the cursor."""
        return "".join(self.lines[self.row][:self.column])

    def write(self, text):
        text, self.rest, self.wrote = self.rest + text, "", self.wrote or bool(text)
        at = 0
        while at < len(text):
            if text[at] != "\x1b":
                self.put(text[at])
                at += 1
            elif found := CODE.match(text, at):
                self.obey(*found.groups())
                at = found.end()
            elif UNFINISHED.match(text, at):
                self.rest = text[at:]
                return
            else:
                raise ValueError(f"the terminal does not know the sequence {text[at:at + 8]!r}")

    def put(self, mark):
        if mark == "\n":
            self.down()
        elif mark == "\r":
            self.column = 0
        elif mark == "\b":
            self.column = max(min(self.column, self.columns - 1) - 1, 0)
        elif mark == "\t":
            self.column = min((self.column // 8 + 1) * 8, self.columns - 1)
        elif mark in "\0\a\x0e\x0f":
            return
        elif mark < " " or mark == "\x7f":
            raise ValueError(f"the terminal does not know the character {mark!r}")
        elif combining(mark):
            self.lines[self.row][max(self.column - 1, 0)] += mark
        else:
            wide = east_asian_width(mark) in "WF"
            if self.column + wide >= self.columns:
                self.column = 0
                self.down()
            self.lines[self.row][self.column] = mark
            if wide:
                self.lines[self.row][self.column + 1] = ""
            self.column += 1 + wide

    def down(self):
        if self.row == self.rows - 1:
            self.lines = [*self.lines[1:], self.empty()]
        else:
            self.row += 1

    def obey(self, private, numbers, letter, short):
        if letter is None:
            if short == "7":
                self.kept = self.row, self.column
            elif short == "8":
                self.row, self.column = self.kept
            elif short in ("D", "E"):
                self.column = 0 if short == "E" else self.column
                self.down()
            elif short == "M":
                if self.row:
                    self.row -= 1
                else:
                    self.lines = [self.empty(), *self.lines[:-1]]
            return
        given = [int(number or 0) for number in numbers.split(";")]
        many, line = max(given[0], 1), self.lines[self.row]
        if private or letter in "mhlt":  # Colours and modes. Another screen starts empty.
            if private == "?" and letter in "hl" and {47, 1047, 1049} & {*given}:
                self.lines = [self.empty() for _ in range(self.rows)]
        elif letter in "ABCD":
            self.row = min(max(self.row + {"A": -many, "B": many}.get(letter, 0), 0), self.rows - 1)
            self.column = min(max(self.column + {"C": many, "D": -many}.get(letter, 0), 0), self.columns - 1)
        elif letter in "Hf":
            self.row = min(many, self.rows) - 1
            self.column = min(max([*given, 1][1], 1), self.columns) - 1
        elif letter == "G":
            self.column = min(many, self.columns) - 1
        elif letter == "d":
            self.row = min(many, self.rows) - 1
        elif letter == "J" and given[0] in (0, 1, 2, 3):
            above, below = given[0] != 0, given[0] != 1
            self.clear(above, below)
            self.lines = [self.empty() if (above and at < self.row) or (below and at > self.row) else kept
                          for at, kept in enumerate(self.lines)]
        elif letter == "K" and given[0] in (0, 1, 2):
            self.clear(given[0] != 0, given[0] != 1)
        elif letter == "P":
            line[self.column:] = [*line[self.column + many:], *self.empty()][:self.columns - self.column]
        elif letter == "@":
            line[self.column:] = [*[" "] * many, *line[self.column:]][:self.columns - self.column]
        elif letter == "X":
            line[self.column:self.column + many] = [" "] * min(many, self.columns - self.column)
        elif letter == "r" and numbers in ("", f"1;{self.rows}"):
            self.row = self.column = 0
        else:
            raise ValueError(f"the terminal does not know the sequence ESC [ {private}{numbers} {letter}")

    def clear(self, before, after):
        """The part of this line up to the cursor, from it on, or both."""
        for at in range(self.columns):
            if (before and at <= self.column) or (after and at >= self.column):
                self.lines[self.row][at] = " "
