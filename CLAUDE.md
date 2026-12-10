# Notes for working in this repository

- Read `DESIGN.md` first. It holds the plan, the build order, what has been
  validated and what has not.
- Run `python -m pytest -q` before and after changes. Tests generate signals
  with known transmitter delays and check they are recovered.
- Nothing here has been run against a real receiver. Treat receiver command
  lines and on-air performance figures as unverified until tested.
- Analysis runs at 2.048 MS/s. Raw captures stay at the receiver's native rate.
- British spelling in code comments and documents.
