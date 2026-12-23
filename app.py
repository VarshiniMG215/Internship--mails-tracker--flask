import os, re, json, base64, sqlite3, threading, time
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.parse import urlencode

from dotenv import load_dotenv
from flask import Flask, render_template, redirect, request, session, url_for
from google import genai
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

load_dotenv()
ai = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY") or os.urandom(32)  # signs the login cookie
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"  # other sites can't post with your login
lock = threading.Lock()  # one sync at a time

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly",
          "https://www.googleapis.com/auth/gmail.send"]
REDIRECT = "http://127.0.0.1:5000/callback"

# ---------- Database ----------
def db():
    con = sqlite3.connect("tracker_web.db")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, token TEXT, last_summary TEXT)")
    con.execute("""CREATE TABLE IF NOT EXISTS tasks (
        user TEXT, msg_id TEXT, subject TEXT, company TEXT, role TEXT, type TEXT,
        task TEXT, deadline TEXT, status TEXT,
        PRIMARY KEY (user, msg_id))""")
    return con

# ---------- Login with Google ----------
def make_flow(**kwargs):
    return Flow.from_client_secrets_file("web_credentials.json", scopes=SCOPES,
                                         redirect_uri=REDIRECT, **kwargs)

@app.route("/login")
def login():
    flow = make_flow()
    url, state = flow.authorization_url(access_type="offline", prompt="consent select_account")
    session["state"], session["verifier"] = state, flow.code_verifier
    return redirect(url)

@app.route("/callback")
def callback():
    try:
        flow = make_flow(state=session["state"])
        flow.code_verifier = session["verifier"]
        flow.fetch_token(authorization_response=request.url)
        creds = flow.credentials
        email = build("gmail", "v1", credentials=creds).users().getProfile(userId="me").execute()["emailAddress"]
    except Exception as e:
        print("Login failed:", e)
        return "Login failed. Allow both permissions and <a href='/login'>try again</a>.", 400
    con = db()
    con.execute("""INSERT INTO users (email, token) VALUES (?, ?)
                   ON CONFLICT(email) DO UPDATE SET token=excluded.token""", (email, creds.to_json()))
    con.commit()
    con.close()
    session.clear()
    session["user"] = email
    return redirect("/")

@app.post("/logout")
def logout():
    session.clear()
    return redirect("/")

# ---------- Reading email ----------
def get_body(part, kind):
    if part["mimeType"] == kind and "data" in part["body"]:
        return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", "ignore")
    return "".join(get_body(p, kind) for p in part.get("parts", []))

def read_email(msg):  # plain text first, otherwise HTML without tags
    body = get_body(msg["payload"], "text/plain")
    if not body:
        html = get_body(msg["payload"], "text/html")
        html = re.sub(r"(?s)<(style|script).*?</\1>", " ", html)
        body = re.sub(r"<[^>]+>", " ", html)
    return body.strip() or msg["snippet"]

def clean(text):  # hide private details before sending to the AI
    text = re.sub(r"https?://\S+", "[link]", text)
    text = re.sub(r"(?i)(password|passcode)\s*[:\-]\s*\S+", r"\1: [hidden]", text)
    text = re.sub(r"\S+@\S+", "[email]", text)
    text = re.sub(r"\+?\d[\d -]{8,}\d", "[phone]", text)
    return re.sub(r"(?i)\b(hi|hello|dear)\s+\w+", r"\1 [name]", text)

def extract(text, received):
    prompt = f"""Return one JSON object with keys company, role, type, task, deadline.
type is Interview, Assessment or Assignment, including booked slots. Use null only for ads and newsletters.
deadline format is YYYY-MM-DD HH:MM in India time, or null. For a slot, use its start time.
Email received: {received}
Email: {clean(text)}"""
    for model in ["gemini-3.5-flash", "gemini-3.8-flash"]:  # second is a backup
        try:
            reply = ai.models.generate_content(
                model=model, contents=prompt,
                config={"response_mime_type": "application/json"})
            return json.loads(reply.text)
        except Exception as e:
            error = e
    raise error

def valid_date(value):
    try:
        datetime.strptime(value, "%Y-%m-%d %H:%M")
        return value
    except (TypeError, ValueError):
        return None

# ---------- Calendar and notifications ----------
def calendar_link(t, user):  # opens a filled event; the user clicks Save
    if not t["deadline"]:
        return None
    start = datetime.strptime(t["deadline"], "%Y-%m-%d %H:%M")
    end = start + timedelta(minutes=30)
    return "https://calendar.google.com/calendar/render?" + urlencode({
        "action": "TEMPLATE",
        "text": f"{t['company']}: {t['type']}",
        "dates": f"{start:%Y%m%dT%H%M%S}/{end:%Y%m%dT%H%M%S}",
        "ctz": "Asia/Kolkata",
        "details": t["task"] or "",
        "authuser": user})

