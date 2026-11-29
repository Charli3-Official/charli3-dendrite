"""Config resolution and binding for banded CL vaults."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from pycardano import IndefiniteList
from pycardano import RawPlutusData
from pycardano.serialization import CBORTag

from charli3_dendrite.backend import set_backend
from charli3_dendrite.dataclasses.models import Assets
from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLConfig
from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLCreate
from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLEntry
from charli3_dendrite.dexs.amm.sundae_v4 import BandedCLOperate
from charli3_dendrite.dexs.amm.sundae_v4 import OutputReference
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4BandedCLPool
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Deployment
from charli3_dendrite.dexs.amm.sundae_v4 import SundaeV4Vault
from charli3_dendrite.dexs.amm.sundae_v4 import module_config_hash
from charli3_dendrite.dexs.core.errors import InvalidPoolError
from charli3_dendrite.dexs.core.errors import ModuleConfigUnavailableError
from charli3_dendrite.dexs.core.errors import NotAPoolError

from tests.sundae_v4_vault_factory import build_banded_cl_vault_utxo
from tests.test_sundae_v4_backend_redeemers import _Minimal
from tests.test_sundae_v4_banded_cl_math import LIVE
from tests.test_sundae_v4_banded_cl_pool import JIMMIES
from tests.test_sundae_v4_banded_cl_pool import LIVE_TOTAL_LP
from tests.test_sundae_v4_banded_cl_pool import SPRINKLES
from tests.test_sundae_v4_banded_cl_pool import _live_config
from tests.test_sundae_v4_banded_cl_pool import _shape
from tests.test_sundae_v4_cl_mainnet import SCOOPS
from tests.test_sundae_v4_stableswap_resolution import _History

CREATE_TX = "c6" * 32
SCOOP_TX = "5c" * 32
EXECUTE_TX = "e2" * 32
VAULTS = json.loads(
    (Path(__file__).parent / "sundae_v4_banded_cl_vaults.json").read_text()
)
UNLISTED_MODULE = bytes.fromhex("e0" * 28)


@pytest.fixture(autouse=True)
def _mainnet() -> Iterator[None]:
    SundaeV4Vault.select_network("mainnet")
    SundaeV4Vault.clear_config_cache()
    try:
        yield
    finally:
        SundaeV4Vault.select_network("mainnet")
        SundaeV4Vault.clear_config_cache()


def _deployment() -> SundaeV4Deployment:
    return SundaeV4Deployment.for_network("mainnet")


def _live(**kwargs: object) -> tuple[dict, BandedCLConfig]:
    shape = _shape(_live_config())
    shape.update(kwargs)
    return build_banded_cl_vault_utxo(
        [(JIMMIES, LIVE[0]), (SPRINKLES, LIVE[1])],
        total_lp=LIVE_TOTAL_LP,
        **shape,  # type: ignore[arg-type]
    )


def _record(tx_hash: str, redeemer: RawPlutusData | BandedCLCreate) -> dict:
    return {
        "tx_hash": tx_hash,
        "purpose": "reward",
        "index": 0,
        "script_hash": _deployment().banded_cl_hash.hex(),
        "data_cbor": redeemer.to_cbor_hex(),
    }


def _history(redeemers: dict[str, list[dict]], states: list[dict]) -> _History:
    return _History(redeemers, states, _deployment().pool_address.encode())


def _state(tx_hash: str, block_time: int, values: dict) -> dict:
    return {
        "tx": tx_hash,
        "index": 0,
        "block_time": block_time,
        "datum": values["datum_cbor"],
        "value": values["assets"],
    }


def _operate(config: BandedCLConfig, *others: BandedCLConfig) -> BandedCLOperate:
    entry = BandedCLEntry(
        pool_oref=OutputReference(
            transaction_id=bytes.fromhex(EXECUTE_TX),
            output_index=0,
        ),
        config_index=len(others),
        counter=60_139_362_879,
        active_band=4,
    )
    return BandedCLOperate(
        entries=IndefiniteList([entry]),
        configs=IndefiniteList([*others, config]),
    )


def test_a_scoop_resolves_from_its_own_operate_configs() -> None:
    values, config = _live()
    values["tx_hash"] = SCOOP_TX
    _, other = _live(fee_buy=(1, 100), fee_sell=(1, 100))
    operate = _operate(config, other)
    assert BandedCLOperate.from_cbor(operate.to_cbor_hex()).to_cbor_hex() == (
        operate.to_cbor_hex()
    )
    assert operate.config_of(operate.entries[0]).to_cbor_hex() == config.to_cbor_hex()
    set_backend(_history({SCOOP_TX: [_record(SCOOP_TX, operate)]}, []))
    vault = SundaeV4Vault.model_validate(values)
    resolved = vault.module_config(_deployment().banded_cl_hash)
    assert isinstance(resolved, BandedCLConfig)
    assert module_config_hash(resolved) == module_config_hash(config)
    (pool,) = vault.pools()
    assert isinstance(pool, SundaeV4BandedCLPool)
    out = pool.get_amount_out(Assets(**{JIMMIES: 1_000}), SPRINKLES)[0]
    assert out.quantity() == 1_006


def test_the_create_redeemer_at_the_bottom_of_the_history_resolves_it() -> None:
    created, config = _live()
    created["tx_hash"] = CREATE_TX
    current, _ = _live()
    current["tx_hash"] = EXECUTE_TX
    create = BandedCLCreate(initial_state=config, pool_output_index=0, initial_band=4)
    set_backend(
        _history(
            {CREATE_TX: [_record(CREATE_TX, create)], EXECUTE_TX: []},
            [_state(CREATE_TX, 1, created), _state(EXECUTE_TX, 2, current)],
        ),
    )
    vault = SundaeV4Vault.model_validate(current)
    resolved = vault.module_config(_deployment().banded_cl_hash)
    assert module_config_hash(resolved) == module_config_hash(config)


def test_a_wrong_ladder_in_the_history_is_not_accepted() -> None:
    created, _ = _live()
    created["tx_hash"] = CREATE_TX
    _, wrong = _live(fee_buy=(1, 100), fee_sell=(1, 100))
    create = BandedCLCreate(initial_state=wrong, pool_output_index=0, initial_band=4)
    set_backend(
        _history(
            {CREATE_TX: [_record(CREATE_TX, create)]},
            [_state(CREATE_TX, 1, created)],
        ),
    )
    vault = SundaeV4Vault.model_validate({**created, "tx_hash": EXECUTE_TX})
    with pytest.raises(ModuleConfigUnavailableError):
        vault.module_config(_deployment().banded_cl_hash)


def test_a_config_without_its_ext_does_not_resolve() -> None:
    values, config = _live()
    values["tx_hash"] = SCOOP_TX
    short = RawPlutusData(
        CBORTag(
            121,
            [config.bands, config.index, config.closing, config.weight_total],
        ),
    )
    redeemer = RawPlutusData(CBORTag(121, [short, 0, 4]))
    set_backend(_history({SCOOP_TX: [_record(SCOOP_TX, redeemer)]}, []))
    with pytest.raises(ModuleConfigUnavailableError):
        SundaeV4Vault.model_validate(values).module_config(_deployment().banded_cl_hash)


@pytest.mark.parametrize("network", ["preview", "preprod"])
def test_a_testnet_vault_on_a_superseded_build_fails_closed(network: str) -> None:
    SundaeV4Vault.select_network(network)
    utxo = VAULTS["oracle_pools"][network]
    assert "5f5840" in utxo["datum_cbor"]
    vault = SundaeV4Vault.model_validate({**utxo, "block_time": 0, "block_index": 0})
    assert any(len(slot) > 64 for slot in vault.module_state.values())
    (_, module, kind) = vault.invariant_modules()[0]
    assert kind == "banded_cl"
    title = SundaeV4Deployment.for_network(network).validators
    assert module.hex() in {h for t, h in title.items() if ".superseded" in t}
    set_backend(_Minimal())
    with pytest.raises(InvalidPoolError, match="lists no current build"):
        vault.pools()


def test_an_action_binding_no_current_build_fails_closed() -> None:
    values, config = _live()
    vault = SundaeV4Vault.model_validate(values)
    with pytest.raises(InvalidPoolError, match="binds .*not the current build"):
        SundaeV4BandedCLPool.from_vault(vault, 200, config)


def test_a_config_that_is_not_a_banded_config_is_rejected() -> None:
    values, config = _live()
    vault = SundaeV4Vault.model_validate(values)
    raw = RawPlutusData(CBORTag(121, [IndefiniteList(list(config.bands)), 8]))
    with pytest.raises(InvalidPoolError, match="not a BandedCLConfig"):
        SundaeV4BandedCLPool.from_vault(vault, 100, raw)


def test_a_trade_action_binding_a_module_the_manifest_lacks_fails_closed() -> None:
    values, config = _live(extra_trade_modules=(UNLISTED_MODULE,))
    vault = SundaeV4Vault.model_validate(values)
    assert vault.module_kind(UNLISTED_MODULE) is None
    vault.supply_module_config(_deployment().banded_cl_hash, config)
    with pytest.raises(InvalidPoolError, match="does not know"):
        vault.pools()


def test_a_datum_that_is_not_a_pool_datum_is_still_refused() -> None:
    utxo = SCOOPS[-1]["pool_out"]
    with pytest.raises(NotAPoolError):
        SundaeV4Vault.model_validate(
            {
                **utxo,
                "datum_cbor": SCOOPS[-1]["cl_redeemer"],
                "block_time": 0,
                "block_index": 0,
            },
        )
