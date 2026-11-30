# Contributing

Thanks for helping. Reports from boilers other than the Riello Residence HM are especially useful.

## Reporting a problem

Open an issue with:
- your boiler model and OTGateway firmware version;
- the **diagnostics** file (integration page → ⋮ → *Download diagnostics*);
- debug logs if possible (`custom_components.otgateway_thermostat: debug`);
- what you expected and what happened, with times.

## Development setup

```bash
python -m venv .venv && . .venv/bin/activate
pip install pytest-homeassistant-custom-component ruff
pytest
ruff check custom_components tests
python tests/simulation.py
```

- `controller.py` and `planner.py` must stay free of Home Assistant imports, so they can be unit tested and simulated.
- Every behaviour change needs a test. For control changes, also compare the closed-loop simulation before and after: `python tests/simulation.py path/to/old/controller.py`.
- Keep writes to the gateway rare: every accepted `settings/set` is a flash write.
- User-facing strings go in `strings.json`, `translations/en.json` and `translations/it.json`. Do not use angle brackets (hassfest rejects them).

## Pull requests

- One topic per PR, with a short description of the behaviour change.
- CI (hassfest and tests) must pass.
- Update `CHANGELOG.md` and the documentation when options or behaviour change.
