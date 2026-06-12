"""
AVANTIS.PY - Adapter pour Avantis avUSDC Vault sur Base
=========================================================
Vault ERC-4626 standard. Verifie via contract_verifier.py :
  - Address  : 0x944766f715b51967E56aFdE5f0Aa76cEaCc9E7f9
  - Symbol   : avUSDC
  - Asset    : USDC
  - Decimals : 6
  - TVL      : $47.6M

⚠️ AVANTIS : ce vault sert de contrepartie aux traders perpetuels.
Quand les traders perdent (cas typique), le vault gagne. Quand les traders gagnent,
le vault peut perdre. Drawdown possible.

Hard guards a appliquer (voir orchestrator) :
  - Si drawdown position > 5% : reduire la position de moitie
  - Si TVL chute >20% en 24h : evacuation totale (signal bank run)
"""

import os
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

USDC_ADDR = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
AVANTIS_VAULT_ADDR = "0x944766f715b51967E56aFdE5f0Aa76cEaCc9E7f9"

# ==========================================
# ABIs (memes que Fluid car ERC-4626)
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
    {"inputs": [], "name": "asset", "outputs": [{"type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "totalAssets", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "shares", "type": "uint256"}], "name": "convertToAssets",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "assets", "type": "uint256"}], "name": "convertToShares",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}], "name": "balanceOf",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}], "name": "maxWithdraw",
     "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "assets", "type": "uint256"}, {"name": "receiver", "type": "address"}],
     "name": "deposit", "outputs": [{"name": "shares", "type": "uint256"}],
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
class AvantisAdapter(ProtocolAdapter):
    """Adapter pour Avantis avUSDC vault (perp DEX backstop)."""

    def __init__(self, w3=None):
        if not PRIVATE_KEY:
            raise EnvironmentError("PRIVATE_KEY manquant dans .env")
        # w3 injectable : voir FluidAdapter (provider partage = nonce coherent).
        self.w3 = w3 if w3 is not None else make_w3()
        self.account = self.w3.eth.account.from_key(PRIVATE_KEY)
        self.usdc = self.w3.eth.contract(
            address=Web3.to_checksum_address(USDC_ADDR), abi=ERC20_ABI
        )
        self.vault = self.w3.eth.contract(
            address=Web3.to_checksum_address(AVANTIS_VAULT_ADDR), abi=ERC4626_ABI
        )
        self.shares_token = self.w3.eth.contract(
            address=Web3.to_checksum_address(AVANTIS_VAULT_ADDR), abi=ERC20_ABI
        )

    @property
    def name(self) -> str:
        return "avantis"

    @property
    def asset_symbol(self) -> str:
        return "USDC"

    # ==========================================
    # READ
    # ==========================================
    def get_balance_usd(self) -> float:
        try:
            shares = self.shares_token.functions.balanceOf(self.account.address).call()
            if shares == 0:
                return 0.0
            assets = self.vault.functions.convertToAssets(shares).call()
            return assets / 1e6
        except Exception as e:
            print(f"[avantis] get_balance_usd error: {e}")
            return 0.0

    def get_apy(self) -> float:
        return -1.0  # via external scanner

    def get_total_assets_usd(self) -> float:
        try:
            return self.vault.functions.totalAssets().call() / 1e6
        except Exception as e:
            print(f"[avantis] get_total_assets_usd error: {e}")
            return 0.0

    def get_health(self) -> ProtocolHealth:
        tvl = self.get_total_assets_usd()
        notes = []
        # Avantis-specific : si la position perso a un drawdown, le noter
        # (fait dans safety_guards.check_position_drawdown via state.json)
        return ProtocolHealth(
            is_healthy=tvl > 5_000_000,  # plus haut seuil que Fluid (perp DEX = stress)
            tvl_usd=tvl,
            apy_current=-1.0,
            notes=notes,
        )

    # ==========================================
    # WRITE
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
        current = self.usdc.functions.allowance(
            self.account.address,
            Web3.to_checksum_address(AVANTIS_VAULT_ADDR),
        ).call()
        if current >= amount_raw:
            return False

        nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
        tx = self.usdc.functions.approve(
            Web3.to_checksum_address(AVANTIS_VAULT_ADDR),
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
        print(f"[avantis] Approve USDC: {self.w3.to_hex(tx_hash)}")
        return True

    def deposit(self, amount_usd: float) -> DepositResult:
        if amount_usd <= 0:
            return DepositResult(success=False, error="amount_usd must be > 0")

        amount_raw = int(amount_usd * 1e6)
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
                "gas": 500_000,
                **self._gas_params(),
                "chainId": CHAIN_ID,
            })
            signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
            tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
            print(f"[avantis] Deposit ${amount_usd:.2f} : {self.w3.to_hex(tx_hash)}")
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

    def withdraw(self, amount_usd: float = None) -> WithdrawResult:
        try:
            current_shares = self.shares_token.functions.balanceOf(self.account.address).call()
            if current_shares == 0:
                return WithdrawResult(success=False, error="Aucune position Avantis a retirer")

            current_assets = self.vault.functions.convertToAssets(current_shares).call()

            if amount_usd is None:
                shares_to_redeem = current_shares
                expected_assets = current_assets
            else:
                amount_raw = int(amount_usd * 1e6)
                if amount_raw >= current_assets:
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
                "gas": 500_000,
                **self._gas_params(),
                "chainId": CHAIN_ID,
            })
            signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
            tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
            print(f"[avantis] Withdraw ${expected_assets/1e6:.2f} : {self.w3.to_hex(tx_hash)}")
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
        """
        Avantis n'a pas (encore) de token de gouvernance distribuer en rewards.
        Le yield est entierement reflete dans la croissance des shares (price-per-share).
        """
        return {}


if __name__ == "__main__":
    a = AvantisAdapter()
    print(f"Adapter   : {a.name}")
    print(f"Wallet    : {a.account.address}")
    print(f"Position  : ${a.get_balance_usd():.4f}")
    print(f"Vault TVL : ${a.get_total_assets_usd():,.2f}")
    print(f"Health    : {a.get_health()}")
