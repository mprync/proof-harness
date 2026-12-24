"""Print the day of the month, in the application's own time zone."""
import time

print(time.localtime().tm_mday)
