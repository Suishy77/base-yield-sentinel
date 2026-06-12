"""
DRY_RUN.PY - Simulation d'un cycle SANS transactions
======================================================
Affiche exactement ce que le bot va faire au premier cycle live.
NE FAIT AUCUNE TX ON-CHAIN. Pure read.

Usage : python3 dry_run.py
"""

import os
from datetime import datetime
from web3 import Web3
from dotenv import load_dotenv

from adapters.fluid import FluidAdapter
from adapters.avantis import AvantisAdapter
from adapters.pendle import PendleAdapter
from swap import SwapExecutor, USDC_ADDR, USDT_ADDR, ERC20_ABI
from rpc import make_w3
import live_data
import safety_guards
import allocator

load_dotenv()


def main():
    print("=" * 70)
    print("  DRY RUN  -  Simulation cycle sans aucune transaction")
    print("=" * 70)
    print(f"  Date : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print()

    # 1. Init
    w3 = make_w3()
    pk = os.getenv("PRIVATE_KEY")
    account = w3.eth.account.from_key(pk)

    # On partage le meme w3 (un seul provider) : evite le rate-limit Alchemy 429
    # qu'on voyait quand chaque adapter ouvrait son propre provider.
    fluid = FluidAdapter(w3)
    avantis = AvantisAdapter(w3)
    pendle = PendleAdapter(w3)
    swap = SwapExecutor(w3)

    print(f"  Wallet bot : {account.address}")
    print()

    # 2. Read wallet balances
    usdc_c = w3.eth.contract(address=Web3.to_checksum_address(USDC_ADDR), abi=ERC20_ABI)
    usdt_c = w3.eth.contract(address=Web3.to_checksum_address(USDT_ADDR), abi=ERC20_ABI)
    usdc = usdc_c.functions.balanceOf(account.address).call() / 1e6
    usdt = usdt_c.functions.balanceOf(account.address).call() / 1e6
    eth = w3.eth.get_balance(account.address) / 1e18

    print("=" * 70)
    print("  ETAT INITIAL")
    print("=" * 70)
    fluid_bal = fluid.get_balance_usd()
    avantis_bal = avantis.get_balance_usd()
    pendle_bal = pendle.get_balance_usd()
    print(f"  Wallet  : {usdc:.4f} USDC + {usdt:.4f} USDT + {eth:.6f} ETH")
    print(f"  Fluid   : ${fluid_bal:.4f}")
    print(f"  Avantis : ${avantis_bal:.4f}")
    print(f"  Pendle  : ${pendle_bal:.4f}  (PT-apxUSD, expire 2026-06-18, APY {pendle.get_apy():.2f}%)")
    total = usdc + usdt + fluid_bal + avantis_bal + pendle_bal
    print(f"  TOTAL   : ${total:.4f}")
    print()

    # 3. Safety guards
    print("=" * 70)
    print("  SAFETY GUARDS")
    print("=" * 70)
    pendle_health = pendle.get_health()
    proto_states = {
        "fluid":   {"tvl": fluid.get_total_assets_usd(),   "current": fluid_bal},
        "avantis": {"tvl": avantis.get_total_assets_usd(), "current": avantis_bal},
        "pendle":  {"tvl": pendle_health.tvl_usd,           "current": pendle_bal},
    }
    # Prix consensus multi-source (au lieu de 1.0 hardcoded)
    usdc_price, usdc_details = live_data.get_usdc_consensus_price(w3=w3)
    apxusd_price, apxusd_details = live_data.get_apxusd_price()
    print(f"  USDC consensus : {usdc_price} ({usdc_details})")
    print(f"  apxUSD price   : {apxusd_price} ({apxusd_details})")

    is_safe, results = safety_guards.run_all_guards(
        w3=w3,
        wallet_address=account.address,
        usdc_price=usdc_price,
        usdc_price_details=usdc_details,
        apxusd_price=apxusd_price,
        apxusd_price_details=apxusd_details,
        protocol_states=proto_states,
    )
    safety_guards.print_guards_report(results)
    print(f"  Global : {'✅ SAFE - on peut continuer' if is_safe else '🚨 NOT SAFE - evacuation'}")
    print()

    # 4. Swap analysis
    print("=" * 70)
    print("  SWAP ANALYSIS")
    print("=" * 70)
    if usdt >= 1.0:
        try:
            pool_price = swap.get_pool_price()
            expected_usdc_out = usdt / pool_price
            print(f"  USDT a swapper : {usdt:.4f}")
            print(f"  Pool price     : {pool_price:.6f} (USDT/USDC)")
            print(f"  USDC attendu   : ~{expected_usdc_out:.4f}")
            print(f"  Slippage tol   : 0.30% -> min ~{expected_usdc_out * 0.997:.4f}")
            print(f"  Action plannifiee : SWAP {usdt:.4f} USDT -> ~{expected_usdc_out:.4f} USDC")
            usdc_after_swap = usdc + expected_usdc_out
        except Exception as e:
            print(f"  ⚠️ Erreur lecture pool : {e}")
            usdc_after_swap = usdc
    else:
        print("  Pas de swap necessaire (USDT < 1.0)")
        usdc_after_swap = usdc
    print()

    # 5. Allocation plan
    print("=" * 70)
    print("  PLAN D'ALLOCATION")
    print("=" * 70)
    decision = allocator.plan_rebalance(
        total_capital_usd=total,
        current_balances={
            "fluid": fluid_bal,
            "avantis": avantis_bal,
            "pendle": pendle_bal,
        },
        wallet_usdc_usd=usdc_after_swap,
    )
    print(allocator.format_decision(decision))

    # 6. Estimation gas
    print("\n" + "=" * 70)
    print("  ESTIMATION GAS")
    print("=" * 70)
    nb_txs = 0
    if usdt >= 1.0:
        nb_txs += 2  # approve USDT + swap
    for action_type, name, amount in decision.actions:
        if action_type == "deposit":
            nb_txs += 2  # approve USDC + deposit
        else:
            nb_txs += 1  # withdraw (no approve needed)
    gas_per_tx_eth = 0.0000005  # ~$0.0012 sur Base
    total_gas_eth = nb_txs * gas_per_tx_eth
    total_gas_usd = total_gas_eth * 2400  # ETH ~$2400
    print(f"  Transactions estimees : {nb_txs}")
    print(f"  Gas estime total      : {total_gas_eth:.6f} ETH (~${total_gas_usd:.4f})")
    print(f"  Balance ETH actuelle  : {eth:.6f} ETH (~${eth * 2400:.2f})")
    if eth < total_gas_eth * 5:
        print(f"  ⚠️ ETH gas limite : avoir au moins {total_gas_eth * 5:.6f} ETH ({total_gas_eth*5*2400:.2f}$)")
    else:
        print(f"  ✅ ETH gas suffisant")
    print()

    # 7. Verdict
    print("=" * 70)
    print("  VERDICT")
    print("=" * 70)
    if is_safe and decision.actions:
        print("  ✅ Le bot ferait :")
        if usdt >= 1.0:
            print(f"     1. SWAP {usdt:.4f} USDT -> USDC")
        for i, (action, name, amount) in enumerate(decision.actions):
            print(f"     {i + 2}. {action.upper():<10} {name:<10} ${amount:.2f}")
    elif is_safe and not decision.actions:
        print("  ✅ Aucune action (positions deja correctes)")
    else:
        print("  🚨 EVACUATION (un guard a declenche)")
    print()
    print("Pour lancer en LIVE :  python3 live_runner.py")
    print()


if __name__ == "__main__":
    main()
