"""One-time helper: prints a long-lived YouTube OAuth refresh token (youtube.force-ssl scope).

Usage (on a computer with a browser):
    pip install google-auth-oauthlib
    python scripts/get_refresh_token.py client_secret.json
Create client_secret.json in Google Cloud Console -> Credentials -> OAuth client ID -> "Desktop app".
"""
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]

if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "client_secret.json"
    flow = InstalledAppFlow.from_client_secrets_file(path, SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    print("\nCLIENT_ID     :", creds.client_id)
    print("CLIENT_SECRET :", creds.client_secret)
    print("REFRESH_TOKEN :", creds.refresh_token)
    print("\nSave these as GitHub Secrets: YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN")
