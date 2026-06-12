"""
PENDLE.PY - Adapter pour Pendle PT-apxUSD sur Base
=====================================================
Achete des Principal Tokens (PT) qui se redeem 1:1 a l'expiry contre apxUSD.
Apres expiry, on redeem et on reconvertit en USDC.

Mecanisme :
  1. DEPOSIT : USDC -> PT-apxUSD via Pendle Convert API (v3)
     - L'API renvoie la calldata pre-encodee, on signe et soumet
     - L'aggregateur (KyberSwap) gere le hop USDC -> apxUSD -> SY -> PT
  2. WITHDRAW : PT -> USDC via meme API
     - Soit avant expiry (vente sur l'AMM Pendle, petite perte de yield restant)
     - Soit apres expiry (redeem 1:1 puis swap apxUSD -> USDC)
  3. BALANCE : on lit le solde PT du wallet et on valorise au prix de marche

⚠️ PT a une expiry (2026-06-18) : apres cette date, on redeem et on stop.
"""

import os
import json
import time
import requests
from datetime import datetime
from web3 import Web3
from dotenv import load_dotenv

from adapters.base import (
    ProtocolAdapter,
    DepositResult,
    WithdrawResult,
    ProtocolHealth,
)
from rpc import make_w3

load_dotenv()

# ==========================================
# CONFIG
# ==========================================
PRIVATE_KEY = os.getenv("PRIVATE_KEY")
CHAIN_ID = 8453

# Cache de l'APY implicite pour stabiliser l'interpolation du prix PT
# en cas de panne API. Sans ca, l'APY peut varier entre cycles et faire
# driver le peak -> faux drawdown.
APY_CACHE_FILE = "pendle_apy_cache.json"
APY_CACHE_TTL_SEC = 24 * 3600  # 24h

# Slippage par defaut pour les swaps Pendle Convert API
PENDLE_SLIPPAGE_NORMAL = 0.005   # 0.5% en operation normale
PENDLE_SLIPPAGE_EMERGENCY = 0.02  # 2% en evacuation (low liquidity PT)

USDC_ADDR = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

# Adresses Pendle market apxUSD (expire 2026-06-18)
# Recuperees via https://api-v2.pendle.finance/core/v1/8453/markets/active
MARKET_ADDR = "0x6ae9cf67d57e49c55f900933f5dcfc4b63461d6e"
PT_ADDR = "0x25cb814c094b3ee4b19bfcab4c190c53d7890635"
SY_ADDR = "0x65c3faaf6a25cb0311a29cce4b79bf8d37474342"
UNDERLYING_ADDR = "0xd993935e13851dd7517af10687ec7e5022127228"  # apxUSD
EXPIRY_ISO = "2026-06-18T00:00:00.000Z"

# Pendle Router V3 (universel sur toutes les chaines deployees)
PENDLE_ROUTER = "0x888888888889758F76e7103c6CbF23ABbF58F946"

# Pendle SDK API
PENDLE_API_BASE = f"https://api-v2.pendle.finance/core/v3/sdk/{CHAIN_ID}"

# ==========================================
# ABIs
# ==========================================
ERC20_ABI = [
    {"inputs": [{"name": "_spender", "type": "address"}, {"name": "_value", "type": "uint256"}],
     "name": "approve", "outputs": [{"type": "bool"}], "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}, {"name": "spender", "type": "address"}],
     "name": "allowance", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "account", "type": "address"}],
     "name": "balanceOf", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
]


