# Base Yield Sentinel

An autonomous, safety-first stablecoin yield allocator running live on **Base mainnet** —
with a fully verifiable on-chain track record, including a public post-mortem of the
incident that cost it 34% of its capital and the architectural fixes that came out of it.

> **Verify everything on-chain:** wallet [`0x3C54d43A8D64a49F9C949Bc91C263E88b3725fE1`](https://basescan.org/address/0x3C54d43A8D64a49F9C949Bc91C263E88b3725fE1)
> Every deposit, withdrawal, rebalance and (yes) every mistake is on Basescan. Nothing is curated.

## What it does

The bot allocates USDC across multiple Base DeFi protocols according to a target
allocation, rebalances when positions drift, and — most importantly — wraps every
decision in a layered safety-guard system designed after real production incidents.

Protocols integrated (adapter pattern, easy to extend):

| Adapter | Protocol | Type |
|---|---|---|
| `adapters/fluid.py` | Fluid Lending (fUSDC) | ERC-4626 lending vault |
| `adapters/avantis.py` | Avantis (avUSDC) | ERC-4626 perp-DEX LP vault |
| `adapters/pendle.py` | Pendle PT (fixed yield) | PT via Pendle Convert API v3 |

## Architecture

```
live_runner.py          entry point (tmux-friendly)
orchestrator.py         main loop: guards -> read state -> plan -> execute -> log
allocator.py            target allocation + anti-whipsaw rebalance threshold
safety_guards.py        layered guards (see below) + evacuation scoping
live_data.py            multi-source price consensus (Chainlink + DefiLlama + DEX spot)
rpc.py                  failover Web3 provider (primary + public fallbacks)
swap.py                 stable<->stable swaps via Aerodrome Slipstream
adapters/               one self-contained adapter per protocol
dry_run.py              full read-only simulation of a cycle (no transactions)
exit_pendle.py          manual one-shot position exit (operator tool)
rearm.py                manual re-arm after an evacuation latch (operator tool)
generate_report.py      HTML dashboard from the cycle-by-cycle CSV log
```

## The safety system (built from real incidents)

Every cycle runs through guards **before** any allocation logic. Criticals are
handled in three tiers — this design is the direct result of a production
incident (see [POSTMORTEM.md](POSTMORTEM.md)):

1. **Infra criticals** (RPC down, no gas) → **HOLD**. Never sell into a broken
   infrastructure: evacuating requires the very infra that just failed.
2. **Evacuation latch** → after any evacuation the bot **stays in cash** and
   refuses to redeploy until a human runs `rearm.py`. This single mechanism
   prevents the sell/re-buy whipsaw loop that once burned ~$10/cycle in slippage.
3. **Asset criticals** (stablecoin depeg, TVL bank-run, position drawdown) →
   **scoped evacuation**: only the protocols actually exposed to the risk are
   exited. A depeg of a niche stable never touches unrelated USDC vaults.

Other guards: USDC peg via 3-source median (Chainlink feed + DefiLlama +
Aerodrome pool spot), underlying-asset peg for Pendle PTs, per-protocol TVL
drop detection (24h history), peak-based position drawdown with per-protocol
thresholds, RPC block-lag health, ETH gas floor, kill switch via `.env`.

Hard-won operational details:
- One shared Web3 provider across all adapters (failover between RPCs used to
  desync nonces and break multi-tx rebalances).
- A TVL read of $0 is treated as an API glitch (warning), not a bank run
  (critical) — a real bank run shows up as a *drop against history*.
- Pendle exits use configurable slippage (0.5% normal / 2% emergency).

## Track record & transparency

- **On-chain**: every transaction since day one — [Basescan](https://basescan.org/address/0x3C54d43A8D64a49F9C949Bc91C263E88b3725fE1)
- **Off-chain**: cycle-by-cycle CSV log (snapshot, decisions, tx hashes, errors included)
- **Incident report**: [POSTMORTEM.md](POSTMORTEM.md) — how a depeg-guard whipsaw
  cost 34% of capital in June 2026, the four root causes, and the fixes. Published
  because a verifiable failure + fix is worth more than a curated equity curve.

## Running it

```bash
pip install web3 python-dotenv requests
cp .env.example .env        # fill in PRIVATE_KEY, BASE_RPC_URL (never commit this)
python3 dry_run.py          # read-only: full cycle simulation, zero transactions
python3 live_runner.py      # live loop (use tmux/systemd)
```

Configuration is `.env`-driven: target allocation per protocol, rebalance
threshold, buffer sizing, every guard threshold, cycle interval.

## Disclaimer

This is a personal research project, not financial advice and not a product.
It manages the author's own funds. Read the post-mortem before trusting any
of your own capital to code — including this one.
