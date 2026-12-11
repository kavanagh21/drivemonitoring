# Notes for working in this repository

- Read `HANDOFF.md` first if it exists: it says where the work stands and what
  to do next. Then `DESIGN.md` for the method, the build order, and what has
  and has not been validated.
- Run `python3 -m pytest -q` before and after changes, and before every push.
  Do not push with a failing test. The suite takes about 80 seconds on a
  desktop-class machine and much longer on a Pi.
- Nothing here has been run against a real receiver or GPS unless `DESIGN.md`
  says so. Treat receiver command lines and on-air performance figures as
  unverified until tested, and say so when reporting results.
- When something is confirmed on real hardware, record it in `DESIGN.md` under
  "Validation status", with what was tested and what was seen.
- Analysis runs at 2.048 MS/s. Raw captures stay at the receiver's native rate.
- Work directly on `main`.
- British spelling in code comments and documents.
- Site names, positions and offsets in tests and examples are invented. Do not
  commit the real network's site details unless asked to.
