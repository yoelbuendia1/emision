from pymongo import MongoClient
import json
import os

def check_config():
    client = MongoClient("mongodb://localhost:27017/") # Assuming local mongo as per typical docker setup
    db = client["llano_dla_torre"]
    config = db["cu_config"].find_one({"propiedad": "emision_cfdi40_api"})
    
    if config:
        print("Config found:")
        # Print without the large mapping to keep it readable
        config_no_mapping = {k: v for k, v in config.items() if k != 'mapping'}
        print(json.dumps(config_no_mapping, indent=2, default=str))
    else:
        print("Config not found for property 'emision_cfdi40_api'")

    # Check client_config in the main DB if it exists
    # Based on util_dependencies.py it might be in 'admin' or same DB
    client_settings = db["client_config"].find_one({})
    if client_settings:
        print("\nClient settings found:")
        print(json.dumps(client_settings, indent=2, default=str))

if __name__ == "__main__":
    check_config()
