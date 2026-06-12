# Post-mortem: how a depeg guard whipsawed away 34% of capital

**Date of incident:** June 2–11, 2026
**Impact:** ~$483 lost out of ~$1,423 under management (−34%), entirely in swap
slippage and depeg-priced exits on a thin Pendle PT market.
**Root cause:** a safety guard with no hysteresis and no memory, wired to a
full-portfolio evacuation, oscillating around its own trigger threshold.
**Everything below is verifiable on-chain:** wallet
[`0x3C54d43A8D64a49F9C949Bc91C263E88b3725fE1`](https://basescan.org/address/0x3C54d43A8D64a49F9C949Bc91C263E88b3725fE1).

---

## Context

The bot allocated USDC 30/50/20 across Fluid Lending, Avantis LP, and Pendle
PT-apxUSD (fixed-yield principal token, expiry 2026-06-18, underlying: apxUSD,
a small perp-DEX stablecoin). A guard watched apxUSD's peg via DefiLlama with a
**100 bps critical threshold**, because a depegged underlying means the PT
redeems below par at expiry. Reasonable idea. Catastrophic wiring.

## What happened

On June 2–3, apxUSD began drifting off peg: $0.987, recovering to $0.988,
dipping to $0.986 — **oscillating right around the 100 bps threshold**. (It
later kept sliding to ~$0.957 by June 11, so the depeg signal itself was
*correct*. The response to it was the disaster.)

Each hourly cycle then did this:

1. apxUSD reads ≥100 bps off peg → guard goes **critical** → bot **evacuates
   the entire portfolio**: Fluid, Avantis, *and* the Pendle PT — the PT sold
   into a ~$3M-liquidity market at 2% emergency slippage, at depeg-distressed
   prices.
2. Next cycle, apxUSD reads back under the threshold → all guards green → the
   allocator sees Pendle "under-allocated" → **buys the entire PT position
   back**.
3. apxUSD dips again → sell everything again. And so on.

Log forensics: **69 evacuation events and 92 rebalance events** over the bot's
life, the vast majority in this loop. Each Pendle round-trip cost roughly
$8–12 in slippage and spread. Sample from the CSV log (June 3):

```
00:42  evacuation  reason=apxUSD depeg: $0.9870 (130 bps)  -> sell everything
02:42  rebalance   -> redeploy everything, incl. ~$263 back into the PT
03:43  evacuation  reason=apxUSD depeg: $0.9861 (139 bps)  -> sell everything
04:43  rebalance   -> redeploy everything again
```

A separate false trigger amplified the churn: on June 2 a transient API failure
returned **TVL = $0** for Pendle, which the guard treated as a bank run →
another full evacuation, on a perfectly healthy market.

Meanwhile, a third bug corrupted some rebalances: each protocol adapter built
its **own** failover Web3 provider. When providers silently switched to
different RPC endpoints mid-sequence, their nonce views diverged → `nonce too
low` failures left rebalances half-executed (cycles 311, 479, 480, 494).

## Root causes

1. **No latch / no hysteresis.** Exit threshold == re-entry threshold, and the
   bot had no memory of having just evacuated. A signal oscillating around the
   threshold produced an unbounded sell/re-buy loop. Classic control-theory
   failure: a thermostat that heats and cools the same degree boundary.
2. **Unscoped evacuation.** An apxUSD depeg only threatens the Pendle PT whose
   underlying is apxUSD. Fluid and Avantis hold plain USDC. Evacuating all
   three multiplied the churn (and gas, and risk surface) by three for zero
   risk reduction.
3. **Glitch treated as catastrophe.** `TVL == 0` is almost always a failed API
   read. A real bank run looks like a *drop against recorded history*, which a
   separate check already covered.
4. **Per-adapter RPC providers.** Independent failover meant divergent nonce
   views across adapters sharing one wallet.

## What was lost — and what wasn't

- ~$483 in cumulative slippage, spreads, and selling the PT repeatedly into
  depeg-distressed, thin liquidity. Gone; paid to LPs and arbitrageurs.
- **No funds were stolen, no contract failed, no counterparty defaulted.** The
  entire loss was self-inflicted by the safety system. The guards designed to
  protect capital were its only effective threat.

## Fixes (all shipped)

1. **Evacuation latch.** After any evacuation, the bot writes a persistent
   latch to its state file and **holds in cash indefinitely** — across
   restarts — until a human reviews the situation and runs `rearm.py`.
   Automated systems get one shot at an emergency exit; re-entry is a human
   decision. This alone would have prevented ~95% of the loss.
2. **Scoped evacuation.** Guard criticals now map to the protocols they
   actually endanger (`apxusd_peg → pendle only`; `usdc_peg → everything`;
   per-protocol TVL/drawdown → that protocol). Implemented in
   `safety_guards.evacuation_scope()`.
3. **Infra criticals never sell.** RPC or gas failures now HOLD instead of
   evacuating — selling requires the very infrastructure that just failed,
   and an unhealthy RPC is exactly when you *shouldn't* sign transactions.
4. **TVL=0 downgraded to warning.** Bank-run detection relies exclusively on
   the drop-vs-24h-history check.
5. **One shared Web3 provider** injected into every adapter and the swap
   executor: one nonce view, no failover divergence, and no more hammering the
   primary RPC into 429 rate limits.
6. **Operator tools.** `exit_pendle.py` (deliberate one-shot exit at 0.5%
   slippage instead of panicked 2%) and `rearm.py` (explicit, confirmed
   re-arm).

## Lessons

- **A safety mechanism without state is an oscillator.** Any guard that can
  trigger a position change needs hysteresis, a cooldown, or a latch —
  otherwise the threshold *is* the attack surface.
- **Blast radius must match the threat.** "When in doubt, sell everything" is
  not conservative; on thin markets it is the most expensive policy available.
- **Distinguish "the data is bad" from "the world is bad."** Missing or zero
  reads are infrastructure problems and must never trigger position changes.
- **Emergency paths cost more than normal paths** (2% vs 0.5% slippage here).
  A system that takes its emergency path 60+ times has redefined "emergency"
  as "Tuesday" — count emergency invocations and alarm on frequency.
- **Proportional, simultaneous drops across independent positions mean an
  accounting/transfer event, not market loss.** That heuristic is what
  separated "where did $483 go" from panic.

## Epilogue

The depeg signal was right: apxUSD kept sliding and the PT position was
manually exited on June 11 at $0.957/apxUSD via `exit_pendle.py`, for a
deliberate, single, 0.5%-slippage-targeted exit — the way the bot should have
done it once, automatically, nine days earlier. The bot now runs on the
surviving ~$932 with the fixes above. The loss is tuition; this document is
the receipt.
