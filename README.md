# Heat Habits

A learning thermostat for Home Assistant. It learns each room's preferred
temperature from the changes you make, blends every thermometer in the room
(and stops trusting one in direct sun), learns how fast each room heats (built
for slow systems like underfloor heating on screed), and suggests or sets
setpoints that feel right and arrive on time. It works with
[Watt Window](https://github.com/olig89/watt-window) instead of fighting it.

**Status: design only. Nothing to install yet.** Read the design in
[docs/design.md](docs/design.md); the v0.1 build plan is in
[docs/v0.1-plan.md](docs/v0.1-plan.md).

## Development

- `custom_components/heat_habits/core/` is pure Python and never imports Home
  Assistant; the rest of `custom_components/heat_habits/` is the Home
  Assistant layer.
- Tests: `pip install -r requirements_core.txt` and `pytest tests/core` (no Home
  Assistant needed); `pip install -r requirements_test.txt` and
  `pytest tests/integration` for the Home Assistant layer.
- CI runs on pull requests once they are marked ready (drafts and pushes to
  `main` run nothing). Docs-only pull requests run no checks at all, so
  anything that waits for checks before merging must skip them.
