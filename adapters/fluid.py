"""
FLUID.PY - Adapter pour Fluid Lending USDC sur Base
=====================================================
Vault ERC-4626 standard. Verifie via contract_verifier.py :
  - Address  : 0xf42f5795D9ac7e9D757dB633D693cD548Cfd9169
  - Symbol   : fUSDC
  - Asset    : USDC (0x833589fC...)
  - Decimals : 6 (matche USDC)
  - TVL      : $15.1M (au scan initial)

Mecanisme :
  deposit(amount, receiver)         -> mint des fUSDC shares
  withdraw(amount, receiver, owner) -> burn des shares contre USDC
  redeem(shares, receiver, owner)   -> burn des shares (montant en shares, pas assets)
  convertToAssets(shares)           -> calcul valeur des shares en USDC
  totalAssets()                     -> TVL en USDC

Toutes les valeurs USDC en raw : 1 USDC = 10^6 unites
"""

import os
import time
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
CHAIN_ID = 8453  # Base

USDC_ADDR = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
FLUID_VAULT_ADDR = "0xf42f5795D9ac7e9D757dB633D693cD548Cfd9169"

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

ERC4626_ABI = [
    # Views
    {"inputs": [], "name": "asset", "outputs": [{"type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "totalAssets", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "totalSupply", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "shares", "type": "uint256"}], "name": "convertToAssets",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "assets", "type": "uint256"}], "name": "convertToShares",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}], "name": "balanceOf",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}], "name": "maxWithdraw",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}], "name": "maxRedeem",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    # Actions
    {"inputs": [{"name": "assets", "type": "uint256"}, {"name": "receiver", "type": "address"}],
     "name": "deposit", "outputs": [{"name": "shares", "type": "uint256"}],
     "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [
        {"name": "assets", "type": "uint256"},
        {"name": "receiver", "type": "address"},
        {"name": "owner", "type": "address"}
     ], "name": "withdraw", "outputs": [{"name": "shares", "type": "uint256"}],
     "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [
        {"name": "shares", "type": "uint256"},
        {"name": "receiver", "type": "address"},
        {"name": "owner", "type": "address"}
     ], "name": "redeem", "outputs": [{"name": "assets", "type": "uint256"}],
     "stateMutability": "nonpayable", "type": "function"},
]


# ==========================================
# ADAPTER
# ==========================================
class FluidAdapter(ProtocolAdapter):
    """Adapter pour Fluid Lending USDC vault."""

    def __init__(self, w3=None):
        if not PRIVATE_KEY:
            raise EnvironmentError("PRIVATE_KEY manquant dans .env")
        # w3 injectable : l'orchestrator partage UN seul provider entre tous les
        # adapters pour garder une vue de nonce coherente (anti "nonce too low")
        # et eviter de multiplier les appels RPC (rate-limit Alchemy 429).
        self.w3 = w3 if w3 is not None else make_w3()
        self.account = self.w3.eth.account.from_key(PRIVATE_KEY)
        self.usdc = self.w3.eth.contract(
            address=Web3.to_checksum_address(USDC_ADDR), abi=ERC20_ABI
        )
        self.vault = self.w3.eth.contract(
            address=Web3.to_checksum_address(FLUID_VAULT_ADDR), abi=ERC4626_ABI
        )
        # Combine ERC4626 ABI + ERC20 (for shares balanceOf)
        self.shares_token = self.w3.eth.contract(
            address=Web3.to_checksum_address(FLUID_VAULT_ADDR), abi=ERC20_ABI
        )

    @property
    def name(self) -> str:
        return "fluid"

    @property
    def asset_symbol(self) -> str:
        return "USDC"

    # ==========================================
    # READ
    # ==========================================
    def get_balance_usd(self) -> float:
        """Combien le wallet possede en USD dans Fluid (shares converties)."""
        try:
            shares = self.shares_token.functions.balanceOf(self.account.address).call()
            if shares == 0:
                return 0.0
            assets = self.vault.functions.convertToAssets(shares).call()
            return assets / 1e6  # USDC has 6 decimals
        except Exception as e:
            print(f"[fluid] get_balance_usd error: {e}")
            return 0.0

    def get_apy(self) -> float:
        """
        APY actuel : Fluid n'expose pas un getter APY direct.
        On utilise la croissance de convertToAssets sur 1h pour estimer.
        Pour V1, on retourne -1 (= scanner externe via DeFiLlama).
        """
        # TODO V2 : calculer APY via tracking de la croissance des shares
        return -1.0  # signal "use external scanner"

    def get_total_assets_usd(self) -> float:
        """TVL du vault Fluid en USD."""
        try:
            total = self.vault.functions.totalAssets().call()
            return total / 1e6
        except Exception as e:
            print(f"[fluid] get_total_assets_usd error: {e}")
            return 0.0

    def get_health(self) -> ProtocolHealth:
        tvl = self.get_total_assets_usd()
        return ProtocolHealth(
            is_healthy=tvl > 1_000_000,
            tvl_usd=tvl,
            apy_current=-1.0,  # via external scanner
            notes=[]
        )

    # ==========================================
    # WRITE - DEPOSIT
    # ==========================================
    def _gas_params(self) -> dict:
        try:
            block = self.w3.eth.get_block("latest")
            base_fee = block.get("baseFeePerGas", self.w3.to_wei("0.01", "gwei"))
            priority = self.w3.to_wei("0.01", "gwei")
            max_fee = max(base_fee * 2 + priority, self.w3.to_wei("0.01", "gwei"))
            return {"maxFeePerGas": max_fee, "maxPriorityFeePerGas": priority}
        except Exception:
            return {
                "maxFeePerGas": self.w3.to_wei("0.1", "gwei"),
                "maxPriorityFeePerGas": self.w3.to_wei("0.05", "gwei"),
            }

    def _approve_usdc_if_needed(self, amount_raw: int) -> bool:
        """Approve USDC pour le vault. Retourne True si tx envoyee."""
        current = self.usdc.functions.allowance(
            self.account.address,
            Web3.to_checksum_address(FLUID_VAULT_ADDR),
        ).call()
        if current >= amount_raw:
            return False

        # USDC native Base ne require pas de reset a 0 (contrairement a USDT bridged)
        nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
        tx = self.usdc.functions.approve(
            Web3.to_checksum_address(FLUID_VAULT_ADDR),
            amount_raw,
        ).build_transaction({
            "from": self.account.address,
            "nonce": nonce,
            "gas": 100_000,
            **self._gas_params(),
            "chainId": CHAIN_ID,
        })
        signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        self.w3.eth.wait_for_transaction_receipt(tx_hash)
        print(f"[fluid] Approve USDC: {self.w3.to_hex(tx_hash)}")
        return True

    def deposit(self, amount_usd: float) -> DepositResult:
        """Depose `amount_usd` USDC -> mint fUSDC shares."""
        if amount_usd <= 0:
            return DepositResult(success=False, error="amount_usd must be > 0")

        amount_raw = int(amount_usd * 1e6)

        # Verifier balance USDC du wallet
        usdc_balance = self.usdc.functions.balanceOf(self.account.address).call()
        if usdc_balance < amount_raw:
            return DepositResult(
                success=False,
                error=f"USDC wallet insuffisant: have {usdc_balance/1e6:.2f}, need {amount_usd:.2f}",
            )

        try:
            self._approve_usdc_if_needed(amount_raw)

            nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
            tx = self.vault.functions.deposit(
                amount_raw,
                self.account.address,
            ).build_transaction({
                "from": self.account.address,
                "nonce": nonce,
                "gas": 400_000,
                **self._gas_params(),
                "chainId": CHAIN_ID,
            })
            signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
            tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
            print(f"[fluid] Deposit ${amount_usd:.2f} : {self.w3.to_hex(tx_hash)}")
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)

            if receipt.status != 1:
                return DepositResult(
                    success=False,
                    tx_hash=self.w3.to_hex(tx_hash),
                    error="Transaction reverted",
                )

            return DepositResult(
                success=True,
                tx_hash=self.w3.to_hex(tx_hash),
                amount_deposited_usd=amount_usd,
            )
        except Exception as e:
            return DepositResult(success=False, error=str(e))

    # ==========================================
    # WRITE - WITHDRAW
    # ==========================================
    def withdraw(self, amount_usd: float = None) -> WithdrawResult:
        """
        Retire `amount_usd` (ou tout si None).
        On utilise redeem(shares) pour withdraw all (plus precis que withdraw(assets)).
        """
        try:
            current_shares = self.shares_token.functions.balanceOf(self.account.address).call()
            if current_shares == 0:
                return WithdrawResult(
                    success=False,
                    error="Aucune position Fluid a retirer",
                )

            current_assets = self.vault.functions.convertToAssets(current_shares).call()

            if amount_usd is None:
                # Withdraw all : on redeem TOUTES les shares
                shares_to_redeem = current_shares
                expected_assets = current_assets
            else:
                amount_raw = int(amount_usd * 1e6)
                if amount_raw >= current_assets:
                    # Plus que la position -> on prend tout
                    shares_to_redeem = current_shares
                    expected_assets = current_assets
                else:
                    shares_to_redeem = self.vault.functions.convertToShares(amount_raw).call()
                    expected_assets = amount_raw

            nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
            tx = self.vault.functions.redeem(
                shares_to_redeem,
                self.account.address,
                self.account.address,
            ).build_transaction({
                "from": self.account.address,
                "nonce": nonce,
                "gas": 400_000,
                **self._gas_params(),
                "chainId": CHAIN_ID,
            })
            signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
            tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
            print(f"[fluid] Withdraw ${expected_assets/1e6:.2f} : {self.w3.to_hex(tx_hash)}")
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)

            if receipt.status != 1:
                return WithdrawResult(
                    success=False,
                    tx_hash=self.w3.to_hex(tx_hash),
                    error="Transaction reverted",
                )

            return WithdrawResult(
                success=True,
                tx_hash=self.w3.to_hex(tx_hash),
                amount_withdrawn_usd=expected_assets / 1e6,
            )
        except Exception as e:
            return WithdrawResult(success=False, error=str(e))

    def claim_rewards(self) -> dict:
        """Fluid n'a pas de token reward externe (sauf rewards lendings indirects). No-op."""
        return {}


if __name__ == "__main__":
    # Test en lecture seule (pas de tx)
    a = FluidAdapter()
    print(f"Adapter   : {a.name}")
    print(f"Wallet    : {a.account.address}")
    print(f"USDC bal  : {a.usdc.functions.balanceOf(a.account.address).call() / 1e6:.4f}")
    print(f"Position  : ${a.get_balance_usd():.4f}")
    print(f"Vault TVL : ${a.get_total_assets_usd():,.2f}")
    print(f"Health    : {a.get_health()}")