# ==========================================
# ADAPTER
# ==========================================
class PendleAdapter(ProtocolAdapter):
    """Adapter pour Pendle PT-apxUSD sur Base."""

    def __init__(self, w3=None):
        if not PRIVATE_KEY:
            raise EnvironmentError("PRIVATE_KEY manquant dans .env")
        # w3 injectable : voir FluidAdapter (provider partage = nonce coherent).
        self.w3 = w3 if w3 is not None else make_w3()
        self.account = self.w3.eth.account.from_key(PRIVATE_KEY)
        self.usdc = self.w3.eth.contract(
            address=Web3.to_checksum_address(USDC_ADDR), abi=ERC20_ABI
        )
        self.pt = self.w3.eth.contract(
            address=Web3.to_checksum_address(PT_ADDR), abi=ERC20_ABI
        )

    @property
    def name(self) -> str:
        return "pendle"

    @property
    def asset_symbol(self) -> str:
        return "PT-apxUSD"

    # ==========================================
    # READ
    # ==========================================
    def get_pt_balance_raw(self) -> int:
        try:
            return self.pt.functions.balanceOf(self.account.address).call()
        except Exception as e:
            print(f"[pendle] get_pt_balance_raw error: {e}")
            return 0

    def get_market_metadata(self) -> dict:
        """Recupere les metadata du market apxUSD."""
        try:
            url = f"https://api-v2.pendle.finance/core/v1/{CHAIN_ID}/markets/active"
            r = requests.get(url, timeout=10)
            for m in r.json().get("markets", []):
                if m.get("address", "").lower() == MARKET_ADDR.lower():
                    return m
        except Exception as e:
            print(f"[pendle] get_market_metadata error: {e}")
        return {}

    def _load_cached_apy(self) -> float:
        """Charge l'APY cache si < 24h, sinon None."""
        try:
            if not os.path.exists(APY_CACHE_FILE):
                return None
            with open(APY_CACHE_FILE) as f:
                data = json.load(f)
            if time.time() - data.get("ts", 0) > APY_CACHE_TTL_SEC:
                return None
            return data.get("apy")
        except Exception:
            return None

    def _save_cached_apy(self, apy: float) -> None:
        try:
            with open(APY_CACHE_FILE, "w") as f:
                json.dump({"apy": float(apy), "ts": time.time()}, f)
        except Exception:
            pass

    def get_pt_price_in_usdc(self) -> float:
        """
        Prix PT en USDC (mark-to-market).
        Cascade de 4 sources pour eviter de retomber sur 1.0 :
          1. assets/prices endpoint (prix USD direct du PT)
          2. markets/active -> pt.price.usd
          3. swapping-prices (legacy, parfois indispo)
          4. Interpolation lineaire via impliedApy CACHE + days_to_expiry
          5. Fallback 1.0 (= valeur a expiry)
        """
        # 1. Endpoint assets/prices (le plus fiable)
        try:
            url = f"https://api-v2.pendle.finance/core/v1/{CHAIN_ID}/assets/prices"
            r = requests.get(url, params={"addresses": PT_ADDR}, timeout=10)
            if r.status_code == 200:
                data = r.json()
                prices = data.get("pricesUsd") or data.get("prices") or {}
                for k, v in prices.items():
                    if k.lower() == PT_ADDR.lower() and v:
                        return float(v)
        except Exception as e:
            print(f"[pendle] assets/prices failed: {e}")

        # 2. markets/active metadata -> pt.price.usd
        try:
            meta = self.get_market_metadata()
            pt = meta.get("pt")
            if isinstance(pt, dict):
                price_data = pt.get("price")
                if isinstance(price_data, dict):
                    usd = price_data.get("usd")
                    if usd:
                        return float(usd)
        except Exception as e:
            print(f"[pendle] markets/active price failed: {e}")

        # 3. swapping-prices legacy
        try:
            url = f"https://api-v2.pendle.finance/core/v1/sdk/{CHAIN_ID}/markets/{MARKET_ADDR}/swapping-prices"
            r = requests.get(url, timeout=10)
            if r.status_code == 200:
                data = r.json()
                pt_to_underlying = data.get("ptToAsset") or data.get("ptToUnderlying")
                if pt_to_underlying:
                    return float(pt_to_underlying)
        except Exception as e:
            print(f"[pendle] swapping-prices failed: {e}")

        # 4. Interpolation lineaire : PT discount = 1 / (1 + apy * days/365)
        # On utilise un APY cache (mis a jour quand l'API repond) pour eviter
        # le peak drift cause par les fluctuations d'estimation entre cycles.
        try:
            meta = self.get_market_metadata()
            apy_live = meta.get("details", {}).get("impliedApy")
            if apy_live and float(apy_live) > 0:
                self._save_cached_apy(float(apy_live))
                apy = float(apy_live)
            else:
                apy = self._load_cached_apy()

            if apy and apy > 0:
                expiry_dt = datetime.fromisoformat(EXPIRY_ISO.replace("Z", "+00:00"))
                days = (expiry_dt - datetime.now(tz=expiry_dt.tzinfo)).days
                if days > 0:
                    price = 1.0 / (1.0 + apy * days / 365.0)
                    source = "live" if apy_live else "cached"
                    print(f"[pendle] price via APY interpolation: ${price:.6f} (apy {apy*100:.2f}% {source}, {days}j)")
                    return price
        except Exception as e:
            print(f"[pendle] apy interpolation failed: {e}")

        # 5. Fallback final
        print("[pendle] All price sources failed, using 1.0 (value-at-expiry)")
        return 1.0

    def get_balance_usd(self) -> float:
        """Solde en USD : PT balance × prix marche."""
        pt_raw = self.get_pt_balance_raw()
        if pt_raw == 0:
            return 0.0
        pt_amount = pt_raw / 1e18  # PT a 18 decimales
        price = self.get_pt_price_in_usdc()
        return pt_amount * price

    def get_apy(self) -> float:
        """APY implicite du PT (yield jusqu'a expiry, annualise)."""
        meta = self.get_market_metadata()
        details = meta.get("details", {})
        return details.get("impliedApy", 0.0) * 100

    def get_health(self) -> ProtocolHealth:
        meta = self.get_market_metadata()
        details = meta.get("details", {})
        liquidity = details.get("liquidity", 0)
        notes = []

        # Check expiry
        expiry_dt = datetime.fromisoformat(EXPIRY_ISO.replace("Z", "+00:00"))
        days_to_expiry = (expiry_dt - datetime.now(tz=expiry_dt.tzinfo)).days
        if days_to_expiry < 0:
            notes.append(f"⚠️ MARKET EXPIRED ({-days_to_expiry}j passees) - redeem urgent")
        elif days_to_expiry < 7:
            notes.append(f"⚠️ Expiry dans {days_to_expiry}j - preparer la transition")

        return ProtocolHealth(
            is_healthy=liquidity > 500_000 and days_to_expiry >= 0,
            tvl_usd=liquidity,
            apy_current=details.get("impliedApy", 0) * 100,
            notes=notes,
        )

    def is_expired(self) -> bool:
        expiry_dt = datetime.fromisoformat(EXPIRY_ISO.replace("Z", "+00:00"))
        return datetime.now(tz=expiry_dt.tzinfo) >= expiry_dt

    # ==========================================
    # WRITE - HELPERS
    # ==========================================
    def _gas_params(self) -> dict:
        try:
            block = self.w3.eth.get_block("latest")
            base_fee = block.get("baseFeePerGas", self.w3.to_wei("0.01", "gwei"))
            priority = self.w3.to_wei("0.01", "gwei")
            return {
                "maxFeePerGas": max(base_fee * 2 + priority, self.w3.to_wei("0.01", "gwei")),
                "maxPriorityFeePerGas": priority,
            }
        except Exception:
            return {
                "maxFeePerGas": self.w3.to_wei("0.1", "gwei"),
                "maxPriorityFeePerGas": self.w3.to_wei("0.05", "gwei"),
            }

    def _approve_if_needed(self, token_addr: str, amount_raw: int, spender: str) -> None:
        """Approve token to spender si allowance insuffisante."""
        token = self.w3.eth.contract(address=Web3.to_checksum_address(token_addr), abi=ERC20_ABI)
        current = token.functions.allowance(
            self.account.address, Web3.to_checksum_address(spender)
        ).call()
        if current >= amount_raw:
            return

        nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
        tx = token.functions.approve(
            Web3.to_checksum_address(spender), amount_raw
        ).build_transaction({
            "from": self.account.address, "nonce": nonce, "gas": 100_000,
            **self._gas_params(), "chainId": CHAIN_ID,
        })
        signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        self.w3.eth.wait_for_transaction_receipt(tx_hash)
        print(f"[pendle] Approve {token_addr[:10]}... to {spender[:10]}...: {self.w3.to_hex(tx_hash)}")

    def _call_pendle_convert(self, inputs: list, outputs: list, slippage: float = None) -> dict:
        """
        Appel l'API Pendle Convert v3 pour generer la calldata.
        slippage : tolerance fractionnaire (ex: 0.005 = 0.5%). Si None, default normal.
        """
        if slippage is None:
            slippage = PENDLE_SLIPPAGE_NORMAL
        url = f"{PENDLE_API_BASE}/convert"
        payload = {
            "receiver": self.account.address,
            "slippage": float(slippage),
            "enableAggregator": True,
            "inputs": inputs,
            "outputs": outputs,
        }
        r = requests.post(url, json=payload, timeout=30)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Pendle API error {r.status_code}: {r.text[:300]}")
        data = r.json()
        if not data.get("routes"):
            raise RuntimeError(f"No route returned by Pendle: {data}")
        return data

    def _send_pendle_tx(self, route_data: dict) -> str:
        """Envoie la transaction Pendle pre-encodee. Retourne tx_hash."""
        tx_info = route_data["routes"][0]["tx"]
        nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
        tx = {
            "from": self.account.address,
            "to": Web3.to_checksum_address(tx_info["to"]),
            "data": tx_info["data"],
            "value": int(tx_info.get("value", "0")),
            "nonce": nonce,
            "gas": 1_500_000,  # Pendle txs peuvent etre lourdes (multi-step + aggregator)
            **self._gas_params(),
            "chainId": CHAIN_ID,
        }
        signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        return self.w3.to_hex(tx_hash)

    # ==========================================
    # DEPOSIT : USDC -> PT
    # ==========================================
    def deposit(self, amount_usd: float) -> DepositResult:
        if amount_usd <= 0:
            return DepositResult(success=False, error="amount_usd must be > 0")
        if self.is_expired():
            return DepositResult(success=False, error="Market expired - cannot buy PT")

        amount_raw = int(amount_usd * 1e6)
        usdc_balance = self.usdc.functions.balanceOf(self.account.address).call()
        if usdc_balance < amount_raw:
            return DepositResult(
                success=False,
                error=f"USDC wallet insuffisant: {usdc_balance/1e6:.2f}, need {amount_usd:.2f}",
            )

        try:
            # 1. Get tx data via Pendle SDK
            route_data = self._call_pendle_convert(
                inputs=[{"token": USDC_ADDR, "amount": str(amount_raw)}],
                outputs=[PT_ADDR],
            )

            # 2. Approve USDC to Pendle Router
            self._approve_if_needed(USDC_ADDR, amount_raw, PENDLE_ROUTER)

            # 3. Submit Pendle tx
            print(f"[pendle] Buying PT-apxUSD with ${amount_usd:.2f} USDC...")
            tx_hash = self._send_pendle_tx(route_data)
            print(f"[pendle] tx: {tx_hash}")
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=180)

            if receipt.status != 1:
                return DepositResult(success=False, tx_hash=tx_hash, error="Transaction reverted")

            expected_pt = int(route_data["routes"][0]["outputs"][0]["amount"]) / 1e18
            return DepositResult(
                success=True,
                tx_hash=tx_hash,
                amount_deposited_usd=amount_usd,
            )
        except Exception as e:
            return DepositResult(success=False, error=str(e))

    # ==========================================
    # WITHDRAW : PT -> USDC
    # ==========================================
    def withdraw(self, amount_usd: float = None, emergency: bool = False) -> WithdrawResult:
        """
        Retire la position PT vers USDC.
        emergency=True : utilise 2% slippage au lieu de 0.5% pour s'assurer
        que la tx passe meme avec faible liquidite (cas evacuation).
        """
        try:
            pt_raw = self.get_pt_balance_raw()
            if pt_raw == 0:
                return WithdrawResult(success=False, error="No PT balance to withdraw")

            # Pour V1 : on retire TOUT le PT (partiel = trop complexe)
            # Si amount_usd specifie et < total : on warn mais on retire tout
            if amount_usd is not None:
                current_value = self.get_balance_usd()
                if amount_usd < current_value * 0.95:
                    print(f"[pendle] WARN: partial withdraw demande ({amount_usd:.2f}/{current_value:.2f}) - on retire TOUT")

            slippage = PENDLE_SLIPPAGE_EMERGENCY if emergency else PENDLE_SLIPPAGE_NORMAL
            if emergency:
                print(f"[pendle] EMERGENCY mode : slippage={slippage*100:.1f}%")

            # 1. Get tx data via Pendle SDK : PT -> USDC
            route_data = self._call_pendle_convert(
                inputs=[{"token": PT_ADDR, "amount": str(pt_raw)}],
                outputs=[USDC_ADDR],
                slippage=slippage,
            )

            # 2. Approve PT to Pendle Router
            self._approve_if_needed(PT_ADDR, pt_raw, PENDLE_ROUTER)

            # 3. Submit Pendle tx
            print(f"[pendle] Selling {pt_raw/1e18:.4f} PT-apxUSD for USDC...")
            tx_hash = self._send_pendle_tx(route_data)
            print(f"[pendle] tx: {tx_hash}")
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=180)

            if receipt.status != 1:
                return WithdrawResult(success=False, tx_hash=tx_hash, error="Transaction reverted")

            expected_usdc = int(route_data["routes"][0]["outputs"][0]["amount"]) / 1e6
            return WithdrawResult(
                success=True,
                tx_hash=tx_hash,
                amount_withdrawn_usd=expected_usdc,
            )
        except Exception as e:
            return WithdrawResult(success=False, error=str(e))

    def claim_rewards(self) -> dict:
        """Pendle PT n'a pas de rewards a claim (le yield est inline dans le PT discount)."""
        return {}


if __name__ == "__main__":
    a = PendleAdapter()
    print(f"Adapter   : {a.name}")
    print(f"Wallet    : {a.account.address}")
    print(f"PT raw    : {a.get_pt_balance_raw()}")
    print(f"Position  : ${a.get_balance_usd():.4f}")
    print(f"APY       : {a.get_apy():.2f}%")
    health = a.get_health()
    print(f"Health    : healthy={health.is_healthy}, tvl=${health.tvl_usd:,.0f}")
    if health.notes:
        for note in health.notes:
            print(f"            {note}")
    print(f"Expired?  : {a.is_expired()}")
