"""Replay real chats through the real AI pipeline and the real model, and check each reply.

    python manage.py ai_bench                      # every chat in messaging/ai/bench_chats.json, once
    python manage.py ai_bench --runs 3             # each chat 3 times (the model doesn't answer the same every time)
    python manage.py ai_bench --only efren,gelberto --save before.json
    python manage.py ai_bench --concurrency 4      # 4 chats at a time (the model server must take 4 requests at once)

Unlike ai_eval (one message, prompt only), this runs whole conversations through process_ai_job: the code-side plans
(busy, text only, quote first, booking a time...) and Gemma's replies together, the way a lead meets them.

Nothing is kept or sent: each chat runs in a transaction that is rolled back, texts are recorded instead of sent, and
Slack and live updates are switched off. Only the model is real (AI_BASE_URL / AI_MODEL, or --base-url / --model).

A chat in the JSON file:
  {"name": "efren", "about": "...", "start": "2026-12-15 19:51", "can_call_now": false,
   "org": {...Organization fields...}, "config": {...AIAssistantConfig fields...},
   "contact": {"first_name": "Efren", "custom_fields": {...}},
   "history": [{"from": "campaign" | "ai" | "human" | "lead", "text": "...", "at": "2026-12-14 13:00",
                "ai_output": {"call_proposal": "2026-12-15T16:15:00-08:00", ...}}],
   "calls": [{"start": "2026-12-15 16:15", "minutes": 15, "urgent": false, "status": "scheduled"}],
   "turns": [{"lead": "Great!", "wait": 1, "expect": {...}}]}
"ai_output" (optional, on an "ai" text) is what Gemma returned for it, saved the way the pipeline saves it, e.g. a call
time it asked the lead to confirm. "calls" are already on the calendar before the turns (e.g. one booked earlier;
"call_stage": "Voicemail" = already made, with that result).
Times are in the org's time zone; "wait" is minutes after the previous text (default 1). "expect" checks:
  "has": [regex...]   every one must be in the reply      "any": [regex...]  at least one
  "not": [regex...]   none may be in the reply            "booked": true/false  a call is on the calendar
  "status": "open" | "needs_human" | "closed"             "silent": true  no reply at all
  "offer": true  the Spanish / Chinese offer is in the reply (every other reply must NOT have it)
  "language": "es" | "zh" | "en" | ""  what the chat's language is after this turn
Every reply is also checked for length (the config's max_reply_chars) and a dollar amount.
"""
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from datetime import time as time_cls
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

DEFAULT_FILE = Path(settings.BASE_DIR) / "messaging" / "ai" / "bench_chats.json"
DEFAULT_START = "2026-12-15 10:00"            # a Tuesday morning
PRICE_RE = re.compile(r"\$\s?\d")

ORG_DEFAULTS = {"timezone": "America/Los_Angeles", "call_days": [0, 1, 2, 3, 4], "call_start": "09:00",
                "call_end": "18:00", "call_pool_enabled": False, "closed_holidays": []}
CONFIG_DEFAULTS = {
    "mode": "auto",
    "business_name": "Pacific Haven Insurance",
    "business_description": "Independent insurance agency",
    "knowledge": ("Pacific Haven Insurance, an Allstate agency. Address: 475 El Camino Real, Ste 301, Millbrae, CA 94030. "
                  "Office hours: Monday-Friday 9:00 AM - 6:00 PM. Auto, home, renters and commercial insurance."),
    "tone": "friendly, professional, concise",
    "max_reply_chars": 160,
    "qualification_questions": [],
    "max_ai_replies_per_hour_per_contact": 100,
}
SENDERS = {"campaign": "campaign", "ai": "ai", "human": "human"}


class _Rollback(Exception):
    pass


