"""
LIVE_DATA.PY - Sources de prix multi-providers pour les safety guards
=======================================================================
Fournit des prix consensus pour :
  - USDC : Chainlink (Base) + DefiLlama + Aerodrome pool spot (median)
  - apxUSD : DefiLlama + Aerodrome pool (si pool existe)

Pourquoi :
  - usdc_price = 1.0 hardcoded dans orchestrator -> guard depeg NEUTERED
  - Pendle PT-apxUSD redeem en apxUSD, PAS en USD. Si apxUSD depeg, on perd.

Strategie :
  - Toujours interroger plusieurs sources, prendre la mediane
  - Si une seule source repond -> warning (mais on accepte)
  - Si zero source -> None (le guard l'interprete comme warning)
"""

import os
import time
from statistics import median
from typing import Optional
import requests
from web3 import Web3

from rpc import make_w3


# ==========================================
# CONSTANTES BASE MAINNET
# ==========================================
USDC_ADDR = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDT_ADDR = "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2"
APXUSD_ADDR = "0xd993935e13851dd7517af10687ec7e5022127228"

# Chainlink USDC/USD feed sur Base
CHAINLINK_USDC_USD = "0x7e860098F58bBFC8648a4311b374B1D669a2bc6B"

# Aerodrome Slipstream USDC/USDT pool (le meme que swap.py utilise)
AERO_USDC_USDT_POOL = "0xa41Bc0AFfbA7Fd420d186b84899d7ab2aC57fcD1"

# ABIs minimaux
CHAINLINK_ABI = [{
    "inputs": [],
    "name": "latestRoundData",
    "outputs": [
        {"name": "roundId", "type": "uint80"},
        {"name": "answer", "type": "int256"},
        {"name": "startedAt", "type": "uint256"},
        {"name": "updatedAt", "type": "uint256"},
        {"name": "answeredInRound", "type": "uint80"}
    ],
    "stateMutability": "view", "type": "function"
}, {
    "inputs": [], "name": "decimals",
    "outputs": [{"type": "uint8"}],
    "stateMutability": "view", "type": "function"
}]

UNIV3_POOL_ABI = [{
    "inputs": [], "name": "slot0",
    "outputs": [
        {"name": "sqrtPriceX96", "type": "uint160"},
        {"name": "tick", "type": "int24"},
        {"name": "observationIndex", "type": "uint16"},
        {"name": "observationCardinality", "type": "uint16"},
        {"name": "observationCardinalityNext", "type": "uint16"},
        {"name": "unlocked", "type": "bool"}
    ],
    "stateMutability": "view", "type": "function"
}]

# Cache pour eviter de spammer les APIs
_PRICE_CACHE: dict = {}
_CACHE_TTL_SEC = 60  # 1 minute


# ==========================================
# SOURCE 1 : CHAINLINK (on-chain, le plus fiable)
# ==========================================
def _get_usdc_price_chainlink(w3: Web3 = None) -> Optional[float]:
    """Chainlink USDC/USD feed sur Base. Retourne None si echec."""
    try:
        if w3 is None:
            w3 = make_w3()
        feed = w3.eth.contract(
            address=Web3.to_checksum_address(CHAINLINK_USDC_USD),
            abi=CHAINLINK_ABI,
        )
        round_data = feed.functions.latestRoundData().call()
        decimals = feed.functions.decimals().call()
        answer = round_data[1]
        updated_at = round_data[3]

        # Reject si donnee stale (>1h)
        if time.time() - updated_at > 3600:
            print(f"[live_data] Chainlink USDC stale ({int(time.time() - updated_at)}s)")
            return None
        return answer / (10 ** decimals)
    except Exception as e:
        print(f"[live_data] Chainlink USDC error: {e}")
        return None


# ==========================================
# SOURCE 2 : DEFILLAMA (off-chain agregator)
# ==========================================
def _get_price_defillama(token_addr: str, chain: str = "base") -> Optional[float]:
    """DefiLlama price endpoint. Retourne None si echec."""
    try:
        key = f"{chain}:{token_addr.lower()}"
        url = f"https://coins.llama.fi/prices/current/{key}"
        r = requests.get(url, timeout=10)
        if r.status_code != 200:
            return None
        data = r.json()
        coins = data.get("coins", {})
        coin = coins.get(key)
        if not coin:
            return None
        price = coin.get("price")
        confidence = coin.get("confidence", 1.0)
        # Reject si donnee peu fiable
        if confidence < 0.5:
            return None
        return float(price) if price else None
    except Exception as e:
        print(f"[live_data] DefiLlama {token_addr[:10]} error: {e}")
        return None


