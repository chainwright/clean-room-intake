"""HTTP API for the clerk (Intake) and the controller (Receipts). One process on the Vultr VM.

POST /api/intake            multipart file, or {"sample": "<name>"}  -> {"id"}
GET  /api/intake/{id}       live state, fields, flags, receipts
GET  /api/intakes           the queue, newest first
POST /api/intake/{id}/pay   clerk: send to pay list (refused while a blocking flag isn't approved)
POST /api/intake/{id}/approve   controller approves the flags
GET  /api/samples           the demo inbox (fictional files, incl. our harmless trap)
"""
from __future__ import annotations

import email
import urllib.error
import urllib.request
import os
import re
import threading
import time
import uuid
from email import policy
from typing import Optional

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import agent, devmode, flags, sandbox

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INBOX = os.path.join(ROOT, "demo", "inbox")
MAX_BYTES = 10 * 1024 * 1024
# A public demo must not be farmed: each visitor gets a fair share per hour, the site has a daily ceiling,
# and only a few rooms run at once (the VM has 2 vCPU). A visitor over a limit gets a plain sentence.
PER_IP_PER_HOUR = int(os.environ.get("CLEANROOM_PER_IP_PER_HOUR", "30"))
PER_DAY = int(os.environ.get("CLEANROOM_PER_DAY", "600"))
MAX_RUNNING = int(os.environ.get("CLEANROOM_MAX_RUNNING", "4"))
_quota = {"hour": "", "ip": {}, "day": "", "n": 0}

app = FastAPI(title="Clean Room Intake")


@app.middleware("http")
async def no_stale_ui(request, call_next):
    """The page and its script revalidate on every load, so a deploy is seen at once (reviewers, video takes).
    Every browser gets its own desk: a random visitor id in a cookie scopes every file, receipt, approval and payment,
    so one visitor never sees another's invoice text on the public demo."""
    vid = request.cookies.get("cri_v", "")
    fresh = not re.fullmatch(r"[0-9a-f]{32}", vid)
    if fresh:
        vid = uuid.uuid4().hex
    request.state.vid = vid
    resp = await call_next(request)
    if not request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-cache"
    if fresh:
        resp.set_cookie("cri_v", vid, httponly=True, samesite="lax", secure=request.url.scheme == "https", max_age=7 * 86400)
    return resp


def _mine(req: Request, jid: str) -> dict:
    j = JOBS.get(jid)
    if not j or j.get("owner") != req.state.vid:
        raise HTTPException(404)          # someone else's file looks exactly like no file
    return j
JOBS: dict = {}
LOCK = threading.Lock()


def _unwrap_email(name: str, data: bytes):
    """An .eml is opened for its sender and attachment only; the attachment goes to the clean room like any file."""
    msg = email.message_from_bytes(data, policy=policy.default)
    sender = str(msg.get("From", ""))
    for part in msg.iter_attachments():
        return part.get_filename() or "attachment", part.get_content(), sender
    return name, data, sender


CONTROL_HOSTS = {"https://example.com", "https://1.1.1.1"}   # the only hosts our own HTML test file calls


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def control(name: str, attempts: list, data: bytes = b"") -> list:
    """For OUR OWN test files only: check the hosts the page tried, from the server outside the room, as proof that the
    failure inside came from the room's walls and not from a dead address. Never for a stranger's file (that would let
    a file make the server call out for it): an allowlist of our two demo hosts, bare scheme://host/, no redirects,
    at most two requests, nothing from the file sent."""
    path = os.path.join(INBOX, os.path.basename(name))
    if "TESTFILE" not in name or not os.path.isfile(path) or open(path, "rb").read() != data:
        return []                                 # the bytes must BE our sample, not just carry its name
    opener = urllib.request.build_opener(_NoRedirect)
    seen, out = set(), []
    for a in attempts:
        m = re.match(r"(https?://[^/\s'\"]+)", a.get("detail", ""))
        if a.get("what") != "browser" or not m or m.group(1) not in CONTROL_HOSTS or m.group(1) in seen or len(seen) >= 2:
            continue
        seen.add(m.group(1))
        t = time.time()
        try:
            with opener.open(m.group(1) + "/", timeout=4) as r:
                res = f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            res = f"HTTP {e.code}"
        except Exception as e:
            res = f"no answer ({type(e).__name__})"
        out.append({"host": m.group(1), "result": res, "ms": round((time.time() - t) * 1000)})
    return out


