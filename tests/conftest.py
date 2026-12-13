import pytest


@pytest.fixture(autouse=True)
def _no_recalc_wait(monkeypatch):
    # The fake Wealthfolio has its holdings at once; don't wait for a recalculation.
    monkeypatch.setenv("COMPANION_RECALC_WAIT", "0")
    monkeypatch.setenv("COMPANION_UPDATE_CHECK", "0")  # no test asks GitHub


@pytest.fixture(autouse=True)
def _no_issuer_requests(monkeypatch):
    # X-Ray fetches iShares' lists after every run; no test reaches iShares (they answer "not found").
    import httpx

    from brokersync import acquisition, firds

    real = acquisition.Pass
    monkeypatch.setattr(acquisition, "PAUSE", 0)
    monkeypatch.setattr(firds, "PAUSE", 0)
    monkeypatch.setattr(acquisition, "KNOWN", {})
    monkeypatch.setattr(acquisition, "PRODUCTS", {})  # the shipped list: tests ask their own fund finders
    monkeypatch.setattr(acquisition, "Pass",
                        lambda **kw: real(transport=httpx.MockTransport(lambda request: httpx.Response(404))))


@pytest.fixture(autouse=True)
def _no_scalable_pause(monkeypatch):
    # The pause between Scalable detail queries is for the real rate limit only.
    from brokersync.adapters import scalable

    monkeypatch.setattr(scalable, "DETAIL_PAUSE", 0)


@pytest.fixture(autouse=True)
def _no_rate_limit_waits(monkeypatch):
    # The shared backoff (#149) waits through ``ratelimit.sleep``: record the waits instead of waiting.
    from brokersync import ratelimit

    waits: list[float] = []
    monkeypatch.setattr(ratelimit, "sleep", waits.append)
    return waits


@pytest.fixture(autouse=True)
def _fast_key_derivation(monkeypatch, tmp_path_factory):
    # argon2id with its real cost (64 MiB) for every login would make the suite slow; the
    # parameters themselves are checked in test_security. No /run in tests: the unlock cache is per process.
    from brokersync import crypto, vault

    monkeypatch.setattr(vault, "PASSWORD_HASH", {"time_cost": 1, "memory_cost": 1024, "parallelism": 1})
    monkeypatch.setattr(crypto, "ARGON2", {"time_cost": 1, "memory_cost": 1024, "parallelism": 1})
    monkeypatch.setenv("COMPANION_RUNTIME", str(tmp_path_factory.mktemp("no-runtime") / "missing"))
    for var in ("CREDENTIALS_DIRECTORY", "COMPANION_KEY_FILE", "COMPANION_KEY_SOURCE"):
        monkeypatch.delenv(var, raising=False)
    crypto._memory.clear()


def _seed_fund(state, asset_id, name="", lines=None, *, status=None, issuer=None, url=None, error=None, note=None,
               issuer_breakdown=None, ter=None, ter_source=None, manual_ter=None, finanzfluss_regions=None,
               finanzfluss_sectors=None, fallback_used=None, checked_at=None, ter_asked=None, error_at=None):
    """Arrange a fund's snapshot in domain terms (one shared seeding for the snapshot consumers):
    its listed lines and the facts recorded for it, in the stored format the snapshot reads."""
    import json as _json
    from decimal import Decimal as _Decimal

    from brokersync import meta_keys as _meta

    if lines is not None:
        state.set_fund(asset_id, name or asset_id, [list(line) for line in lines])
    stored = {key: value for key, value in
              (("status", status), ("source", issuer), ("url", url), ("error", error),
               ("note", note), ("regions", issuer_breakdown), ("ter_source", ter_source),
               ("ter_asked", ter_asked), ("at", checked_at), ("from_finanzfluss", fallback_used),
                ("error_at", error_at))
              if value is not None}
    if ter is not None:
        stored["ter"] = str(ter if isinstance(ter, _Decimal) else _Decimal(str(ter)))
    if manual_ter is not None:
        stored["ter_manual"] = str(manual_ter if isinstance(manual_ter, _Decimal) else _Decimal(str(manual_ter)))
    if finanzfluss_regions is not None:
        stored["ff_regions"] = [list(pair) for pair in finanzfluss_regions]
    if finanzfluss_sectors is not None:
        stored["ff_sectors"] = [list(pair) for pair in finanzfluss_sectors]
    if stored:
        state.set_meta(_meta.FUND(asset_id), _json.dumps(stored))


@pytest.fixture
def seed_fund():
    """The shared snapshot seeding: ``seed_fund(state, asset_id, name, lines, issuer=..., ter=..., ...)``."""
    return _seed_fund


@pytest.fixture
def hidden_pages(monkeypatch):
    """Include the pages hidden for now (waldonso2/wealthfolio-importer-addon#84) so their code stays tested."""
    from brokersync.web import app as app_mod
    from brokersync.web.routes import HIDDEN, ROUTERS

    monkeypatch.setattr(app_mod, "ROUTERS", ROUTERS + HIDDEN)
