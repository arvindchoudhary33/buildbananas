-- The console asks before a write: yes answers it, and dismissing the prompt says no.
local support = require("support")

local asked = 0
support.answer_prompts(function()
  asked = asked + 1
  return asked == 1 and "Yes" or nil
end)
require("buildbananas").console()
local transcript = support.buffer("buildbananas://chat/console")
support.chat_status(transcript, "ready")
support.say("opened")
support.wait_for("both questions", function()
  return asked == 2
end)
support.wait_for("the Python side to be done", function()
  return support.text(transcript):find("-- both answered", 1, true)
end)
