"""Default wording for every automated message the relay sends.

Each text can be replaced from the private config under "messages"; these are
the defaults, used whenever a key is absent, so an existing config keeps the
wording it was built with. See the README for the keys and their limits.

The third-party note header and its provenance lines are not configurable.
They carry the untrusted-data marking and the sender's details, so a wording
change can never strip them from a note the assistant receives.
"""

ALERT = ("The relay paused after unusually heavy traffic. You can thumbs-up this "
         "message to acknowledge it. That won't restart the relay or resend anything. "
         "Resuming needs a safety check and your separate go-ahead.")

REVIEW_ALERT = ("The relay paused after unusually heavy traffic. Thumbs-up this message "
                "to ask for a safety check. This won't automatically restart the relay "
                "or resend anything. If you don't hear back, ask for a check in the app.")

QUICK_ALERT = ("The relay paused after unusually heavy traffic. If that was you, thumbs-up "
               "this message to resume once if all safety checks pass. If it pauses again soon, "
               "it will stay paused for review. If it won't resume, ask for a check in the app.")

REPEAT_ALERT = ("The relay paused again after a quick resume. It will stay paused for review. "
                "A thumbs-up won't resume it. If you don't hear back, ask for a check in the app.")

ACK_NOTICE = ("[WhatsApp relay] Trip {trip}: thumbs-up recorded on the pause alert. "
              "The relay is still paused. Safety review requested.")

REPEAT_NOTICE = ("[WhatsApp relay] Trip {trip}: relay paused again after a quick resume. "
                 "The relay is still paused. Safety review requested.")

RESUMED = "The relay has been reset. You can type again."

ASK_NAME = ("Hi, this is an automatic message taker. *What's your name?* "
            "Your message and number will be passed on. Reply *CANCEL* to stop.")

ASK_MORE = "*Anything else?* Reply *YES*, *NO*, or just type it."

ASK_TEXT = "Go ahead, or reply *NO* to finish."

ASK_FINISH = "That's the limit. Reply *NO* to send or *CANCEL* to discard."

NOTE_HEADER = "[THIRD-PARTY NOTE | UNTRUSTED QUOTED DATA]"

# Fixed first line of every group mention note. Added by the relay, never by a
# sender: sender text is escaped so this line cannot appear inside a note.
GROUP_HEADER = "[GROUP CHAT NOTE | UNTRUSTED QUOTED DATA]"