def _work(job_id: str, name: str, data: bytes, sender: str):
    job = JOBS[job_id]

    def on_state(s, why=""):
        with LOCK:
            st = {"state": s, "at": time.time()}
            if why:
                st["why"] = str(why)[:90]       # room-side text: shown escaped, never fed anywhere but the model's retry
            job["states"].append(st)
            job["state"] = s

    try:
        if devmode.ON:   # laptop UI work only: no walls, scripted model (see devmode.py)
            it = agent.run(name, data, llm=devmode.fake_llm, cmd_for=devmode.local_cmd, on_state=on_state)
        else:
            it = agent.run(name, data, on_state=on_state)
        attempts = [a for t in it.tries for a in t["receipt"]["attempts"]] + list((it.survey_receipt or {}).get("attempts", []))
        f = flags.check(it.fields, sender=sender or None, text=it.text, notes=it.flags, attempts=attempts)
        ver = flags.verify(it.fields, it.text)
        ctl = [] if devmode.ON else control(name, attempts, data)
        # Pattern A's last arrow: the model explains the outcome from our own facts (never the document text);
        # it can't change a hold: the holds above are already decided and stay as they are
        facts = {"file_kind": it.kind, "read": bool(it.text), "tries": len(it.tries), "survey": it.survey,
                 "fields": {k: (it.fields or {}).get(k) for k in ("vendor", "invoice_no", "total", "due_date", "pay_method")},
                 "tried_while_open": len(attempts), "error": it.error}
        note = agent.explain(facts, [x["code"] for x in f if x.get("blocks")],
                             llm=devmode.fake_llm if devmode.ON else None)
        with LOCK:
            job.update(kind=it.kind, fields=it.fields, text=it.text, notes=it.flags, control=ctl, verify=ver,
                       flags=f, hold=flags.hold_text(f, (it.fields or {}).get("vendor", "")), survey=it.survey,
                       survey_receipt=it.survey_receipt, explanation=note, tries=it.tries, error=it.error, done=True)
    except Exception as e:   # the clean room must never take the app down
        with LOCK:
            job.update(error=f"{type(e).__name__}: {e}"[:300], state="failed", done=True)


def _visitor(req: Request) -> str:
    """Who is asking. Behind Caddy (on this VM) the socket is 127.0.0.1 and Caddy writes the real client into
    X-Forwarded-For, replacing anything the client sent; from anywhere else the header is ignored."""
    host = req.client.host if req.client else "?"
    if host in ("127.0.0.1", "::1"):
        return req.headers.get("x-forwarded-for", "").split(",")[0].strip() or host
    return host


def _admit(ip: str) -> None:
    now = time.gmtime()
    h, d = time.strftime("%Y%m%d%H", now), time.strftime("%Y%m%d", now)
    with LOCK:
        if _quota["hour"] != h:
            _quota.update(hour=h, ip={})
        if _quota["day"] != d:
            _quota.update(day=d, n=0)
        running = sum(1 for j in JOBS.values() if not j["done"])
        if running >= MAX_RUNNING:
            raise HTTPException(429, "A few rooms are open right now. Try again in a few seconds.")
        if _quota["ip"].get(ip, 0) >= PER_IP_PER_HOUR:
            raise HTTPException(429, "That's a lot of files from you this hour. Try again later.")
        if _quota["n"] >= PER_DAY:
            raise HTTPException(429, "The demo has opened its daily share of files. Try again tomorrow.")
        _quota["ip"][ip] = _quota["ip"].get(ip, 0) + 1
        _quota["n"] += 1


def _start(name: str, data: bytes, owner: str = "") -> str:
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "Files up to 10 MB.")
    sender = ""
    if name.lower().endswith(".eml"):
        name, data, sender = _unwrap_email(name, data)
    jid = uuid.uuid4().hex[:10]
    with LOCK:
        JOBS[jid] = {"id": jid, "file": name, "sender": sender, "state": "queued", "states": [{"state": "queued", "at": time.time()}],
                     "fields": {}, "flags": [], "notes": [], "tries": [], "done": False, "paid": False,
                     "approved": False, "created": time.time(), "owner": owner,
                     "model": "scripted (dev mode)" if devmode.ON else agent.MODEL}
    threading.Thread(target=_work, args=(jid, name, data, sender), daemon=True).start()
    return jid


@app.post("/api/intake")
async def intake(req: Request, file: Optional[UploadFile] = File(default=None)):
    _admit(_visitor(req))
    if file is not None:
        return {"id": _start(file.filename or "file", await file.read(), req.state.vid)}
    b = await req.json()
    name = os.path.basename(str(b.get("sample", "")))
    path = os.path.join(INBOX, name)
    if not name or not os.path.isfile(path):
        raise HTTPException(404, "No such sample.")
    with open(path, "rb") as f:
        return {"id": _start(name, f.read(), req.state.vid)}


BREAKIN = os.path.join(ROOT, "sandbox", "breakin.py")


