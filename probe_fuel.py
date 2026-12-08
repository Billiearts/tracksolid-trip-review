"""
probe_fuel.py — Check if Tracksolid provides fuel level data.

Usage:
  python probe_fuel.py 865135061397954
"""
import sys
import json
from jimi import api_call

def probe(imei):
    print(f"Probing device {imei}...")
    
    # 'jimi.device.location.get' is the standard method for live status
    try:
        response = api_call("jimi.device.location.get", {"imeis": imei})
    except Exception as exc:
        print(f"API Call failed: {exc}")
        return

    if response.get("code") != 0:
        print(f"API returned error: {response}")
        return

    result = response.get("result") or []
    if not result:
        print("No data returned for this IMEI.")
        return

    data = result[0]
    
    print("\n" + "="*50)
    print("RAW API RESPONSE:")
    print("="*50)
    print(json.dumps(data, indent=4))
    print("="*50)

    # Check for common fuel/oil sensor keys
    print("\nLooking for fuel-related keys...")
    found_fuel = False
    for key, value in data.items():
        lower_key = str(key).lower()
        if any(k in lower_key for k in ["fuel", "oil", "sensor", "adc", "tank"]):
            print(f"  -> FOUND: {key} = {value}")
            found_fuel = True
            
    if not found_fuel:
        print("  -> No explicit fuel keys found in the top-level response.")
        print("     (Fuel might be nested inside 'sensors' or similar)")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python probe_fuel.py <IMEI>")
        sys.exit(1)
    probe(sys.argv[1])