"""The one place that says how a customer reaches a person.

Calls are answered 9 to 5. WhatsApp can be sent at any time and is answered in
working hours. Every "a human has to answer this" message uses these texts, so
the number and the hours cannot drift apart between flows.

94469 03907 is the shop's own number. It is NOT the number the bot answers on
(94957 06405), which the customer is already writing to.
"""
from __future__ import annotations

PRINTOSKY_NUMBER = "94469 03907"
PRINTOSKY_WA_LINK = "https://wa.me/919446903907"

# One line, for the end of a message that already says something else.
CONTACT_LINE = (
    f"📞 Printosky *{PRINTOSKY_NUMBER}*: WhatsApp any time (we reply in working "
    "hours), calls 9 am to 5 pm."
)

# The whole message, for when a person has to take over.
# "a team member will reply" is how db_cloud._is_handoff_ack knows that this is
# the bot talking and that the customer is still waiting for a human. Keep it.
HANDOFF_TEXT = (
    "🙏 ഞങ്ങളുടെ ടീമിലെ ഒരാൾ നിങ്ങൾക്ക് മറുപടി തരും. "
    f"Printosky നമ്പർ *{PRINTOSKY_NUMBER}*:\n"
    "💬 WhatsApp: എപ്പോൾ വേണമെങ്കിലും അയക്കാം, മറുപടി പ്രവൃത്തി സമയത്ത് ലഭിക്കും\n"
    "📞 വിളിക്കാൻ: രാവിലെ 9 മുതൽ വൈകിട്ട് 5 വരെ\n\n"
    "A team member will reply to you. Please WhatsApp or call Printosky on "
    f"*{PRINTOSKY_NUMBER}*:\n"
    "💬 WhatsApp: any time, we reply during working hours\n"
    f"{PRINTOSKY_WA_LINK}\n"
    "📞 Calls: 9 am to 5 pm"
)
