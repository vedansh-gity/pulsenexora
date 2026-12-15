# NEXORA PULSE — Your Digital Universe

A WhatsApp-Desktop-style messenger built with **Python, Streamlit and SQLite**, with embedded **VDO.Ninja** video calls.
No Supabase, no Firebase, no API keys, no secrets, no SQL to run by hand.

## Files

```
NEXORA_Chat/
├── app.py                  the whole application (UI, logic, SQLite schema and queries)
├── requirements.txt        streamlit>=1.68,<2
├── README.md               this file
└── .streamlit/config.toml  dark theme and server settings
```

`nexora_chat.db` is created automatically next to `app.py` the first time someone opens the app.

## Install and run (Windows, macOS, Linux)

Requires Python 3.10 or newer.

```
pip install -r requirements.txt
streamlit run app.py
```

Open the URL Streamlit prints (usually http://localhost:8501).
To try it alone, open a second browser profile or a private window and sign up as a second user.

## Using the app

1. **Sign up** (username, display name, password). You get a Pulse ID such as `PULSE-AB123-DG345`.
2. Open **Add**, paste a friend's Pulse ID, press **Find user**, then **Send friend request**.
3. Your friend opens **Requests** and presses **Accept** (or **Decline**).
4. Pick the contact under **Chats** and type. Enter sends. Messages refresh automatically every 2 seconds.
5. **Video call** (top right) starts a call in the same window. The other person sees a banner with **Join video call**.
6. **Search** filters the current conversation. **More** holds your profile, your Pulse ID and **Remove contact**.

## How video calling works

Each conversation owns a random, private VDO.Ninja room and password stored in the database. Both people
always load the same URL: `https://vdo.ninja/?room=<room>&password=<password>&label=<your name>`.
Only the documented `room`, `password` and `label` parameters are used. The call is an iframe inside NEXORA,
so there is no redirect. **End call** leaves the call and clears the "call in progress" banner.

Honest limitations:
- Browsers ask for camera and microphone permission; if it was denied, allow it from the address-bar icon and press **Rejoin call**.
- Calls need HTTPS or `localhost`. Streamlit Community Cloud provides HTTPS.
- VDO.Ninja is peer-to-peer. Strict corporate networks or some mobile networks may need a TURN relay, which this app does not provide.
- Screen sharing is not enabled, because the iframe permissions Streamlit grants do not include it.
- If one person ends the call, the other stays in the room until they press **End call**.

## Deploy on Streamlit Community Cloud

1. Create a GitHub repository and upload `app.py`, `requirements.txt`, `README.md` and `.streamlit/config.toml`
   (keep the folder layout; do not upload `nexora_chat.db`).
2. Go to https://share.streamlit.io, sign in with GitHub and choose **Create app**.
3. Select the repository, the branch, and `app.py` as the main file, then **Deploy**.

**Important: SQLite on Community Cloud is not durable.** The app's disk is ephemeral. The database
(accounts, contacts and messages) is wiped whenever the app restarts, is redeployed, or sleeps after inactivity
and wakes again. Treat a Community Cloud deployment as a demo. For permanent storage, run NEXORA on a
machine or VPS with a persistent disk (back up `nexora_chat.db`), or move to a hosted database, which this
project intentionally does not use.

## Other honest limitations

- **Login is per browser tab.** Streamlit sessions are in memory, so a page refresh logs you out. Accounts are persistent; sessions are not.
- **"Real time" is polling every 2 seconds** (Streamlit fragments), not WebSockets. A message you send appears instantly for you and within about 2 seconds for the other person.
- **Online status** means "active in the last 30 seconds".
- **Messages are not end-to-end encrypted.** They are stored as plain text in `nexora_chat.db`; passwords are stored only as salted PBKDF2-SHA256 hashes. Serve the app over HTTPS if you expose it beyond your own machine.
- If you scroll up to read history, a newly arrived message may jump the view back to the bottom.
- Removing a contact keeps the old chat history; it comes back if you become contacts again.
- SQLite handles a small community comfortably. It is not meant for thousands of simultaneous users.