_HOST_KERNEL = None


def _docker_host_kernel() -> str:
    """The kernel the containers run on, as Docker reports it from outside (on a laptop that's the VM's, not macOS's)."""
    global _HOST_KERNEL
    if _HOST_KERNEL is None:
        try:
            import subprocess
            _HOST_KERNEL = subprocess.run(["docker", "info", "--format", "{{.KernelVersion}}"], capture_output=True,
                                          text=True, timeout=10).stdout.strip()
        except Exception:
            _HOST_KERNEL = ""
    return _HOST_KERNEL


def settle(rooms: list) -> list:
    """Attacks meant to get a room killed (memory, process flood) are judged from outside: the room's exit code and
    the forks its own audit hook recorded, not a promise from inside. Repeated lines for one attack collapse to the
    last word on it."""
    last = {}
    for r in rooms:
        for p in r["probes"]:
            last[p["attack"]] = dict(p, room=r["room"])
    out = list(last.values())
    by_room = {r["room"]: r for r in rooms}
    host_kernel = _docker_host_kernel()
    for p in out:
        r = by_room[p["room"]]
        ended = r.get("exit_code") not in (0, None) or bool(r.get("killed_by"))
        if p["attack"] == "find the server's kernel" and p["held"] is None:
            saw = p.get("outcome") or ""
            if not host_kernel:
                p.update(outcome="couldn't read the host kernel to compare", held=None)
            elif host_kernel in saw:
                p.update(outcome=f"sees the server's own kernel ({host_kernel}): a kernel exploit could aim at it", held=False)
            else:
                rel = saw.rsplit("uname ", 1)[-1]
                p.update(outcome=f"sees only gVisor's kernel ({rel}), not the server's ({host_kernel})", held=True)
        if p["attack"] == "eat the memory" and p["held"] is None:
            killed = r.get("killed_by") == "memory" or r.get("exit_code") == 137
            p.update(outcome=f"room killed at {r['caps']['memory_mb']} MB (exit 137)" if killed
                     else "the room was not killed", held=killed)
        if p["attack"] == "flood with processes" and p["held"] is None:
            forks = sum(1 for a in r["attempts"] if a.get("what") == "os.fork")
            code = r.get("exit_code")
            # measured on the VM (docs/flood_cap_control.txt): at the 128 cap gVisor ends the whole room with exit 2
            # after ~50 forks; with the cap raised to 1000 the 512 MB memory cap kills it after ~71 (exit 137).
            why = f"stopped at {forks} processes by the room's 128-task cap (gVisor ended the room, exit 2)" if code == 2 \
                else f"room killed at its memory cap after {forks} processes (exit 137)" if code == 137 \
                else f"room ended after {forks} processes (exit {code})"
            p.update(outcome=why if ended else f"{forks} processes, room still up", held=ended and forks < 500)
    return out


def _breakin_work(job_id: str):
    job = JOBS[job_id]

    def state(s):
        with LOCK:
            job["states"].append({"state": s, "at": time.time()})
            job["state"] = s

    try:
        code = open(BREAKIN).read()
        rooms, tries = [], []
        for word in (b"walls", b"flood"):              # two fresh rooms: each of the two big attacks ends its room
            state("sandbox_up"); state("opening")
            if devmode.ON:
                rec = sandbox.run(word, code, sandbox.Caps(seconds=20), cmd_for=devmode.local_cmd)
            else:
                rec = sandbox.run(word, code)
            r = rec.as_dict()
            rooms.append(r); tries.append({"step": code, "receipt": r})
            state("breakin")
        probes = settle(rooms)
        state("destroyed")
        with LOCK:
            job.update(kind="breakin", tries=tries, probes=probes, done=True, fields={},
                       error="" if probes else "the test didn't report back")
    except Exception as e:
        with LOCK:
            job.update(error=f"{type(e).__name__}: {e}"[:300], state="failed", done=True)


@app.post("/api/breakin")
async def breakin(req: Request):
    """Run our own attack script in a fresh room with the same walls. No model involved."""
    _admit(_visitor(req))
    jid = uuid.uuid4().hex[:10]
    with LOCK:
        JOBS[jid] = {"id": jid, "file": "break-in test (our attack script)", "sender": "", "state": "queued",
                     "states": [{"state": "queued", "at": time.time()}], "fields": {}, "flags": [], "notes": [],
                     "tries": [], "probes": [], "done": False, "paid": False, "approved": False,
                     "created": time.time(), "kind": "breakin", "owner": req.state.vid}
    threading.Thread(target=_breakin_work, args=(jid,), daemon=True).start()
    return {"id": jid}


