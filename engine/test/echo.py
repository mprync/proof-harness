"""An intentionally simple fixture. Run with a defect name for negative controls."""
import os
import struct
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "clean"
cin, cout = sys.stdin.buffer, sys.stdout.buffer
while header := cin.read(24):
    magic, count, ni, no, seq = struct.unpack("<4sIIIQ", header)
    if magic != b"RFI1" or (ni,no)!=(2,2):
        sys.exit(3)
    if mode == "hang":
        time.sleep(30)
    if mode == "exit":
        sys.exit(3)
    data = cin.read(24 * count)
    out = bytearray(b"RFO1"+header[4:])
    for key, a, b in struct.iter_unpack("<Qqq", data):
        bad = mode == "wrong" and a >= 7
        out.extend(struct.pack("<Qqq",key+int(mode=="key"),a+b+bad,a-b))
    if mode=="sequence":
        out[16] ^= 1
    if mode=="short":
        cout.write(out[:-1])
        break
    if mode=="extra" and count:
        out.extend(b"bad")
    if mode=="tail" and not count:
        out.extend(b"unexpected")
    cout.write(out)
    cout.flush()
if mode=="crash":
    os._exit(2)
