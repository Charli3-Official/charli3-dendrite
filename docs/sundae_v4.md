# SundaeSwap V4

A V4 pool UTxO is an N-asset **vault**. `SundaeV4Vault` parses one from its
value and inline datum: the pool NFT and LP token (CIP-68 names under the
pool-mint policy), the N declared reserves, the action map, the module
commitments and the lovelace surplus. It prices nothing.

A **pool type** is a module bound to the vault on an action tag.
`vault.pools()` returns one pool type per enabled invariant-module binding — a
`SundaeV4ConstantSumPool` for a constant-sum binding, a `SundaeV4StableSwapPool`
for a stableswap one, a `SundaeV4BandedCLPool` for a banded concentrated-liquidity
one; each quotes with explicit units:

```python
from charli3_dendrite import SundaeV4Vault
from charli3_dendrite.dataclasses.models import Assets

vault = SundaeV4Vault.model_validate(utxo.model_dump())   # a PoolStateInfo
pool = vault.pools()[0]
out, impact = pool.get_amount_out(Assets(**{unit_in: 1_000_000}), unit_out)
```

V4 is deployed on `mainnet`, `preprod` and `preview`; the class family targets
`mainnet` by default, and `SundaeV4Vault.select_network("preview")` points it at
a testnet deployment the same way `"preprod"` does.

Module configs are committed by hash in the datum. They resolve from a
caller-supplied preimage (`module_configs=` at construction or
`supply_module_config`), a cache keyed by the commitment, or the last
transaction that ran the module through `backend.get_redeemers` (db-sync and
Blockfrost) — usually the producing transaction, else found by walking the
pool NFT's UTxO history via `backend.get_pool_utxos`. Every resolved config is
hash-verified.

## Stableswap pools

A stableswap vault binds the `stableswap` module (`vault.invariant_modules()`
lists it) and prices its two reserves on Curve's invariant
`4A(x + y) + D = 4AD + D^3 / (4xy)`, each reserve scaled by its config rate and
`10^12`. The validator admits exactly one output per input, and
`SundaeV4StableSwapPool` computes exactly that integer: `get_amount_out` is the
output an order receives, `get_amount_in` the exact minimum input for an output,
`max_output` the smallest output no ledger-sized offer reaches, and
`sum_invariant` the invariant `D` the next step must declare. `price` is the
marginal rate as integer weights, and `pinned_deposit` / `pinned_withdraw` are the
proportional liquidity moves, with `D` as the measure. The math is the contract's
own integer reference (`charli3_dendrite.dexs.amm.sundae_v4_stableswap_math`).

A stableswap config's rates can change between scoops: a rate update, signed by
the config's `rate_manager`, commits the config with the new rates while the
scoop's `Operate` redeemer still carries the old one. Config resolution also tries
each recorded config with the rates of every rate update in the same transaction,
accepting only a hash match. A quote is priced at the vault's current rates; a
scoop that opens with a rate update prices an order at the new ones, so its
minimum received should allow for `max_rate_step` (uncapped when `None`).

## Banded concentrated-liquidity pools

A banded vault binds the concentrated-liquidity module (the manifest's
`concentrated_liquidity.withdraw`, the `banded_cl` kind), deployed on mainnet. It
prices its two reserves on a **ladder** of sqrt-price bands (`BandedCLConfig`):
band `k` spans `[bands[k].start, bands[k+1].start]` (the last band closes at
`closing`), holds `weight / weight_total` of the liquidity, charges `fee_sell`
(A is the input) or `fee_buy` (B is the input), and prices as a CL arc or a
constant-sum bin. Asset A is the vault's first declared reserve, B the second,
and price means B per A.

The pool stores no price and no active band; `pool.witness()` derives the ladder
counter and active band from the reserves. A swap is quoted as in-band steps:
each step fills its band up to the band's holding of the output asset, the fee is
charged per step and rounds up, outputs round down, and a step that crosses moves
the remainder to the next band. `quote` gives the output, the input that fills (`spent`), the
steps and the reserves after; `get_amount_out` the output for the whole offer;
`get_amount_in` the least offer that fills and reaches an output; `max_output`
the smallest unreachable output; `price` the marginal rate of the band a trade
starts in. `pinned_deposit` / `pinned_withdraw` are the proportional liquidity
moves. The math is in `charli3_dendrite.dexs.amm.sundae_v4_banded_cl_math`.

