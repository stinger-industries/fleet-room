"""Stands in for a partner CLI in tests. Modes:
  echo         print stdin back, exit 0
  arg TEXT     print TEXT, exit 0
  sleep N      sleep N seconds, exit 0
  fail         exit 7
"""
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "echo"
if mode == "echo":
    sys.stdout.write(sys.stdin.read())
elif mode == "arg":
    sys.stdout.write(sys.argv[2] if len(sys.argv) > 2 else "")
elif mode == "sleep":
    time.sleep(float(sys.argv[2]))
elif mode == "fail":
    sys.stdout.write("failing on purpose\n")
    sys.exit(7)
else:
    sys.exit(f"fake_partner: unknown mode {mode}")
