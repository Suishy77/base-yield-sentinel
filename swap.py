"""
SWAP.PY - Swap USDT <-> USDC via Aerodrome Slipstream
=======================================================
Reutilise le pool USDC/USDT 0.0009% (tickSpacing=1) qu'on connait deja.
Pool : 0xa41Bc0AFfbA7Fd420d186b84899d7ab2aC57fcD1

Usage : si le bot a un solde USDT mais doit deposer en USDC, swap automatique.
"""

import os
import time
from web3 import Web3
from dotenv import load_dotenv

from rpc import make_w3

load_dotenv()

PRIVATE_KEY = os.getenv("PRIVATE_KEY")
CHAIN_ID = 8453

USDC_ADDR = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDT_ADDR = "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2"
SWAP_ROUTER_ADDR = "0xBE6D8f0d05cC4be24d5167a3eF062215bE6D18a5"
POOL_ADDR = "0xa41Bc0AFfbA7Fd420d186b84899d7ab2aC57fcD1"
TICK_SPACING = 1

ERC20_ABI = [
    {"inputs": [{"name": "_spender", "type": "address"}, {"name": "_value", "type": "uint256"}],
     "name": "approve", "outputs": [{"type": "bool"}], "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}, {"name": "spender", "type": "address"}],
     "name": "allowance", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "account", "type": "address"}],
     "name": "balanceOf", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
]

# Slipstream router : exactInputSingle utilise tickSpacing au lieu de fee
ROUTER_ABI = [{
    "inputs": [{"components": [
        {"name": "tokenIn", "type": "address"},
        {"name": "tokenOut", "type": "address"},
        {"name": "tickSpacing", "type": "int24"},
        {"name": "recipient", "type": "address"},
        {"name": "deadline", "type": "uint256"},
        {"name": "amountIn", "type": "uint256"},
        {"name": "amountOutMinimum", "type": "uint256"},
        {"name": "sqrtPriceLimitX96", "type": "uint160"}
    ], "name": "params", "type": "tuple"}],
    "name": "exactInputSingle",
    "outputs": [{"name": "amountOut", "type": "uint256"}],
    "stateMutability": "payable",
    "type": "function"
}]

POOL_ABI = [{
    "inputs": [], "name": "slot0", "outputs": [
        {"name": "sqrtPriceX96", "type": "uint160"},
        {"name": "tick", "type": "int24"},
        {"name": "observationIndex", "type": "uint16"},
        {"name": "observationCardinality", "type": "uint16"},
        {"name": "observationCardinalityNext", "type": "uint16"},
        {"name": "unlocked", "type": "bool"}
    ], "stateMutability": "view", "type": "function"
}]