An offer fills only if every step pays something and every state after a step
has a witness; a step that pays nothing ends the plan rather than moving to
another band. One that does not fill quotes zero from `get_amount_out`, and
`quote` reports the largest part of it that fills. The offers that fill are not
an interval: past a band's edge, a remainder too small to buy a unit in the next
band fills nothing. `fillable_input(unit_in, amount)` is the largest offer of at
most `amount` that fills, or zero. A quote assumes its order is alone on the
vault in its scoop.

Reserves on a band edge have a witness in more than one band
(`pool.tight_witnesses()`), and the chain state does not fix which one a scooper
starts from. `pool.edge_state` (and `quote(...).edge_state`) is `True` there. An
offer fills when the plan from `pool.witness()` builds it, and the quote is the
least that any start which builds it pays: a scooper starting elsewhere may pay a
few units more, or may be unable to build the fill, so the order can wait until
the reserves or the scooper's state change; an offer quoted as not filling may
still be filled by a scooper that starts from another witness. On an edge the
quote can fall by up to the spread between starts as the offer grows, both at
dust offers and just past each band crossing, so `get_amount_in` reaches the
output but may exceed the least such offer by a few units.

A pool memoises what it derives from a reserve state (the witnesses, the
ledger-max drain and quote in each direction, `max_output`) for the last 64
states it has read, so quoting several offers on one state, or moving the
reserves away and back, does not repeat that work. Shallow copies of a pool
share these memos. A quote or `fillable_input` of an offer below the ledger max
reads the ledger-max plan (`BandedDrain`) only through the steps the offer
reaches; the ledger-max quote itself is derived on first use (a quote at the
ledger max, `max_output`, `get_amount_in`) from the same walk. Either way the
result is the one the whole plan gives.
Off a band edge, `get_amount_in` reads its answer from the ledger-max quote's
steps and certifies it with two quotes: the answer fills and reaches the output,
and one unit less does not. On an edge, or when the certificate fails, it
searches from the marginal-rate estimate instead. Both give the same result.

The witness search skips bands that cannot prove the reserves: the ladder index
bounds the counter a band's witness can have, and a band whose bounds do not
admit the reserves is not searched. Every band that holds a witness passes this
test (the proof is in `_candidate_bands`), so the witnesses and quotes are those
of a search over every band. A ladder whose index is not its bands' own is
searched in full unless it meets the proof's premise (`_prunable`).

The ladder is not in the datum; `module_state` holds only its hash, and it is
recovered from the module's `Create` / `Operate` redeemers. Only the current
build of the module is priced: a vault bound to any other build fails with
`InvalidPoolError`, and so does one whose trade action also binds a module the
manifest does not know, such as an oracle module.

## Multi-vault routes

A basic swap names only what it offers and the least it must receive, so the
scooper may route it across several vaults (for example USDCx → USDr on a
constant-sum vault, then USDr → sUSDr on a stableswap vault). It does so when the
order's fee budget pays for the route:

```
route_fee_budget(pools, hops) = base_fee + (pools − 1) · 1 ADA + (hops − 1) · 0.5 ADA
```

Build such an order with `swap_utxo(..., fee_budget=SundaeV4Vault.route_fee_budget(k, k))`
on any bound pool, for a straight path over `k` vaults: the datum's `service_budget` and
`max_per_execution` are both the budget, and the order locks it with the 2 ADA rider.

## Forwarding

A V4 order pays a fixed destination: an address and, optionally, a datum carried
inline. Pointing the destination at another protocol's order address, with that
order's datum inline, forwards the fill into it (`swap_forward` is `True` on the V4
pool types). Everything in the order but the consumed offer and the fee leaves with
the output, so the next order's batcher fee and deposit ride as the order's rider:

```python
pool.swap_utxo(
    address_source,
    in_assets,
    min_received,
    address_target=next_order_address,
    datum_target=next_order_datum,
    rider=next_fee + next_deposit,
)
```

`rider` defaults to the 2 ADA a payout returns and may not be lower. It changes the
order's value only, never its datum.

::: charli3_dendrite.dexs.amm.sundae_v4.SundaeV4Vault

::: charli3_dendrite.dexs.amm.sundae_v4.SundaeV4ConstantSumPool

::: charli3_dendrite.dexs.amm.sundae_v4.SundaeV4StableSwapPool

::: charli3_dendrite.dexs.amm.sundae_v4.SundaeV4BandedCLPool

::: charli3_dendrite.dexs.amm.multi_asset.AbstractMultiAssetPoolState
