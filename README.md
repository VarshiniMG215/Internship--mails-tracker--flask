# Internship Deadline Tracker

Reads internship emails from Gmail, uses the Gemini API to pull out the company, task and deadline, stores them in SQLite, shows them on a Flask dashboard and sends a daily summary email.

## Run it
1. `pip install -r requirements.txt`
2. Add `GEMINI_API_KEY` to a `.env` file. `NOTIFY_EMAIL` is optional.
3. Enable the Gmail API and save your desktop OAuth client file as `credentials.json`.
4. `python app.py`, then open http://127.0.0.1:5000

## Limits
- Runs locally. The daily summary is sent only while the app is running.
- AI extraction can be wrong, so check the original email.