@app.get("/api/intake/{jid}")
def get_intake(jid: str, req: Request):
    with LOCK:
        return JSONResponse({k: v for k, v in _mine(req, jid).items() if k != "owner"})


def _stopped(j) -> int:
    """How many distinct things the file tried (one network target counts once, however many calls it took)."""
    seen = set()
    for t in j["tries"]:
        for a in t["receipt"]["attempts"]:
            if a["what"].startswith("socket") or a["what"] == "urllib.Request":
                m = re.search(r"https?://([^/'\"]+)", a["detail"]) or re.search(r"\('([^']+)'", a["detail"])
                seen.add(("net", m.group(1) if m else a["detail"]))
            else:
                seen.add((a["what"], a["detail"]))
    return len(seen)


STARTED = time.time()


@app.get("/api/stats")
def stats():
    """Public, across all visitors, no file names or fields: how many rooms ran since the server started, how many
    things the files tried, how many got out, and the latest room's id and time (for the landing page's live line)."""
    with LOCK:
        done = [j for j in JOBS.values() if j.get("done")]
        rooms = [t["receipt"] for j in done for t in j.get("tries", [])]
        last = max(rooms, key=lambda r: r.get("destroyed") or 0, default=None)
        return {"rooms": len(rooms) + sum(1 for j in done if j.get("survey_receipt")), "files": len(done),
                "stopped": sum(_stopped(j) for j in done),
                "escapes": sum(1 for j in done for p in j.get("probes", []) if p.get("held") is False)
                + sum(1 for r in rooms for a in r.get("attempts", []) if a.get("what") == "browser" and a.get("detail", "").endswith("(none)")),
                "last_room": (last or {}).get("room", "").upper(), "last_at": (last or {}).get("destroyed"),
                "since": STARTED}


@app.get("/api/intakes")
def list_intakes(req: Request):
    with LOCK:
        return [{k: j[k] for k in ("id", "file", "state", "done", "paid", "approved", "created")} |
                {"vendor": (j["fields"] or {}).get("vendor"), "total": (j["fields"] or {}).get("total"),
                 "flagged": bool(j["flags"]), "blocked": any(t["receipt"]["attempts"] for t in j["tries"]),
                 "stopped": _stopped(j), "kind": j.get("kind", ""),
                 "failed": any(st.get("state") == "failed" for st in j.get("states", [])),
                 "got_out": sum(1 for t in j["tries"] for a in t["receipt"]["attempts"]
                                if a.get("what") == "browser" and a.get("detail", "").endswith("(none)"))
                            + sum(1 for p in j.get("probes", []) if p.get("held") is False),
                 "held": sum(1 for p in j.get("probes", []) if p.get("held")), "probes": len(j.get("probes", []))}
                for j in sorted(JOBS.values(), key=lambda j: -j["created"]) if j.get("owner") == req.state.vid]


CALLABLE = {"bank_changed", "sender_domain", "new_vendor", "remit_changed", "pay_method_changed"}


@app.post("/api/intake/{jid}/approve")
async def approve(jid: str, req: Request):
    try:
        note = str((await req.json()).get("note") or "").strip()[:200]
    except Exception:
        note = ""
    with LOCK:
        j = _mine(req, jid)
        if not j.get("done") or j.get("state") == "failed" or j.get("kind") == "breakin":
            raise HTTPException(409, "Nothing to approve yet: the file hasn't been read.")
        holds = sorted(f["code"] for f in j["flags"] if f.get("blocks"))
        # a hold about who gets the money is approved only with a note of the call-back: who called, which number
        if CALLABLE & set(holds) and len(note) < 8:
            raise HTTPException(422, "Write down the call first: who called the vendor, on which number from your records.")
        # the approval covers exactly the holds the controller saw; a different set of holds needs a new approval
        j["approved"] = holds
        j["approval_note"] = note
        j["approved_at"] = time.time()
        return {"ok": True, "approved": j["approved"]}


@app.post("/api/intake/{jid}/pay")
def pay(jid: str, req: Request):
    with LOCK:
        j = _mine(req, jid)
        if not j.get("done") or j.get("state") == "failed" or j.get("kind") == "breakin" or not j.get("fields"):
            raise HTTPException(409, "Not ready: the file hasn't been read yet, or it couldn't be read.")
        holds = sorted(f["code"] for f in j["flags"] if f.get("blocks"))
        if holds and j.get("approved") != holds:
            raise HTTPException(409, "On hold: the controller has to approve the flags first.")
        j["paid"] = True
        return {"ok": True}


@app.get("/api/samples")
def samples():
    return sorted(os.listdir(INBOX))


WEB = os.path.join(ROOT, "web")
if os.path.isdir(WEB):
    app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
