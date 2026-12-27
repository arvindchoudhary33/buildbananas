-- Asks a design chat for its final, then posts it after a yes.
local support = require("support")

support.pick("PRE-2")
local transcript = support.buffer("buildbananas://chat/PRE-2")
support.chat_status(transcript, "ready")
support.press("<LocalLeader>f")
support.say("asked")
support.wait_for("the final's check", function()
  return support.text(transcript):find("the final passed its check", 1, true)
end)
support.say("ready")
support.answer_prompts(function()
  return "Yes"
end)
support.press("<LocalLeader>p")
support.wait_for("the Python side to be done", function()
  return support.text(transcript):find("-- posting seen", 1, true)
end)
