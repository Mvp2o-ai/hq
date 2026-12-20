"""Cockpit CLI voice: speech in, dictation to the focused window or cockpit commands out.

  settings.py   ~/.hq/voice.json: phrases, timings, the model and the confidence threshold
  segmenter.py  transcript segments -> dictate | submit | command text | follow-up (the phrase rules)
  cockpit.py    desk state -> Needle's five tools and screen facts; its calls -> COMMANDS (a fixed table)
  resolver.py   Needle (the fine-tuned .cact) behind one call: words in, calls and confidence out
  socket.py     WS /ws/voice: the page's transcripts and view in, actions out

Our code matches only the fixed phrases (trigger, submit, follow-ups); what a command means is Needle's call.
"""
