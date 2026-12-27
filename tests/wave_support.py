"""Expected Wave copy; the separate guided mood workflow keeps its own wording."""

from app.services.mood_preparation import SUPPORT_MESSAGES as GUIDED_SUPPORT

ACK = (
    "I’m really sorry things feel this painful right now. Your safety matters, "
    "and you don’t have to face this alone."
)
SUPPORT_MESSAGES = {
    "self_harm": ACK + " Please reach out to someone you trust for support. "
    "If you might hurt yourself, call emergency services now. If you’re in the UAE, "
    "call 998 for an ambulance; elsewhere, call your local emergency number. "
    "If no one is available, seek urgent mental health care.",
    "urgent_self_harm": ACK + " Please call emergency services now. "
    "If you’re in the UAE, call 998 for an ambulance; elsewhere, call your local emergency number. "
    "Please also reach out to someone you trust who can stay with you.",
    "medication_change": GUIDED_SUPPORT["medication_change"],
}
