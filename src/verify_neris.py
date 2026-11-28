import os
import sys
from dotenv import load_dotenv
from neris_api_client import NerisApiClient, Config

def main():
    # 1. Load environment variables from .env
    load_dotenv()

    client_id = os.getenv("NERIS_CLIENT_ID")
    client_secret = os.getenv("NERIS_CLIENT_SECRET")
    base_url = os.getenv("NERIS_BASE_URL", "https://api-test.neris.fsri.org/v1")
    entity_id = os.getenv("NERIS_ENTITY_ID")

    # Verify all required variables exist
    missing = [
        name for name, val in [
            ("NERIS_CLIENT_ID", client_id),
            ("NERIS_CLIENT_SECRET", client_secret),
            ("NERIS_ENTITY_ID", entity_id),
        ] if not val
    ]
    if missing:
        print(f"ERROR: Missing required .env variables: {', '.join(missing)}")
        sys.exit(1)

    print(f"1. Environment variables loaded.")
    print(f"   Target URL: {base_url}")
    print(f"   Target Entity: {entity_id}\n")

    # 2. Initialize the NERIS API Client using OAuth 2.0 client_credentials
    try:
        client = NerisApiClient(
            Config(
                base_url=base_url,
                grant_type="client_credentials",
                client_id=client_id,
                client_secret=client_secret,
                user_agent="ClintonCRRTest/1.0",
            )
        )
        print("2. NERIS API client initialized. Requesting entity data...\n")

        # 3. Fetch your test department to verify both authentication and enrollment
        entity = client.get_entity(entity_id)

        print("SUCCESS: Connected to NERIS and retrieved your test department.")
        print(f"   Department Name: {getattr(entity, 'name', 'N/A')}")
        print(f"   NERIS ID:        {getattr(entity, 'neris_id', entity_id)}")

    except Exception as e:
        print("FAILED: Could not complete the NERIS API request.")
        print(f"   Error details: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