def send_mail(gmail, user, title, tasks):
    lines = [f"{t['company']} | {t['type']} | {t['deadline'] or 'no date'}\n{t['task'] or ''}\n"
             f"{'Add to calendar: ' + calendar_link(t, user) if t['deadline'] else ''}\n" for t in tasks]
    mail = EmailMessage()
    mail["To"] = user
    mail["Subject"] = f"Tracker reminder: {title}"  # the search skips these
    mail.set_content("\n".join(lines) or "Nothing pending.")
    raw = base64.urlsafe_b64encode(mail.as_bytes()).decode()
    gmail.users().messages().send(userId="me", body={"raw": raw}).execute()

# ---------- Sync ----------
def sync(user):
    with lock:
        con = db()
        row = con.execute("SELECT * FROM users WHERE email=?", (user,)).fetchone()
        creds = Credentials.from_authorized_user_info(json.loads(row["token"]), SCOPES)
        gmail = build("gmail", "v1", credentials=creds)
        query = ('(interview OR assessment OR assignment OR internship) '
                 'newer_than:30d -subject:"Tracker reminder"')
        found = gmail.users().messages().list(userId="me", q=query, maxResults=20).execute()
        new = []
        for item in found.get("messages", []):
            if con.execute("SELECT 1 FROM tasks WHERE user=? AND msg_id=?", (user, item["id"])).fetchone():
                continue  # already processed
            msg = gmail.users().messages().get(userId="me", id=item["id"]).execute()
            headers = {h["name"].lower(): h["value"] for h in msg["payload"]["headers"]}
            subject = headers.get("subject", "")
            text = subject + "\n" + read_email(msg)
            if re.search(r"\b(otp|one[- ]time password|password reset|reset your password)\b", text, re.I):
                continue  # never send these to the AI
            try:
                d = extract(text, headers.get("date"))
                t = {"company": d.get("company"), "type": d.get("type"), "task": d.get("task"),
                     "deadline": valid_date(d.get("deadline"))}
                status = "pending" if t["type"] else "ignored"
                con.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
                            (user, item["id"], subject, t["company"], d.get("role"),
                             t["type"], t["task"], t["deadline"], status))
                con.commit()
                if status == "pending":
                    new.append(t)
            except Exception as e:
                print("Skipped one, will retry:", e)
        if new:
            send_mail(gmail, user, f"{len(new)} new task(s)", new)

        now = datetime.now()
        if now.hour >= 8 and row["last_summary"] != str(now.date()):  # once a day
            rows = con.execute("""SELECT * FROM tasks WHERE user=? AND status='pending'
                                  AND (deadline IS NULL OR deadline >= ?) ORDER BY deadline""",
                               (user, now.strftime("%Y-%m-%d %H:%M"))).fetchall()
            send_mail(gmail, user, f"today's summary ({len(rows)} pending)", rows)
            con.execute("UPDATE users SET last_summary=? WHERE email=?", (str(now.date()), user))
            con.commit()
        con.close()

def check_regularly():
    while True:
        con = db()
        users = [r["email"] for r in con.execute("SELECT email FROM users")]
        con.close()
        for user in users:
            try:
                sync(user)
            except Exception as e:
                print("Sync failed (log in again if the token expired):", e)
        time.sleep(300)  # every 5 minutes

# ---------- Pages ----------
@app.route("/")
def home():
    user = session.get("user")
    if not user:
        return render_template("login.html")
    con = db()
    rows = con.execute("SELECT * FROM tasks WHERE user=? AND status='pending' ORDER BY deadline", (user,)).fetchall()
    con.close()
    now = datetime.now()
    sections = {"Today": [], "Tomorrow": [], "Later": [], "Missed in the last 7 days": [], "No date given": []}
    for r in rows:
        t = dict(r)
        t["link"] = calendar_link(t, user)
        if not t["deadline"]:
            sections["No date given"].append(t)
            continue
        due = datetime.strptime(t["deadline"], "%Y-%m-%d %H:%M")
        days = (due.date() - now.date()).days
        if due < now:
            if days >= -7:
                sections["Missed in the last 7 days"].append(t)
        else:
            sections["Today" if days == 0 else "Tomorrow" if days == 1 else "Later"].append(t)
    return render_template("index.html", sections=sections, user=user)

@app.post("/sync")
def sync_now():
    if "user" in session:
        sync(session["user"])
    return redirect("/")

@app.post("/done/<msg_id>")
def done(msg_id):
    con = db()
    con.execute("UPDATE tasks SET status='done' WHERE user=? AND msg_id=?", (session.get("user"), msg_id))
    con.commit()
    con.close()
    return redirect("/")

if __name__ == "__main__":
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # allows http, for your laptop only
    threading.Thread(target=check_regularly, daemon=True).start()
    app.run()
