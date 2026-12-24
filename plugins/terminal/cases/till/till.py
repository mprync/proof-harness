"""A till that a person uses in a terminal: type the cents, read what is due, and press q to end."""
import curses


def due(cents):
    return cents + (cents // 20 if cents >= 100 else 0)


def till(window):
    sold = 0
    while True:
        window.addstr(0, 0, "Corner shop", curses.A_BOLD)
        window.move(2, 0)
        window.clrtoeol()
        window.addstr("Cents: ")
        curses.echo()
        typed = window.getstr(6).decode()
        if typed == "q":
            return sold
        cents = int(typed)
        window.move(3, 0)
        window.clrtoeol()
        if cents:
            sold += due(cents)
            window.addstr(f"Due {due(cents)}")
        else:
            window.addstr("Nothing to pay")
        window.addstr(5, 0, f"Sold {sold} ")
        window.refresh()


sold = curses.wrapper(till)
print(f"Sold {sold} today")
raise SystemExit(0 if sold else 4)
