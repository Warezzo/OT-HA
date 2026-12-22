# Contributing

Thanks for helping. Reports from boilers other than the Riello Residence HM are especially useful.

## Reporting a problem

Open an issue with:
- your boiler model and OTGateway firmware version;
- the **diagnostics** file (integration page → ⋮ → *Download diagnostics*). People, presence and credentials are left out, but issues are public: read the file before attaching it;
- debug logs if possible (`custom_components.otgateway_thermostat: debug`);
- what you expected and what happened, with times.

## Development setup

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements_test.txt ruff   # Python 3.14; requirements_test_min.txt for the oldest supported HA (Python 3.13)
# apply Home Assistant's own pins (pip ignores them otherwise; CI does the same)
pip install -c "$(python -c 'import homeassistant, pathlib; print(pathlib.Path(homeassistant.__file__).with_name("package_constraints.txt"))')" -r requirements_test.txt
pytest
ruff check custom_components tests
python tests/simulation.py
```

- `controller.py` and `planner.py` must stay free of Home Assistant imports, so they can be unit tested and simulated.
- Every behaviour change needs a test. For control changes, also compare the closed-loop simulation before and after: `python tests/simulation.py path/to/old/controller.py`. `tests/test_closed_loop.py` runs the same simulation on every house and boiler profile with pass/fail limits. Profiles describe kinds of installations, not one house: add a profile when a new kind of system misbehaves, do not tune the existing ones to make a test pass. Known controller limits are strict `xfail`s in `KNOWN_LIMITS` and `_LEARNING_LIMITS`: remove the marker when a change fixes one.
- **An update never changes what users have set or what the thermostat has learned.** `tests/test_upgrade.py` loads what the released versions left on disk (`tests/saved_data/`) and fails if an option, a default in use, the learned data, the thermostat mode or an entity is lost or different. If a new default would change existing installations, migrate them so that they keep the old value. Never edit those files to make the test pass.
- When Home Assistant releases a new version, bump `requirements_test.txt`. Raise `requirements_test_min.txt` together with `hacs.json` and the README requirements.
- Keep writes to the gateway rare: every accepted `settings/set` is a flash write.
- User-facing strings go in `strings.json`, `translations/en.json` and `translations/it.json`. Do not use angle brackets (hassfest rejects them). The fields of the setup have a "❓" help that opens a longer explanation: write it as `short description{help}question?{answer}explanation{end}`; the tags come from `HELP_PLACEHOLDERS` in `config_flow.py`.

## Pull requests

- One topic per PR, with a short description of the behaviour change.
- CI (hassfest and tests) must pass.
- Update `CHANGELOG.md` and the documentation when options or behaviour change.

## Releases

Releases are automatic. Bump `version` in `manifest.json` and add a `## VERSION – Title` section at the top of `CHANGELOG.md`. If the release adds an option or stores something new, then also run `pytest tests/make_saved_data.py` and commit the file it writes. When that reaches `main` and the checks pass, the workflow creates the tag (`VERSION`, without `v`) and the GitHub release with those notes. HACS and the Marketplace pick up the new version from the release.