class Command(BaseCommand):
    help = "Replays real chats through the AI pipeline and the real model, and checks every reply (nothing is kept)."

    def add_arguments(self, parser):
        parser.add_argument("--file", default=str(DEFAULT_FILE))
        parser.add_argument("--only", default="", help="Comma-separated chat names.")
        parser.add_argument("--runs", type=int, default=1, help="Run each chat this many times.")
        parser.add_argument("--save", default="", help="Write every reply and check to this JSON file.")
        parser.add_argument("--model", default=None)
        parser.add_argument("--base-url", default=None)
        parser.add_argument("--force", action="store_true", help="Run even though DEBUG is off.")
        parser.add_argument("--concurrency", "--workers", dest="workers", type=int, default=1,
                            help="Run this many chats at the same time, each in its own process. Keep it at or below "
                                 "the model server's parallel slots (LM Studio: Max Concurrent Predictions).")

    def handle(self, *args, **opts):
        if getattr(settings, "AI_CLIENT", "openai").lower() == "fake":
            raise CommandError("AI_CLIENT is 'fake': the bench needs the real model.")
        if not settings.DEBUG and not opts["force"]:
            raise CommandError("DEBUG is off (is this a production database?). Use --force if you're sure.")
        chats = json.loads(Path(opts["file"]).read_text(encoding="utf-8"))
        for index, chat in enumerate(chats):
            chat["_index"] = index                 # its own phone number (numbers are unique across workers)
        only = {n.strip() for n in opts["only"].split(",") if n.strip()}
        if only:
            unknown = only - {c["name"] for c in chats}
            if unknown:
                raise CommandError(f"No chat named: {', '.join(sorted(unknown))}")
            chats = [c for c in chats if c["name"] in only]
        if opts["model"]:
            settings.AI_MODEL = opts["model"]
        if opts["base_url"]:
            settings.AI_BASE_URL = opts["base_url"]
        self.stdout.write(f"Model: {settings.AI_MODEL} at {settings.AI_BASE_URL}  |  {len(chats)} chats x {opts['runs']}\n")
        try:
            requests.get(settings.AI_BASE_URL.rstrip("/") + "/models", timeout=10)
        except requests.RequestException as exc:
            raise CommandError(f"The model server at {settings.AI_BASE_URL} isn't answering ({type(exc).__name__}). "
                               "Start it (LM Studio / llama.cpp) and try again.") from exc

        if opts["workers"] > 1 and len(chats) > 1:
            results = self.run_workers(chats, opts)
        else:
            logging.disable(logging.WARNING)
            results = []
            try:
                for chat in chats:
                    for run in range(1, opts["runs"] + 1):
                        results.append(self.run_chat(chat, run))
            finally:
                logging.disable(logging.NOTSET)

        passed = sum(ok for r in results for t in r["turns"] for _, ok in t["checks"])
        total = sum(len(t["checks"]) for r in results for t in r["turns"])
        self.summary(results)
        self.stdout.write(self.style.SUCCESS(f"\nChecks passed: {passed}/{total}") if passed == total
                          else self.style.WARNING(f"\nChecks passed: {passed}/{total}"))
        if opts["save"]:
            Path(opts["save"]).write_text(json.dumps({"model": settings.AI_MODEL, "results": results}, indent=1,
                                                     ensure_ascii=False), encoding="utf-8")
            self.stdout.write(f"Saved to {opts['save']}")

    def run_workers(self, chats, opts):
        """Split the chats over --workers processes (each runs ai_bench on its share), then print every chat's
        transcript in the file's order."""
        n = min(opts["workers"], len(chats))
        shares = [chats[i::n] for i in range(n)]
        tmp = Path(tempfile.mkdtemp(prefix="ai_bench_"))
        procs = []
        for i, share in enumerate(shares):
            cmd = [sys.executable, str(Path(settings.BASE_DIR) / "manage.py"), "ai_bench", "--file", opts["file"],
                   "--only", ",".join(c["name"] for c in share), "--runs", str(opts["runs"]),
                   "--save", str(tmp / f"{i}.json")]
            if opts["force"]:
                cmd.append("--force")
            for key in ("model", "base_url"):
                if opts[key]:
                    cmd += [f"--{key.replace('_', '-')}", opts[key]]
            log = open(tmp / f"{i}.log", "w", encoding="utf-8")
            procs.append((subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=os.environ.copy(),
                                           cwd=settings.BASE_DIR), log, i))
        self.stdout.write(f"{n} workers running...")
        results = []
        for proc, log, i in procs:
            proc.wait()
            log.close()
            saved = tmp / f"{i}.json"
            if proc.returncode or not saved.exists():
                self.stderr.write(f"Worker {i + 1} failed:\n" + (tmp / f"{i}.log").read_text(encoding="utf-8")[-3000:])
                continue
            results += json.loads(saved.read_text(encoding="utf-8"))["results"]
        order = {c["name"]: c["_index"] for c in chats}
        results.sort(key=lambda r: (order.get(r["name"], 0), r["run"]))
        for result in results:
            for style, text in result.get("log", []):
                self.stdout.write(getattr(self.style, style)(text) if style else text)
        return results

    def emit(self, text, style=""):
        """Print a transcript line, and keep it with the chat's result (workers' transcripts are printed by the
        parent, in order)."""
        self.stdout.write(getattr(self.style, style)(text) if style else text)
        self._log.append([style, text])

    # ------------------------------------------------------------------------------------------------------------
    def run_chat(self, chat, run):
        from contacts.models import Contact
        from core.models import Organization, User
        from messaging.ai import pipeline
        from messaging.models import AIAssistantConfig, AIJob, AIReply, Conversation, Message, PhoneNumber
        from messaging.will_call import on_lead_text
        from scheduling import calls
        from scheduling.models import CalendarEvent

        org_fields = {**ORG_DEFAULTS, **chat.get("org", {})}
        for key in ("call_start", "call_end"):
            org_fields[key] = time_cls.fromisoformat(org_fields[key])
        tz = ZoneInfo(org_fields["timezone"])
        clock = {"t": self.when(chat.get("start", DEFAULT_START), tz)}
        sent = []

        def fake_send(conversation, body, user=None, sender_type=None, **kwargs):
            sent.append(body)
            return Message.objects.create(organization=conversation.organization, conversation=conversation,
                                          direction=Message.Direction.OUTBOUND, body=body, sent_by=user,
                                          sender_type=sender_type or Message.SenderType.AI,
                                          status=Message.Status.DELIVERED)

        title = f"{chat['name']}" + (f"  (run {run})" if run > 1 else "")
        result = {"name": chat["name"], "run": run, "turns": [], "log": []}
        self._log = result["log"]
        self.emit(f"\n=== {title}: {chat.get('about', '')}", "MIGRATE_HEADING")
        can_now = bool(chat.get("can_call_now", False))
        try:
            with transaction.atomic(), \
                    patch("django.utils.timezone.now", lambda: clock["t"]), \
                    patch.object(pipeline, "send_message", fake_send), \
                    patch("messaging.services.send_message", fake_send), \
                    patch.object(pipeline, "can_send_manual", lambda *a, **k: (True, "")), \
                    patch("messaging.ws_broadcast.send_to_group", lambda *a, **k: None), \
                    patch("core.slack._post", lambda *a, **k: None), \
                    patch.object(calls, "can_call_now",
                                 lambda *a, **k: (can_now, "" if can_now else "our agents aren't available right now")):
                org = Organization.objects.create(name="AI Bench", slug=f"ai-bench-{chat['name']}"[:50], **org_fields)
                User.objects.create_user(email=f"owner@{org.slug}.bench", password=None, organization=org,
                                         role=User.Role.OWNER, first_name="Olivia", is_available_for_leads=False)
                User.objects.create_user(email=f"agent@{org.slug}.bench", password=None, organization=org,
                                         role=User.Role.AGENT, first_name="Aaron", is_available_for_leads=True,
                                         languages=chat.get("team_languages", ["en", "es", "zh"]))
                phone = PhoneNumber.objects.create(organization=org, e164=f"+1650555{2000 + chat.get('_index', 0):04d}", is_active=True,
                                                   is_default=True)
                config = AIAssistantConfig.objects.filter(organization=org).first() \
                    or AIAssistantConfig(organization=org)
                for key, value in {**CONFIG_DEFAULTS, **chat.get("config", {})}.items():
                    setattr(config, key, value)
                config.save()
                person = {"first_name": "Alex", "last_name": "Test", **chat.get("contact", {})}
                contact = Contact.objects.create(organization=org, phone="+16505550123",
                                                 sms_status=Contact.SMSStatus.OPTED_IN, **person)
                conv = Conversation.objects.create(organization=org, contact=contact, phone_number=phone)

                for old in chat.get("history", []):
                    if old.get("at"):
                        clock["t"] = self.when(old["at"], tz)
                    if old["from"] == "lead":
                        Message.objects.create(organization=org, conversation=conv, body=old["text"],
                                               direction=Message.Direction.INBOUND,
                                               sender_type=Message.SenderType.CUSTOMER, status=Message.Status.RECEIVED)
                    else:
                        sent_row = fake_send(conv, old["text"], sender_type=SENDERS[old["from"]])
                        if old["from"] == "ai":                    # Gemma's saved output (e.g. a time to confirm)
                            AIReply.objects.create(conversation=conv, trigger_message=sent_row,
                                                   status=AIReply.Status.SENT, resulting_message=sent_row,
                                                   parsed_output=old.get("ai_output") or {"reply": old["text"]})
                    self.emit(f"  {old['from']:>8}: {old['text']}")
                if chat.get("history"):
                    clock["t"] = max(clock["t"], self.when(chat.get("start", DEFAULT_START), tz))
                for call in chat.get("calls", []):                 # already on the calendar
                    start = self.when(call["start"], tz)
                    CalendarEvent.objects.create(
                        organization=org, conversation=conv, contact=contact, title=f"Call {contact.first_name}",
                        start_at=start, end_at=start + timedelta(minutes=call.get("minutes", 15)),
                        status=call.get("status", CalendarEvent.Status.SCHEDULED), urgent=call.get("urgent", False),
                        source=CalendarEvent.Source.AI, call_stage=call.get("call_stage", ""),
                        answered_at=start if call.get("call_stage") else None)
                    self.emit(f"  {'calendar':>8}: call at {call['start']}{' (urgent)' if call.get('urgent') else ''}")

                for i, turn in enumerate(chat["turns"]):
                    if i or chat.get("history"):
                        clock["t"] += timedelta(minutes=turn.get("wait", 1))
                    result["turns"].append(self.run_turn(conv, turn, clock, sent, pipeline, on_lead_text, AIJob,
                                                         Message, Conversation, CalendarEvent, config))
                raise _Rollback
        except _Rollback:
            pass
        return result

    def run_turn(self, conv, turn, clock, sent, pipeline, on_lead_text, AIJob, Message, Conversation, CalendarEvent,
                 config):
        """One text from the lead, handled the way the inbound webhook does: ring for "call me now", the will-call
        alert, then the AI job."""
        text = turn["lead"]
        clock_at = clock["t"]                          # a call made or moved from here on is this turn's
        message = Message.objects.create(organization=conv.organization, conversation=conv, body=text,
                                         direction=Message.Direction.INBOUND,
                                         sender_type=Message.SenderType.CUSTOMER, status=Message.Status.RECEIVED)
        sent.clear()
        error = ""
        try:
            pipeline.start_hot_lead(conv, message)
            on_lead_text(conv, message)
            clock["t"] += timedelta(seconds=5)
            job = AIJob.objects.create(conversation=conv, trigger_message=message, run_after=clock["t"],
                                       status=AIJob.Status.PENDING)
            reply_row = pipeline.process_ai_job(job)
            if reply_row is not None and not sent and (reply_row.skip_reason or reply_row.error):
                error = reply_row.skip_reason or reply_row.error
        except Exception as exc:                       # a crash is a result too
            error = f"{type(exc).__name__}: {exc}"
        conv.refresh_from_db()
        reply = " / ".join(sent)
        booked = CalendarEvent.objects.filter(conversation=conv, call_stage="").exists()   # (not a call already made)
        # The call this turn made or moved (the newest change), e.g. "3:15 PM" or "3:04 PM, ringing now"
        latest = (CalendarEvent.objects.filter(conversation=conv, updated_at__gte=clock_at)
                  .order_by("-updated_at").first() if clock_at else None)
        call = ""
        if latest is not None:
            local = latest.start_at.astimezone(ZoneInfo(conv.organization.timezone))
            call = local.strftime("%a %b %d %I:%M %p").replace(" 0", " ") + (", ringing now" if latest.urgent else "")
            self.emit(f"  {'call':>8}: {call}")

        self.emit(f"  {'lead':>8}: {text}")
        self.emit(f"  {'reply':>8}: {reply or '(no reply' + (': ' + error if error else '') + ')'}")
        checks = self.check_reply(turn.get("expect", {}), reply, booked, conv.status, config, conv.language, call)
        bits = [f"{'+' if ok else 'X'} {name}" for name, ok in checks]
        state = f"[{conv.status}{', call booked' if booked else ''}]"
        line = f"{'':>10}{state}  " + "  ".join(bits)
        self.emit(line, "SUCCESS" if all(ok for _, ok in checks) else "ERROR")
        return {"lead": text, "reply": reply, "error": error, "status": conv.status, "booked": booked, "call": call,
                "checks": checks}

    @staticmethod
    def check_reply(expect, reply, booked, status, config, language="", call=""):
        found = lambda pattern: re.search(pattern, reply, re.IGNORECASE) is not None  # noqa: E731
        checks = []
        if expect.get("silent"):
            return [("no reply", not reply)]
        checks.append(("replied", bool(reply)))
        for pattern in expect.get("has", []):
            checks.append((f"has /{pattern}/", found(pattern)))
        if expect.get("any"):
            checks.append((f"any of {expect['any']}", any(found(p) for p in expect["any"])))
        for pattern in expect.get("not", []):
            checks.append((f"not /{pattern}/", not found(pattern)))
        if "booked" in expect:
            checks.append(("booked" if expect["booked"] else "not booked", booked == expect["booked"]))
        if "status" in expect:
            checks.append((f"status {expect['status']}", status == expect["status"]))
        if "call" in expect:                           # the call this turn booked or moved, e.g. "2:25 PM"
            checks.append((f"call {expect['call']}", expect["call"] in call))
        # The Spanish / Chinese offer (messaging/language_offer.py): only where a chat expects it, never elsewhere
        offered = "Happy to text in " in reply
        checks.append(("language offer" if expect.get("offer") else "no language offer",
                       offered == bool(expect.get("offer"))))
        if offered:                                    # its own text, after the reply: never inside it
            parts = reply.split(" / ")
            checks.append(("offer is its own text", parts[-1].startswith("Happy to text in ")
                           and not any("Happy to text in " in p for p in parts[:-1])))
        if "language" in expect:
            checks.append((f"language {expect['language'] or 'not set'}", language == expect["language"]))
        limit = config.max_reply_chars or 160
        if reply:
            reply = re.sub(r"( / )?Happy to text in [^/]*$", "", reply)       # (the offer: its own text)
            longest = max(len(part) for part in reply.split(" / "))
            checks.append((f"<= {limit} chars ({longest})", longest <= limit))
            checks.append(("no price", not PRICE_RE.search(reply)))
        return checks

    @staticmethod
    def when(text, tz):
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=tz)

    def summary(self, results):
        self.stdout.write(self.style.MIGRATE_HEADING("\n=== Summary"))
        by_chat = {}
        for result in results:
            done = by_chat.setdefault(result["name"], [0, 0])
            for turn in result["turns"]:
                done[0] += sum(ok for _, ok in turn["checks"])
                done[1] += len(turn["checks"])
        for name, (ok, total) in by_chat.items():
            line = f"  {name:<28} {ok:>3}/{total}"
            self.stdout.write(self.style.SUCCESS(line) if ok == total else self.style.ERROR(line))
