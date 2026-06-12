"""
LIVE_RUNNER.PY - Entry point du bot DeFi-v2
============================================
Lance l'orchestrator en mode production.

Variables d'env utiles (.env) :
  BASE_RPC_URL              : RPC Base (obligatoire)
  PRIVATE_KEY               : cle privee du wallet bot (obligatoire)
  BOT_ENABLED               : true/false (kill switch global)
  CYCLE_SECONDS             : intervalle entre cycles (defaut 3600 = 1h)
  ALLOC_FLUID               : % allocation Fluid (defaut 0.60)
  ALLOC_AVANTIS             : % allocation Avantis (defaut 0.40)
  BUFFER_USDC_USD           : buffer wallet (defaut $5)
  MIN_REBALANCE_USD         : seuil min pour rebalancer (defaut $10)
  DEPEG_THRESHOLD_BPS       : seuil depeg USDC (defaut 50)
  POSITION_DRAWDOWN_THRESHOLD_PCT : seuil drawdown (defaut 5%)

Usage :
    python3 live_runner.py
    BOT_ENABLED=false python3 live_runner.py   # mode dry-run / observe only
"""

import os
import sys
from orchestrator import Orchestrator


def main():
    print("=" * 70)
    print("  DeFi-v2 - Yield Optimizer Multi-Protocoles")
    print("=" * 70)
    print()
    print("Configuration :")
    print(f"  BOT_ENABLED       = {os.getenv('BOT_ENABLED', 'true')}")
    print(f"  CYCLE_SECONDS     = {os.getenv('CYCLE_SECONDS', '3600')}")
    print(f"  ALLOC_FLUID       = {os.getenv('ALLOC_FLUID', '0.60')}")
    print(f"  ALLOC_AVANTIS     = {os.getenv('ALLOC_AVANTIS', '0.40')}")
    print(f"  BUFFER_USDC_USD   = {os.getenv('BUFFER_USDC_USD', '5')}")
    print(f"  MIN_REBALANCE_USD = {os.getenv('MIN_REBALANCE_USD', '10')}")
    print()

    try:
        o = Orchestrator()
        o.run_forever()
    except KeyboardInterrupt:
        print("\n👋 Bot arrete (Ctrl+C)")
        sys.exit(0)
    except Exception as e:
        print(f"\n❌ Erreur fatale : {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
