"""The lead stages, in order: the one list every stage picker, the call popup and the AI use."""

# (value stored on the lead, emoji shown in pickers)
LEAD_STAGES = [
    ("New Lead", "🟢"),
    ("Called", "📞"),
    ("No Answer", "📵"),
    ("Voicemail", "📨"),
    ("Talked", "🗣️"),
    ("Qualified", "⭐"),
    ("Not Qualified", "🚫"),
    ("Quote Sent", "📄"),
    ("Quoted - Not Interested", "🙅"),
    ("Sold", "🏆"),
]
STAGE_VALUES = [value for value, _ in LEAD_STAGES]

# Asked right after a call ("How did the call go?")
CALL_STAGES = ["No Answer", "Voicemail", "Talked"]
# The call didn't reach them: it stays on the calendar as not done
CALL_NOT_REACHED = {"No Answer", "Voicemail"}

# Set by an agent; the AI's qualification never changes them ("Won" / "Lost": older names, kept for old leads)
AGENT_STAGES = {"Quote Sent", "Quoted - Not Interested", "Sold", "Won", "Lost"}

# Nobody talked: no transcript is asked for after these
NO_TRANSCRIPT_STAGES = {"Called", "No Answer", "Voicemail"}
