-- Opens PRE-2's chat from the board picker, then checks what the Python side pushes.
local support = require("support")

support.pick("PRE-2")
local transcript = support.buffer("buildbananas://chat/PRE-2")
support.chat_status(transcript, "ready")
support.say("opened")
support.wait_for("the reply", function()
  return support.text(transcript):find("Hi, there.", 1, true)
end)
support.say("streamed")
