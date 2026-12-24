"""Real Home Assistant fixtures for integration paths."""

from __future__ import annotations

import gc
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Work around a CPython 3.14.6 crash in the interpreter-shutdown GC.

    After the full suite passes, CPython 3.14.6 (both Homebrew and
    python-build-standalone builds) segfaults during ``Py_Finalize`` —
    ``gc_collect_main`` -> ``subtype_dealloc`` -> ``PyObject_ClearManagedDict``
    (confirmed with ``PYTHONFAULTHANDLER=1``) while tearing down the large Home
    Assistant object graph left by combining the config-flow tests with a
    full-integration test file (e.g. ``test_init``/``test_cover``). Every test
    passes; only the finalization collection crashes, which still fails CI with
    exit 139. A per-test ``gc.collect()`` does not help (the survivors are held
    until shutdown). Freezing them into the permanent generation once the
    session result is known excludes them from that final collection, so the
    process exits cleanly without changing any test outcome. Remove this when
    the upstream CPython finalization bug is fixed.
    """
    del session, exitstatus
    gc.freeze()


@pytest_asyncio.fixture
async def hass(
    tmp_path: str,
    caplog: pytest.LogCaptureFixture,
) -> AsyncIterator[HomeAssistant]:
    """Run a minimal real Home Assistant core for entity and lifecycle tests.

    A test fails if Home Assistant reports this integration for deprecated usage.
    """
    from homeassistant import loader
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import frame
    from homeassistant.helpers import label_registry as lr

    instance = HomeAssistant(str(tmp_path))
    loader.async_setup(instance)
    frame.async_setup(instance)
    # Home Assistant reports each usage once per process, which would hide later ones.
    frame._REPORTED_INTEGRATIONS.clear()
    instance.config_entries = ConfigEntries(instance, {})
    # Since 2026.12 the entity registry waits for this before it finishes loading.
    await instance.config_entries.async_initialize()
    await instance.async_start()
    await ar.async_load(instance, load_empty=True)
    await lr.async_load(instance, load_empty=True)
    for name in ("Living Room", "Kitchen", "Pantry"):
        ar.async_get(instance).async_create(name)
    dr.async_setup(instance)
    await dr.async_load(instance, load_empty=True)
    await er.async_load(instance, load_empty=True)
    try:
        yield instance
    finally:
        await instance.async_stop(force=True)
    reports = [
        record.getMessage()
        for record in caplog.get_records("call")
        if "Detected that custom integration" in record.getMessage()
    ]
    assert not reports


@pytest.fixture(autouse=True)
def _mqtt_client_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat the MQTT client as ready; integration tests stub the transport."""
    from homeassistant.components import mqtt

    async def ready(_hass: object) -> bool:
        return True

    def connected(_hass: object) -> bool:
        return True

    monkeypatch.setattr(mqtt, "async_wait_for_mqtt_client", ready, raising=False)
    # Entity availability consults the live client. Tests that build entities
    # directly never set up the mqtt integration, so the real is_connected
    # would raise KeyError on hass.data; production is safe because
    # manifest `dependencies: ["mqtt"]` keeps mqtt loaded under our entries.
    monkeypatch.setattr(mqtt, "is_connected", connected, raising=False)
