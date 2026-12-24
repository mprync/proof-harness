"""A small program for the check: it asks for a name, greets it in colour and waits for a key."""
name = input("Name? ")
print(f"\x1b[2J\x1b[1;1H\x1b[1mHello {name}\x1b[0m\r\nAngstrom is Ångström, 計 is wide")
input("Enter ends ")
