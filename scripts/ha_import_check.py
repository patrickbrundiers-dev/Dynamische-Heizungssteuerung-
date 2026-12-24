"""Import every module of the integration under the installed Home Assistant.

The test harness (pytest-homeassistant-custom-component) stopped at Home
Assistant 2026.10, while Patrick runs a newer release. This check runs under
the newest Home Assistant without the harness: every module must import, the
entity base classes must still offer what the integration uses, and every
deprecation warning that points into the integration is listed. Any of those
fails the run.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
import warnings
from pathlib import Path

import homeassistant  # noqa: F401 - aliases httpx/voluptuous before anything else
from homeassistant.const import __version__

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PACKAGE = "custom_components.dynamic_heating"


def _release() -> tuple[int, int]:
    major, minor = __version__.split(".")[:2]
    return int(major), int(minor)


def main() -> int:
    problems: list[str] = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        package = importlib.import_module(PACKAGE)
        for module in pkgutil.iter_modules(package.__path__):
            name = f"{PACKAGE}.{module.name}"
            try:
                importlib.import_module(name)
            except Exception as err:  # noqa: BLE001 - report every failure
                problems.append(f"{name}: {type(err).__name__}: {err}")
    for item in caught:
        if "dynamic_heating" in str(item.filename) or "dynamic_heating" in str(item.message):
            problems.append(f"Warnung: {item.category.__name__}: {item.message}")

    from homeassistant.components.climate import ClimateEntity

    for attribute in ("native_current_temperature", "native_target_temperature"):
        if not hasattr(ClimateEntity, attribute) and _release() >= (2026, 11):
            problems.append(f"ClimateEntity.{attribute} fehlt")

    print(f"Home Assistant {__version__}: {len(problems)} Problem(e)")
    for problem in problems:
        print(f"- {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