class SwapExecutor:
    """Swap stable<->stable via Aerodrome Slipstream."""

    def __init__(self, w3=None):
        if not PRIVATE_KEY:
            raise EnvironmentError("PRIVATE_KEY manquant")
        # w3 injectable : provider partage avec l'orchestrator (nonce coherent).
        self.w3 = w3 if w3 is not None else make_w3()
        self.account = self.w3.eth.account.from_key(PRIVATE_KEY)
        self.router = self.w3.eth.contract(
            address=Web3.to_checksum_address(SWAP_ROUTER_ADDR), abi=ROUTER_ABI
        )
        self.pool = self.w3.eth.contract(
            address=Web3.to_checksum_address(POOL_ADDR), abi=POOL_ABI
        )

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

    def get_pool_price(self) -> float:
        """Lit le prix USDT/USDC actuel du pool. Au peg = 1.0."""
        # Token0 = USDC (adresse plus petite), Token1 = USDT
        # Price = (sqrtPriceX96 / 2^96)^2 = USDT par USDC (ratio token1/token0)
        slot0 = self.pool.functions.slot0().call()
        sqrt_p = slot0[0]
        return (sqrt_p / (2 ** 96)) ** 2

    def get_balances(self) -> tuple[float, float]:
        """Retourne (USDC_balance, USDT_balance) du wallet."""
        usdc = self.w3.eth.contract(address=Web3.to_checksum_address(USDC_ADDR), abi=ERC20_ABI)
        usdt = self.w3.eth.contract(address=Web3.to_checksum_address(USDT_ADDR), abi=ERC20_ABI)
        u_bal = usdc.functions.balanceOf(self.account.address).call() / 1e6
        t_bal = usdt.functions.balanceOf(self.account.address).call() / 1e6
        return u_bal, t_bal

    def _approve_if_needed(self, token_addr: str, amount_raw: int) -> None:
        token = self.w3.eth.contract(address=Web3.to_checksum_address(token_addr), abi=ERC20_ABI)
        current = token.functions.allowance(
            self.account.address,
            Web3.to_checksum_address(SWAP_ROUTER_ADDR),
        ).call()
        if current >= amount_raw:
            return

        # USDT bridged peut requerir reset a 0 d'abord (sauf sur Base ou rarement le cas)
        if current > 0 and token_addr.lower() == USDT_ADDR.lower():
            nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
            tx0 = token.functions.approve(
                Web3.to_checksum_address(SWAP_ROUTER_ADDR), 0
            ).build_transaction({
                "from": self.account.address, "nonce": nonce, "gas": 100_000,
                **self._gas_params(), "chainId": CHAIN_ID,
            })
            signed = self.w3.eth.account.sign_transaction(tx0, PRIVATE_KEY)
            self.w3.eth.send_raw_transaction(signed.raw_transaction)
            self.w3.eth.wait_for_transaction_receipt(
                self.w3.keccak(signed.raw_transaction)
            )

        nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
        tx = token.functions.approve(
            Web3.to_checksum_address(SWAP_ROUTER_ADDR), amount_raw
        ).build_transaction({
            "from": self.account.address, "nonce": nonce, "gas": 100_000,
            **self._gas_params(), "chainId": CHAIN_ID,
        })
        signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        self.w3.eth.wait_for_transaction_receipt(tx_hash)
        print(f"[swap] Approve {token_addr[:10]}... : {self.w3.to_hex(tx_hash)}")

    def swap(
        self,
        token_in: str,
        token_out: str,
        amount_in_usd: float,
        max_slippage_bps: int = 30,
    ) -> dict:
        """
        Swap stable -> stable.
        amount_in_usd : montant en USD (les deux tokens sont 6 decimals).
        max_slippage_bps : 30 = 0.3% (genereux pour stables).
        """
        if amount_in_usd <= 0:
            return {"success": False, "error": "amount_in_usd must be > 0"}

        amount_in_raw = int(amount_in_usd * 1e6)

        # Approve si necessaire
        try:
            self._approve_if_needed(token_in, amount_in_raw)
        except Exception as e:
            return {"success": False, "error": f"Approve failed: {e}"}

        # Calculer min_out via prix pool
        try:
            pool_price = self.get_pool_price()  # USDT/USDC ratio
        except Exception as e:
            return {"success": False, "error": f"Cannot read pool price: {e}"}

        # Si tokenIn = USDC (token0), out = USDT : output = input * pool_price
        # Si tokenIn = USDT (token1), out = USDC : output = input / pool_price
        if token_in.lower() == USDC_ADDR.lower():
            expected_out = amount_in_usd * pool_price
        else:
            expected_out = amount_in_usd / pool_price

        min_out_raw = int(expected_out * 1e6 * (10000 - max_slippage_bps) / 10000)

        # Build tx
        try:
            nonce = self.w3.eth.get_transaction_count(self.account.address, "pending")
            params = {
                "tokenIn": Web3.to_checksum_address(token_in),
                "tokenOut": Web3.to_checksum_address(token_out),
                "tickSpacing": TICK_SPACING,
                "recipient": self.account.address,
                "deadline": int(time.time()) + 120,
                "amountIn": amount_in_raw,
                "amountOutMinimum": min_out_raw,
                "sqrtPriceLimitX96": 0,
            }
            tx = self.router.functions.exactInputSingle(params).build_transaction({
                "from": self.account.address,
                "nonce": nonce,
                "gas": 300_000,
                **self._gas_params(),
                "chainId": CHAIN_ID,
            })
            signed = self.w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
            tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
            print(f"[swap] {amount_in_usd:.4f} {token_in[:10]}... -> {token_out[:10]}... : {self.w3.to_hex(tx_hash)}")
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)

            if receipt.status != 1:
                return {"success": False, "tx_hash": self.w3.to_hex(tx_hash), "error": "Reverted"}

            return {
                "success": True,
                "tx_hash": self.w3.to_hex(tx_hash),
                "amount_in_usd": amount_in_usd,
                "expected_out_usd": expected_out,
                "pool_price": pool_price,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    def swap_all_usdt_to_usdc(self, max_slippage_bps: int = 30) -> dict:
        """Convertit tout l'USDT du wallet en USDC."""
        _, usdt_bal = self.get_balances()
        if usdt_bal < 0.01:
            return {"success": True, "skipped": True, "reason": "No USDT to swap"}
        return self.swap(USDT_ADDR, USDC_ADDR, usdt_bal, max_slippage_bps)


if __name__ == "__main__":
    s = SwapExecutor()
    print(f"Wallet  : {s.account.address}")
    u, t = s.get_balances()
    print(f"USDC    : {u:.4f}")
    print(f"USDT    : {t:.4f}")
    print(f"Pool px : {s.get_pool_price():.6f} (USDT/USDC)")
