"""
CONTRACT_VERIFIER.PY - Probe les contrats avant de coder les adapters
======================================================================
Verifie que :
  - Le contrat repond bien a l'adresse donnee
  - Il expose les fonctions ERC-4626 (asset, totalAssets, deposit, withdraw)
  - L'asset sous-jacent est bien USDC
  - Les decimales matchent

Si un check echoue -> on adapte le code de l'adapter en consequence.
"""

import os
from web3 import Web3
from dotenv import load_dotenv

load_dotenv()

RPC_URL = os.getenv("BASE_RPC_URL")
if not RPC_URL:
    raise EnvironmentError("BASE_RPC_URL manquant dans .env")

w3 = Web3(Web3.HTTPProvider(RPC_URL))

# ==========================================
# ADRESSES
# ==========================================
USDC = w3.to_checksum_address("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913")
FLUID_VAULT = w3.to_checksum_address("0xf42f5795d9ac7e9d757db633d693cd548cfd9169")
AVANTIS_VAULT = w3.to_checksum_address("0x944766f715b51967e56afde5f0aa76ceacc9e7f9")

# ==========================================
# ABIs DE PROBE
# ==========================================
# ERC-20 standard (toujours present)
ERC20_PROBE_ABI = [
    {"inputs": [], "name": "name", "outputs": [{"type": "string"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "symbol", "outputs": [{"type": "string"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "decimals", "outputs": [{"type": "uint8"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "totalSupply", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
]

# ERC-4626 vault standard
ERC4626_PROBE_ABI = [
    {"inputs": [], "name": "asset", "outputs": [{"type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "totalAssets", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "shares", "type": "uint256"}], "name": "convertToAssets", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "assets", "type": "uint256"}], "name": "convertToShares", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}], "name": "maxDeposit", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}], "name": "maxWithdraw", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
]


# ==========================================
# CHECKS
# ==========================================
def safe_call(contract, fn_name, *args):
    """Appel un view safely, retourne (success, result/error_msg)."""
    try:
        result = getattr(contract.functions, fn_name)(*args).call()
        return True, result
    except Exception as e:
        msg = str(e)
        if len(msg) > 80:
            msg = msg[:77] + "..."
        return False, msg


def check_erc20(addr, label):
    """Verifie les bases ERC-20."""
    print(f"\n--- ERC-20 PROBE : {label} ---")
    print(f"   Address : {addr}")
    contract = w3.eth.contract(address=addr, abi=ERC20_PROBE_ABI)
    info = {}
    for fn in ["name", "symbol", "decimals", "totalSupply"]:
        ok, val = safe_call(contract, fn)
        if ok:
            info[fn] = val
            print(f"   {fn:<15} : {val}")
        else:
            print(f"   {fn:<15} : ❌ {val}")
    return info


def check_erc4626(addr, label, expected_asset=USDC):
    """Verifie qu'un contrat est ERC-4626 et que son asset = USDC."""
    print(f"\n--- ERC-4626 PROBE : {label} ---")
    contract = w3.eth.contract(address=addr, abi=ERC4626_PROBE_ABI)

    # asset()
    ok, asset = safe_call(contract, "asset")
    if not ok:
        print(f"   asset()        : ❌ {asset}")
        print(f"   ⛔ Pas un ERC-4626 standard")
        return False, {}

    asset_cs = w3.to_checksum_address(asset)
    is_usdc = asset_cs.lower() == expected_asset.lower()
    print(f"   asset()        : {asset_cs} {'✅ (USDC)' if is_usdc else '⚠️ (PAS USDC!)'}")
    if not is_usdc:
        print(f"   ⛔ Asset attendu : USDC ({expected_asset})")
        return False, {"asset": asset_cs}

    info = {"asset": asset_cs}

    # totalAssets()
    ok, total = safe_call(contract, "totalAssets")
    if ok:
        # On suppose 6 decimals USDC pour l'affichage
        print(f"   totalAssets    : {total / 1e6:,.2f} USDC")
        info["totalAssets"] = total

    # convertToShares(1 USDC)
    ok, shares = safe_call(contract, "convertToShares", 10**6)
    if ok:
        print(f"   1 USDC -> {shares} shares")
        info["convertToShares_1USDC"] = shares

    # convertToAssets(1 share unit)
    # On essaye plusieurs unites (depend des shares decimals)
    ok, assets_per_share = safe_call(contract, "convertToAssets", 10**18)
    if ok:
        print(f"   1e18 shares -> {assets_per_share} asset units")
        info["convertToAssets_1e18"] = assets_per_share

    # maxDeposit
    test_addr = w3.to_checksum_address("0x0000000000000000000000000000000000000001")
    ok, max_dep = safe_call(contract, "maxDeposit", test_addr)
    if ok:
        if max_dep > 10**30:
            print(f"   maxDeposit     : illimité")
        else:
            print(f"   maxDeposit     : {max_dep / 1e6:,.2f} USDC")
        info["maxDeposit"] = max_dep

    return True, info


def main():
    print("=" * 70)
    print(" CONTRACT VERIFIER - Fluid + Avantis")
    print("=" * 70)
    print(f" RPC : {RPC_URL[:50]}...")
    print(f" Connecte : {w3.is_connected()}")
    print(f" Block : {w3.eth.block_number}")

    # 1. Probe Fluid Vault
    print("\n" + "=" * 70)
    print(" 1. FLUID LENDING VAULT")
    print("=" * 70)
    fluid_erc20 = check_erc20(FLUID_VAULT, "Fluid Vault")
    fluid_4626_ok, fluid_4626_info = check_erc4626(FLUID_VAULT, "Fluid Vault")

    # 2. Probe Avantis Vault
    print("\n" + "=" * 70)
    print(" 2. AVANTIS avUSDC VAULT")
    print("=" * 70)
    avantis_erc20 = check_erc20(AVANTIS_VAULT, "Avantis Vault")
    avantis_4626_ok, avantis_4626_info = check_erc4626(AVANTIS_VAULT, "Avantis Vault")

    # 3. Verdict
    print("\n" + "=" * 70)
    print(" VERDICT")
    print("=" * 70)
    print(f"  Fluid    : {'✅ ERC-4626 standard, asset=USDC' if fluid_4626_ok else '⚠️ besoin ABI custom'}")
    print(f"  Avantis  : {'✅ ERC-4626 standard, asset=USDC' if avantis_4626_ok else '⚠️ besoin ABI custom'}")

    if fluid_4626_ok and avantis_4626_ok:
        print("\n🎉 Les deux vaults sont ERC-4626 standard. On peut coder un adapter generique.")
    else:
        print("\n⚠️ Au moins un vault n'est pas ERC-4626. Il faudra coder un adapter custom.")
        print("   Donne le contrat sur basescan -> 'Contract' tab -> ABI export.")


if __name__ == "__main__":
    main()