# ==========================================
# SOURCE 3 : AERODROME POOL SPOT
# ==========================================
def _get_usdc_price_aerodrome(w3: Web3 = None) -> Optional[float]:
    """
    Prix USDC implicite via le pool USDC/USDT Aerodrome.
    Si USDC = $1 et USDT = $1, ratio devrait etre proche de 1.0.
    Si USDC depeg : ratio decroche (USDT continue de valoir $1 sur le pool).
    """
    try:
        if w3 is None:
            w3 = make_w3()
        pool = w3.eth.contract(
            address=Web3.to_checksum_address(AERO_USDC_USDT_POOL),
            abi=UNIV3_POOL_ABI,
        )
        slot0 = pool.functions.slot0().call()
        sqrt_p = slot0[0]
        # Token0 = USDC (adresse plus petite), Token1 = USDT
        # price = (sqrtPriceX96 / 2^96)^2 = token1/token0 = USDT par USDC
        ratio = (sqrt_p / (2 ** 96)) ** 2
        # Si ratio = 1.001, ca veut dire 1 USDC vaut 1.001 USDT
        # Donc USDC = ratio * 1 (en supposant USDT = $1)
        # En cas de depeg USDC seul, ratio chute -> on retourne le ratio
        return ratio
    except Exception as e:
        print(f"[live_data] Aerodrome USDC error: {e}")
        return None


# ==========================================
# PUBLIC API : USDC CONSENSUS PRICE
# ==========================================
def get_usdc_consensus_price(w3: Web3 = None) -> tuple[Optional[float], dict]:
    """
    Retourne (median_price, details) en consultant 3 sources.
    median_price = None si AUCUNE source repond.
    details = {"chainlink": x, "defillama": y, "aerodrome": z, "sources_ok": N}
    """
    # Cache
    now = time.time()
    cached = _PRICE_CACHE.get("usdc")
    if cached and now - cached["ts"] < _CACHE_TTL_SEC:
        return cached["price"], cached["details"]

    chainlink = _get_usdc_price_chainlink(w3)
    defillama = _get_price_defillama(USDC_ADDR)
    aerodrome = _get_usdc_price_aerodrome(w3)

    sources = {
        "chainlink": chainlink,
        "defillama": defillama,
        "aerodrome": aerodrome,
    }
    valid = [v for v in sources.values() if v is not None and 0.5 < v < 2.0]
    sources["sources_ok"] = len(valid)

    if not valid:
        return None, sources

    consensus = median(valid)
    _PRICE_CACHE["usdc"] = {"price": consensus, "details": sources, "ts": now}
    return consensus, sources


# ==========================================
# PUBLIC API : apxUSD CONSENSUS PRICE
# ==========================================
def get_apxusd_price() -> tuple[Optional[float], dict]:
    """
    Retourne (price, details) pour apxUSD.
    Sources disponibles :
      - DefiLlama (off-chain)
    Pas de Chainlink feed pour apxUSD sur Base, pas de pool stable connu.
    Si DefiLlama indispo, on retourne None et le guard warne (pas critical).
    """
    now = time.time()
    cached = _PRICE_CACHE.get("apxusd")
    if cached and now - cached["ts"] < _CACHE_TTL_SEC:
        return cached["price"], cached["details"]

    defillama = _get_price_defillama(APXUSD_ADDR)
    sources = {
        "defillama": defillama,
        "sources_ok": 1 if defillama is not None else 0,
    }

    if defillama is None or not (0.5 < defillama < 2.0):
        return None, sources

    _PRICE_CACHE["apxusd"] = {"price": defillama, "details": sources, "ts": now}
    return defillama, sources


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    print("=" * 50)
    print(" USDC CONSENSUS PRICE")
    print("=" * 50)
    price, details = get_usdc_consensus_price()
    print(f"  Median   : {price}")
    print(f"  Sources  : {details}")
    print()
    print("=" * 50)
    print(" apxUSD PRICE")
    print("=" * 50)
    price, details = get_apxusd_price()
    print(f"  Price    : {price}")
    print(f"  Sources  : {details}")
